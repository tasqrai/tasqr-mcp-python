"""The HTTP layer: a lost reply is one recognizable error, and the session survives it."""

import gzip
import os
import subprocess
import sys
from functools import partial

import anyio
import httpx2
import pytest
from mcp import MCPError

from tests.flaky_server import LOSSY, SECRET_BODY, FlakyServer, raw

KEY = "tasqr_secret_key"


def _connect(server, monkeypatch):
    from tasqr_mcp.http import make_client
    from tasqr_mcp.proxy import _upstream_client

    monkeypatch.setenv("TASQR_MCP_URL", server.url)
    http_client = make_client(KEY)
    return http_client, _upstream_client(http_client)


async def _lost_label(upstream):
    from tasqr_mcp.http import lost_reply

    with pytest.raises(Exception) as info:
        await upstream.call_tool("create_tasks", {"tasks": []})
    return lost_reply(info.value)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", LOSSY)
async def test_a_lost_reply_is_labeled_and_the_session_survives(mode, monkeypatch):
    with FlakyServer([mode]) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            label = await _lost_label(upstream)
            assert label
            if mode.startswith("status:"):
                assert label == f"HTTP {mode[7:]}"
            if mode.startswith("short_"):
                assert label == "incomplete reply"
            result = await upstream.call_tool("create_tasks", {"tasks": []})
            assert not result.is_error


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["ok", "ok_sse"])
async def test_a_complete_reply_is_untouched(mode, monkeypatch):
    with FlakyServer([mode]) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            result = await upstream.call_tool("create_tasks", {"tasks": [{"task_id": "t"}]})
            assert result.structured_content["results"][0]["task_id"] == "t"


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 429])
async def test_a_refusal_is_not_a_lost_reply(status, monkeypatch):
    """The status is known, the body is never repeated, and it must not be retried."""
    from tasqr_mcp.http import http_status, lost_reply

    with FlakyServer([f"status:{status}"]) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            with pytest.raises(MCPError) as info:
                await upstream.call_tool("create_tasks", {"tasks": []})
            assert lost_reply(info.value) is None
            assert http_status(info.value) == f"HTTP {status}"
            assert SECRET_BODY not in str(info.value)


@pytest.mark.anyio
async def test_a_redirect_on_the_same_host_is_followed(monkeypatch):
    """The SDK resends the request it got back from us, whose body is not loaded."""
    with FlakyServer([raw(307, location="/mcp/")]) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            result = await upstream.call_tool("create_tasks", {"tasks": [{"task_id": "t"}]})
            assert result.structured_content["results"][0]["task_id"] == "t"
            assert server.calls[0] == server.calls[1]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reply",
    [
        raw(307, location="http://elsewhere.example/SECRET"),
        raw(302, location="/SECRET"),
        raw(300, b"SECRET", "text/SECRET"),
        raw(403, b"SECRET", cut=True),
        # What the Tasqr server answers to a bad key: an `error`, but not a JSON-RPC one.
        raw(401, b'{"error": "invalid_token", "error_description": "SECRET"}'),
    ],
)
async def test_a_refusal_the_sdk_would_blur_keeps_its_status(reply, monkeypatch):
    from tasqr_mcp.http import http_status

    with FlakyServer([reply]) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            with pytest.raises(MCPError) as info:
                await upstream.call_tool("create_tasks", {"tasks": []})
            assert http_status(info.value) == f"HTTP {reply['status']}"
            assert "SECRET" not in str(info.value).upper()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reply",
    [
        raw(200, b'{"error": "SECRET"}'),
        raw(200, b'{"id": ID, "result": {"x": "SECRET"}}'),
        raw(200, b'{"jsonrpc": "2.0", "id": ID, "result": ["SECRET"]}'),
        raw(200, b'data: {"id": ID, "result": {"x": "SECRET"}}\n\n', "text/event-stream"),
        raw(200, b'{"jsonrpc": "2.0", "id": ID, "result": {"content": []}}', "text/SECRET"),
        raw(200, b'{"jsonrpc": "2.0", "id": 999, "result": {"content": []}}'),
        raw(202),
    ],
)
async def test_a_success_the_sdk_cannot_read_is_a_lost_reply(reply, monkeypatch, caplog):
    """The SDK would quote the body to the host, and log it."""
    with FlakyServer([reply]) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            assert await _lost_label(upstream) == "incomplete reply"
    assert "SECRET" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("ctype", ["application/json", "text/event-stream"])
async def test_an_error_with_a_null_id_answers_the_call(ctype, status, monkeypatch):
    """mcp 2.0 never matches one to its call, which would then hang."""
    body = b'{"jsonrpc": "2.0", "id": null, "error": {"code": -32600, "message": "no"}}'
    if ctype == "text/event-stream":
        body = b"data: " + body + b"\n\n"
    with FlakyServer([raw(status, body, ctype)]) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            with anyio.fail_after(5), pytest.raises(MCPError, match="^no$"):
                await upstream.call_tool("create_tasks", {"tasks": []})


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["initialize", "server/discover", "tools/list", "tools/call"])
async def test_only_the_answer_is_handed_on(method):
    """Not the raw body, which the SDK would parse again. The headers it reads stay."""
    from tasqr_mcp.http import make_client

    answer = b'{"jsonrpc": "2.0", "id": 1, "result": {"x": 1}}'
    body = gzip.compress(b"data: junk\n\ndata: " + answer + b"\n\n")
    headers = {
        "content-type": "text/event-stream",
        "content-encoding": "gzip",
        "mcp-session-id": "s1",
    }
    client = make_client(KEY)
    client._transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(200, content=body, headers=headers)
    )
    async with client:
        response = await client.post(
            "http://x/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method}
        )
    assert response.content == answer
    assert response.headers["content-type"] == "application/json"
    assert response.headers["content-length"] == str(len(answer))
    assert "content-encoding" not in response.headers
    assert response.headers["mcp-session-id"] == "s1"
    assert "authorization" in response.request.headers


@pytest.mark.anyio
async def test_a_json_rpc_error_with_a_4xx_status_stays_itself(monkeypatch):
    """The SDK acts on some of these (it re-lists tools and resends), so they pass through."""
    from tasqr_mcp.http import make_client

    body = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32020, "message": "header mismatch"}}
    client = make_client(KEY)
    client._transport = httpx2.MockTransport(lambda _req: httpx2.Response(400, json=body))
    async with client:
        response = await client.post(
            "http://x/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        )
    assert response.status_code == 400
    assert response.json() == body


@pytest.mark.anyio
async def test_a_hanging_call_and_cancel_notice_do_not_block_the_next_call(monkeypatch):
    """The SDK sends its cancel notice from its only writer loop, so a hang there would
    block every later call."""
    from tasqr_mcp.http import lost_reply

    with FlakyServer(["hang"], method_modes={"notifications/cancelled": "hang"}) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            with pytest.raises(TimeoutError) as info:
                with anyio.fail_after(0.3):
                    await upstream.call_tool("create_tasks", {"tasks": []})
            assert lost_reply(info.value) == "timeout"
            with anyio.fail_after(1):
                result = await upstream.call_tool("create_tasks", {"tasks": []})
            assert not result.is_error
            assert "notifications/cancelled" in server.methods


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["status:204", "status:503", "reset"])
async def test_a_failed_notification_is_swallowed(mode, monkeypatch):
    with FlakyServer(method_modes={"notifications/initialized": mode}) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            assert not (await upstream.call_tool("create_tasks", {"tasks": []})).is_error


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 403])
async def test_a_reply_that_fails_partway_is_closed(status):
    """A corrupt body leaves the connection healthy, so nothing else would release it."""
    from tasqr_mcp.http import make_client

    class Body(httpx2.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"not gzip"

        async def aclose(self):
            self.closed = True

    body = Body()
    client = make_client(KEY)
    client._transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(status, stream=body, headers={"content-encoding": "gzip"})
    )
    async with client:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        # Streamed, as the SDK does: httpx2 cleans up by itself otherwise.
        async with client.stream("POST", "http://x/mcp", json=call):
            assert body.closed


@pytest.mark.anyio
async def test_get_is_not_buffered():
    """A GET stream stays open for the life of the session; reading it first would hang."""
    from tasqr_mcp.http import make_client

    async def endless():
        yield b"data: first\n\n"
        await anyio.sleep(3600)

    client = make_client(KEY)
    client._transport = httpx2.MockTransport(lambda _req: httpx2.Response(200, content=endless()))
    async with client:
        with anyio.fail_after(2):
            async with client.stream("GET", "http://x/mcp") as response:
                async for chunk in response.aiter_bytes():
                    assert chunk == b"data: first\n\n"
                    break


def test_proxy_settings_from_the_environment_are_honored(monkeypatch):
    from tasqr_mcp.http import make_client

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert make_client(KEY)._mounts


@pytest.mark.anyio
async def test_cancellation_is_not_a_lost_reply():
    from tasqr_mcp.http import lost_reply

    with anyio.CancelScope() as scope:
        scope.cancel()
        try:
            await anyio.sleep(1)
        except anyio.get_cancelled_exc_class() as exc:
            assert lost_reply(exc) is None
            raise
    assert scope.cancelled_caught
    assert lost_reply(ValueError("x")) is None


def _start(server, tmp_path):
    """The real entry point, with its host already gone. An unused ResilientClient cannot pass."""
    config = tmp_path / ".config" / "tasqr"
    config.mkdir(parents=True)
    (config / "credentials").write_text(f"[default]\napi_key = {KEY}\n")
    return subprocess.run(
        [sys.executable, "-m", "tasqr_mcp"],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "TASQR_MCP_URL": server.url,
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("mode", ["reset", "status:503"])
def test_a_lost_startup_prints_one_plain_message(mode, tmp_path):
    with FlakyServer(method_modes={"server/discover": mode, "initialize": mode}) as server:
        out = _start(server, tmp_path)
    assert out.returncode == 1
    assert out.stderr.startswith("tasqr-mcp: could not reach the Tasqr server (")
    assert out.stderr.endswith("). Check your connection and try again.\n")
    assert out.stderr.count("\n") == 1
    assert KEY not in out.stderr and server.url not in out.stderr


_REFUSED = "tasqr-mcp: the Tasqr server refused the connection "


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
@pytest.mark.parametrize(
    "reply,text",
    [
        (raw(403, b"SECRET"), _REFUSED + "(HTTP 403)."),
        (raw(307, location="http://elsewhere.example/SECRET"), _REFUSED + "(HTTP 307)."),
        (
            raw(401, b'{"error": "invalid_token", "error_description": "SECRET"}'),
            _REFUSED + "(HTTP 401). Your API key may be invalid or revoked.",
        ),
        (
            raw(
                400, b'{"jsonrpc": "2.0", "id": ID, "error": {"code": -32600, "message": "SECRET"}}'
            ),
            _REFUSED + "(error -32600).",
        ),
    ],
)
def test_a_refused_startup_prints_only_the_status(method, reply, text, tmp_path):
    with FlakyServer(method_modes={method: reply}) as server:
        out = _start(server, tmp_path)
    assert out.returncode == 1
    assert out.stderr == text + "\n"


def test_errors_from_the_key_lookup_print_no_url():
    """`GET /org/dek` runs before the session, on a client of its own."""
    from tasqr_mcp.proxy import _startup_error

    request = httpx2.Request("GET", "http://x/SECRET")
    for status, start in [(403, "the Tasqr server refused"), (503, "could not reach")]:
        with pytest.raises(httpx2.HTTPStatusError) as info:
            httpx2.Response(status, request=request).raise_for_status()
        text = _startup_error(info.value)
        assert text.startswith(start) and f"(HTTP {status})" in text and "SECRET" not in text
    assert "(ConnectError)" in _startup_error(httpx2.ConnectError("SECRET"))


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 404])
async def test_a_refused_probe_falls_back_to_the_handshake(status, monkeypatch):
    with FlakyServer(method_modes={"server/discover": f"status:{status}"}) as server:
        http_client, client = _connect(server, monkeypatch)
        async with http_client, client as upstream:
            assert upstream.protocol_version == "2025-06-18"


@pytest.mark.anyio
async def test_giving_up_on_a_call_closes_its_connection():
    """On the handshake-era protocol the SDK only sends the notice, and leaves the call
    open until its read timeout, minutes later."""
    from tasqr_mcp.http import make_client

    async def reply(request):
        if b"tools/call" in request.content:
            await anyio.sleep_forever()
        return httpx2.Response(202)

    client = make_client(KEY)
    client._transport = httpx2.MockTransport(reply)
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call"}
    notice = {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": 7},
    }
    with anyio.fail_after(2):
        async with client, anyio.create_task_group() as tg:
            tg.start_soon(partial(client.post, "http://x/mcp", json=call))
            await anyio.sleep(0.1)
            await client.post("http://x/mcp", json=notice)


def _answer_ok(request):
    return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})


async def _post(handler, url="http://x/mcp"):
    from tasqr_mcp.http import make_client

    client = make_client(KEY)
    client._mounts = {}
    client._transport = httpx2.MockTransport(handler)
    async with client:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        return (await client.post(url, json=call)).json()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url,target,followed",
    [
        ("http://x/mcp", "https://x/mcp", True),
        ("https://x/mcp", "https://x/mcp/", True),
        ("https://x/mcp", "http://x/mcp", False),
        ("https://x/mcp", "https://x:8443/mcp", False),
        ("https://x/mcp", "https://y/mcp", False),
    ],
)
async def test_only_the_same_origin_or_its_https_upgrade_is_followed(url, target, followed):
    """The call carries the API key and the tasks."""
    seen = []

    def redirect_once(request):
        seen.append(str(request.url))
        if len(seen) == 1:
            return httpx2.Response(307, headers={"location": target})
        return _answer_ok(request)

    reply = await _post(redirect_once, url)
    assert seen == ([url, target] if followed else [url])
    assert ("result" in reply) == followed


@pytest.mark.anyio
async def test_a_network_error_is_labeled_by_its_class_alone():
    def fail(_request):
        raise httpx2.ConnectError("SECRET http://x/mcp")

    assert (await _post(fail))["error"]["message"] == "ConnectError"


@pytest.mark.anyio
async def test_a_null_error_id_is_filled_in():
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "no"}}
    assert (await _post(lambda _r: httpx2.Response(400, json=body)))["id"] == 1


@pytest.mark.anyio
async def test_a_hanging_notification_holds_up_startup_for_two_seconds_at_most(monkeypatch):
    with FlakyServer(method_modes={"notifications/initialized": "hang"}) as server:
        http_client, client = _connect(server, monkeypatch)
        with anyio.fail_after(4):
            async with http_client, client as upstream:
                assert not (await upstream.call_tool("create_tasks", {"tasks": []})).is_error


@pytest.mark.anyio
async def test_a_hanging_cancel_notice_does_not_hold_up_exit():
    from tasqr_mcp.http import make_client

    async def hang(_request):
        await anyio.sleep_forever()

    client = make_client(KEY)
    client._transport = httpx2.MockTransport(hang)
    with anyio.fail_after(1):
        async with client:
            notice = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}
            await client.post("http://x/mcp", json=notice)
            await anyio.sleep(0.05)
