"""The HTTP client under the upstream connection.

A dropped connection, a cut-off reply or a 5xx all mean the same thing to a caller: the
request may have been applied, and nobody can say. This layer turns each into one
recognizable error, which `lost_reply` reads back, instead of letting the SDK end the
session (a network error) or blur it with every other HTTP status.
"""

import json

import anyio
import httpx2
from mcp import MCPError
from mcp.types import REQUEST_TIMEOUT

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
    """`HTTP <status>` if the server refused the tool call with that status, else None."""
    if isinstance(exc, MCPError) and exc.code == REFUSED_CODE:
        return exc.message
    return None


def _parse(raw: bytes | str):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _answers(response: httpx2.Response, request_id) -> bool:
    """Whether a reply holds the complete JSON-RPC response to `request_id`.

    A body can be cut short and still close cleanly, which HTTP reports as success.
    """
    if response.headers.get("content-type", "").lower().startswith("text/event-stream"):
        text = response.text.replace("\r\n", "\n").replace("\r", "\n")
        # An event counts only once its blank line has arrived.
        events = text.split("\n\n")[:-1]
        messages = [
            _parse("\n".join(line[5:].lstrip(" ") for line in e.split("\n") if line[:5] == "data:"))
            for e in events
        ]
    else:
        messages = [_parse(response.content)]
    return any(
        isinstance(m, dict)
        and (("result" in m and m.get("id") == request_id) or _is_error(m, request_id))
        for m in messages
    )


def _is_error(message, request_id) -> bool:
    # An error may carry a null id when the request was rejected before its id was read.
    return (
        isinstance(message, dict) and "error" in message and message.get("id") in (request_id, None)
    )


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

    async def send(self, request: httpx2.Request, **kwargs) -> httpx2.Response:
        if request.method != "POST":
            return await super().send(request, **kwargs)
        # Not `.content`: a redirect the SDK follows arrives with its body not loaded.
        message = _parse(await request.aread())
        if not isinstance(message, dict) or "method" not in message or "id" not in message:
            return await self._send_notification(request, **kwargs)

        request_id = message["id"]
        try:
            response = await self._send_and_read(request, **kwargs)
        # Wider than TransportError: a corrupt gzip body is a DecodingError.
        except httpx2.RequestError as exc:
            return _error(request, request_id, LOST_REPLY_CODE, type(exc).__name__)

        status = response.status_code
        if status in LOST_STATUSES:
            return _error(request, request_id, LOST_REPLY_CODE, f"HTTP {status}")
        if response.is_success and not _answers(response, request_id):
            return _error(request, request_id, LOST_REPLY_CODE, "incomplete reply")
        # The SDK reports most refusals without their status. A JSON-RPC error is kept:
        # the SDK acts on some of those itself.
        if (
            status >= 400
            and message["method"] == "tools/call"
            and not _is_error(_parse(response.content), request_id)
        ):
            return _error(request, request_id, REFUSED_CODE, f"HTTP {status}")
        return response

    async def _send_and_read(self, request: httpx2.Request, **kwargs) -> httpx2.Response:
        response = await super().send(request, **kwargs)
        try:
            await response.aread()
        except BaseException:
            with anyio.CancelScope(shield=True):
                await response.aclose()
            raise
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
