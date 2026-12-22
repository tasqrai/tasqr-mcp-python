"""The HTTP layer: a lost reply is one recognizable error, and the session survives it."""

import gzip
import os
import subprocess
import sys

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


@pytest.mark.parametrize("mode", ["reset", "status:503"])
def test_a_lost_startup_prints_one_plain_message(mode, tmp_path):
    """Through the real entry point, so an unused ResilientClient cannot pass."""
    config = tmp_path / ".config" / "tasqr"
    config.mkdir(parents=True)
    (config / "credentials").write_text(f"[default]\napi_key = {KEY}\n")
    modes = {"server/discover": mode, "initialize": mode}
    with FlakyServer(method_modes=modes) as server:
        out = subprocess.run(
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
    assert out.returncode == 1
    assert out.stderr.startswith("tasqr-mcp: could not reach the Tasqr server (")
    assert out.stderr.endswith("). Check your connection and try again.\n")
    assert out.stderr.count("\n") == 1
    assert KEY not in out.stderr and server.url not in out.stderr
