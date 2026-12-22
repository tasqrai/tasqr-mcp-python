"""The HTTP client under the upstream connection.

A dropped connection, a cut-off reply or a 5xx all mean the same thing to a caller: the
request may have been applied, and nobody can say. This layer turns each into one
recognizable error, which `lost_reply` reads back, instead of letting the SDK end the
session (a network error) or blur it with every other HTTP status.
"""

import json
from functools import partial

import anyio
import httpx2
from mcp import MCPError
from mcp.types import REQUEST_TIMEOUT, JSONRPCError, JSONRPCResponse, jsonrpc_message_adapter

# Private JSON-RPC codes, in the range the spec leaves to implementations.
LOST_REPLY_CODE = -32090
REFUSED_CODE = -32091

# 500 is here because it can follow a completed write.
LOST_STATUSES = {500, 502, 503, 504}

# The SDK sends notifications from its only writer loop, so one that hangs would block
# every later call on the session. Nothing waits for the answer to one.
NOTIFICATION_TIMEOUT_S = 2.0

# The SDK's own client defaults, restated because we build the HTTP client
# ourselves: a short budget for connect/write/pool, a long one for reads, because
# the streamable-HTTP transport holds a GET open between calls and a 30s read
# timeout would tear the session down while the agent is thinking.
_TIMEOUT = httpx2.Timeout(30.0, read=300.0)


def lost_reply(exc: BaseException) -> str | None:
    """A short label if `exc` means the reply was lost, else None.

    Labels are fixed words, an HTTP status or an error class: never a printed exception,
    which can quote a URL or a header.
    """
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, MCPError):
        if exc.code == LOST_REPLY_CODE:
            return exc.message
        if exc.code == REQUEST_TIMEOUT:
            return "timeout"
    return None


def http_status(exc: BaseException) -> str | None:
    """`HTTP <status>` if the server refused the request with that status, else None."""
    if isinstance(exc, MCPError) and exc.code == REFUSED_CODE:
        return exc.message
    return None


def _parse(raw: bytes | str):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _answer(response: httpx2.Response, request_id) -> httpx2.Response | None:
    """The reply cut down to its JSON-RPC response to `request_id`, or None without one.

    None covers a body cut short that still closed cleanly, which HTTP reports as success.

    The SDK parses what we hand on again, and quotes anything it cannot read to the host
    and to stderr. So it gets one message that its own parser has accepted, never the body.
    """
    content_type = response.headers.get("content-type", "").lower()
    if content_type.startswith("text/event-stream"):
        text = response.text.replace("\r\n", "\n").replace("\r", "\n")
        # An event counts only once its blank line has arrived.
        parts = [
            "\n".join(line[5:].lstrip(" ") for line in event.split("\n") if line[:5] == "data:")
            for event in text.split("\n\n")[:-1]
        ]
    elif content_type.startswith("application/json"):
        parts = [response.content]
    else:
        parts = []
    for part in parts:
        try:
            message = jsonrpc_message_adapter.validate_json(part, by_name=False)
        except ValueError:
            continue
        if isinstance(message, JSONRPCError) and message.id in (request_id, None):
            # The id is null when the request was rejected before its id was read, and
            # some SDK versions would then never match it to the call.
            message.id = request_id
            part = message.model_dump_json(by_alias=True, exclude_unset=True)
        elif not (isinstance(message, JSONRPCResponse) and message.id == request_id):
            continue
        headers = httpx2.Headers(response.headers)
        for name in ("content-encoding", "content-length", "transfer-encoding"):
            headers.pop(name, None)
        headers["content-type"] = "application/json"
        return httpx2.Response(
            response.status_code, headers=headers, content=part, request=response.request
        )
    return None


def _is_followed(response: httpx2.Response) -> bool:
    """Whether this redirect is safe to follow: the same call to the same server."""
    sent, target = response.request, response.next_request
    if target is None or target.method != sent.method:
        return False
    a, b = sent.url, target.url
    upgrade = (a.scheme, a.port, b.scheme, b.port) == ("http", None, "https", None)
    return a.host == b.host and ((a.scheme, a.port) == (b.scheme, b.port) or upgrade)


def _error(request: httpx2.Request, request_id, code: int, label: str) -> httpx2.Response:
    error = {"code": code, "message": label}
    return httpx2.Response(
        502, json={"jsonrpc": "2.0", "id": request_id, "error": error}, request=request
    )


class ResilientClient(httpx2.AsyncClient):
    """Reads each POST reply in full before the SDK sees it.

    A subclass, not a custom `transport=`: passing one turns off the proxy settings
    httpx2 takes from the environment (HTTPS_PROXY).
    """

    _notices = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._calls: dict = {}  # a cancel scope for each request being sent, by its id

    async def __aenter__(self):
        await super().__aenter__()
        self._notices = await anyio.create_task_group().__aenter__()
        return self

    async def __aexit__(self, *exc_info):
        self._notices.cancel_scope.cancel()
        try:
            await self._notices.__aexit__(*exc_info)
        finally:
            await super().__aexit__(*exc_info)

    async def send(self, request: httpx2.Request, **kwargs) -> httpx2.Response:
        if request.method != "POST":
            return await super().send(request, **kwargs)
        message = _parse(request.content)
        message = message if isinstance(message, dict) else {}
        if "method" not in message or "id" not in message:
            if self._notices and message.get("method") == "notifications/cancelled":
                # On the handshake-era protocol the SDK leaves the call itself open.
                if scope := self._calls.get((message.get("params") or {}).get("requestId")):
                    scope.cancel()
                # Sent aside: one per hung call, in turn, would hold up the writer, and
                # with it the errors, until the host has given up.
                self._notices.start_soon(partial(self._send_notification, request, **kwargs))
                return httpx2.Response(202, request=request)
            return await self._send_notification(request, **kwargs)

        request_id = message["id"]
        with anyio.CancelScope() as scope:
            self._calls[request_id] = scope
            try:
                response = await self._send_and_read(request, **kwargs)
            # Wider than TransportError: a corrupt gzip body is a DecodingError.
            except httpx2.RequestError as exc:
                return _error(request, request_id, LOST_REPLY_CODE, type(exc).__name__)
            finally:
                self._calls.pop(request_id, None)
        if scope.cancelled_caught:
            return _error(request, request_id, LOST_REPLY_CODE, "canceled")

        status = response.status_code
        if status in LOST_STATUSES:
            return _error(request, request_id, LOST_REPLY_CODE, f"HTTP {status}")
        # At any status: the SDK acts on some JSON-RPC errors that come with a 4xx.
        if answer := _answer(response, request_id):
            return answer
        if response.is_success:
            return _error(request, request_id, LOST_REPLY_CODE, "incomplete reply")
        # The SDK would report a refusal without its status, or a redirect with its URL.
        return _error(request, request_id, REFUSED_CODE, f"HTTP {status}")

    async def _send_and_read(self, request: httpx2.Request, **kwargs) -> httpx2.Response:
        # Followed here, because SDK versions differ in which redirects they follow.
        kwargs["follow_redirects"] = False
        for _ in range(self.max_redirects + 1):
            response = await super().send(request, **kwargs)
            try:
                await response.aread()
            except BaseException as exc:
                with anyio.CancelScope(shield=True):
                    await response.aclose()
                if response.is_success or not isinstance(exc, httpx2.RequestError):
                    raise
                # The status alone decides, so a refusal cut off partway is still a refusal.
                return httpx2.Response(response.status_code, request=request)
            if not _is_followed(response):
                break
            request = response.next_request
        return response

    async def _send_notification(self, request: httpx2.Request, **kwargs) -> httpx2.Response:
        with anyio.move_on_after(NOTIFICATION_TIMEOUT_S):
            try:
                response = await self._send_and_read(request, **kwargs)
                if response.status_code < 500:
                    return response
            except httpx2.RequestError:
                pass
        return httpx2.Response(202, request=request)


def make_client(api_key: str) -> ResilientClient:
    return ResilientClient(
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=_TIMEOUT,
        follow_redirects=True,
    )
