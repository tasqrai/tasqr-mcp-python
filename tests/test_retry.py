"""Ids on every create, and a create whose reply is lost sent again within a budget."""

import json
import os
import uuid
from contextlib import asynccontextmanager
from unittest.mock import patch

import anyio
import pytest
from mcp import Client, MCPError

from tasqr_mcp import http, retry
from tests.flaky_server import LOSSY, SECRET_BODY, FlakyServer, raw

KEY = "tasqr_secret_key"
ID_A = "11111111-1111-4111-8111-111111111111"
ID_B = "22222222-2222-4222-8222-222222222222"
NOT_CREATES = [
    ("update_tasks", {"updates": [{"task_id": ID_A, "priority": 1}]}),
    ("claim_next_task", {}),
    ("submit_feedback", {"message": "hi"}),
    ("some_new_tool", {"tasks": [{"task_id": ID_A}]}),
]


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(retry, "BACKOFF_S", (0.01, 0.01))


def _crypto():
    from tasqr_mcp.crypto import ClientCrypto

    return ClientCrypto(dek=os.urandom(32), org_id="org-retry")


@asynccontextmanager
async def _proxied(server, monkeypatch, *, crypto=None, mode="auto"):
    """A real host talking to the proxy's server, which talks HTTP to the lossy one."""
    from tasqr_mcp.http import make_client
    from tasqr_mcp.proxy import _server, _upstream_client

    monkeypatch.setenv("TASQR_MCP_URL", server.url)
    http_client = make_client(KEY)
    async with http_client, _upstream_client(http_client) as upstream:
        await upstream.list_tools()
        async with Client(_server(upstream, crypto), mode=mode) as host:
            yield host


def _texts(result):
    return "\n".join(c.text for c in result.content)


# --- ids and the list check ---------------------------------------------------------


def test_every_create_gets_an_id_and_the_callers_object_is_unchanged():
    from tasqr_mcp.proxy import prepare_args

    args = {"tasks": [{"title": "a"}, {"title": "b", "task_id": ID_B}, {"title": "c"}]}
    before = json.dumps(args)
    out = prepare_args("create_tasks", args)["tasks"]
    assert json.dumps(args) == before
    assert out[1]["task_id"] == ID_B
    for item in (out[0], out[2]):
        assert str(uuid.UUID(item["task_id"])) == item["task_id"]
    assert out[0]["task_id"] != out[2]["task_id"]


def test_other_tools_and_non_object_items_pass_through():
    from tasqr_mcp.proxy import prepare_args

    assert prepare_args("get_quota", {"tasks": "x"}) == {"tasks": "x"}
    assert prepare_args("create_tasks", {"tasks": ["x", 3]}) == {"tasks": ["x", 3]}
    update = {"updates": [{"task_id": ID_A}]}
    assert prepare_args("update_tasks", update) == update


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("byok", [False, True])
@pytest.mark.parametrize("bad", ['[{"title": "secret"}]', {"title": "secret"}, None])
@pytest.mark.parametrize("tool,key", [("create_tasks", "tasks"), ("update_tasks", "updates")])
async def test_a_value_that_is_not_a_list_is_refused_unsent(
    mode, byok, bad, tool, key, monkeypatch
):
    with FlakyServer() as server:
        crypto = _crypto() if byok else None
        async with _proxied(server, monkeypatch, crypto=crypto, mode=mode) as host:
            result = await host.call_tool(tool, {key: bad})
        assert result.is_error
        assert _texts(result) == f"'{key}' must be a list of objects."
        assert server.calls == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "item,text",
    [
        ("secret", "tasks[0] must be an object."),
        ({"title": "t", "output": {"a": 1}}, "tasks[0]: 'output' cannot be set on a new task."),
        ({"title": "t", "note": "n"}, "tasks[0]: 'note' cannot be set on a new task."),
    ],
)
async def test_byok_refuses_what_it_would_not_encrypt(item, text, monkeypatch):
    with FlakyServer() as server:
        async with _proxied(server, monkeypatch, crypto=_crypto()) as host:
            result = await host.call_tool("create_tasks", {"tasks": [item]})
        assert result.is_error
        assert _texts(result) == text
        assert server.calls == []


@pytest.mark.parametrize("bad", ["secret", {"title": "secret"}, None])
def test_encrypt_args_itself_never_lets_text_through(bad):
    from tasqr_mcp.crypto import ClientCryptoError

    with pytest.raises(ClientCryptoError):
        _crypto().encrypt_args("create_tasks", {"tasks": bad})


# --- retry over a real socket -------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("commit_first", [True, False])
@pytest.mark.parametrize("byok", [False, True])
@pytest.mark.parametrize("mode", LOSSY)
async def test_a_lost_create_is_sent_again_unchanged(mode, byok, commit_first, fast, monkeypatch):
    with FlakyServer([mode], commit_first=commit_first) as server:
        async with _proxied(server, monkeypatch, crypto=_crypto() if byok else None) as host:
            result = await host.call_tool(
                "create_tasks", {"tasks": [{"title": "a"}, {"title": "b"}]}
            )
    assert not result.is_error
    assert len(result.content) == 1
    assert len(server.calls) == 2
    assert server.calls[0] == server.calls[1]
    assert len(server.created) == 2
    assert [r["replayed"] for r in result.structured_content["results"]] == [commit_first] * 2
    if byok:
        assert "__tasqr_enc__" in server.calls[0]["tasks"][0]["title"]


@pytest.mark.anyio
@pytest.mark.parametrize("host_mode", ["legacy", "auto"])
async def test_three_losses_name_the_ids_and_nothing_else(host_mode, fast, monkeypatch):
    with FlakyServer(["status:502"] * 5) as server:
        async with _proxied(server, monkeypatch, mode=host_mode) as host:
            result = await host.call_tool(
                "create_tasks", {"tasks": [{"title": "a", "task_id": ID_A}, {"task_id": ID_B}]}
            )
        assert len(server.calls) == 3
        assert result.is_error
        assert _texts(result) == (
            "create_tasks got no reply (HTTP 502). The tasks may have been created. "
            f"Check these ids with get_tasks before creating them again: {ID_A}, {ID_B}"
        )


@pytest.mark.anyio
@pytest.mark.parametrize("status", [403, 429])
async def test_a_refused_retry_still_names_the_ids(status, fast, monkeypatch):
    with FlakyServer(["reset", f"status:{status}"]) as server:
        async with _proxied(server, monkeypatch) as host:
            result = await host.call_tool("create_tasks", {"tasks": [{"task_id": ID_A}]})
        assert len(server.calls) == 2
        assert result.is_error
        assert _texts(result) == (
            f"create_tasks failed (HTTP {status}). The tasks may have been created. "
            f"Check these ids with get_tasks before creating them again: {ID_A}"
        )
        for secret in (SECRET_BODY, KEY, server.url):
            assert secret not in _texts(result)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 403, 429])
async def test_a_refusal_is_sent_once(status, monkeypatch):
    with FlakyServer([f"status:{status}"]) as server:
        async with _proxied(server, monkeypatch) as host:
            result = await host.call_tool("create_tasks", {"tasks": [{"title": "a"}]})
        assert len(server.calls) == 1
        assert result.is_error
        assert _texts(result) == f"create_tasks failed (HTTP {status})."


@pytest.mark.anyio
@pytest.mark.parametrize("lost_first", [False, True])
async def test_a_tool_error_is_relayed(lost_first, fast, monkeypatch):
    def answer(_params, _n):
        return {"content": [{"type": "text", "text": "Monthly limit reached."}], "isError": True}

    with FlakyServer(["reset"] if lost_first else [], answer=answer) as server:
        async with _proxied(server, monkeypatch) as host:
            result = await host.call_tool("create_tasks", {"tasks": [{"task_id": ID_A}]})
        assert result.is_error
        assert result.content[0].text == "Monthly limit reached."
        assert len(server.calls) == (2 if lost_first else 1)
        assert len(result.content) == (2 if lost_first else 1)
        if lost_first:
            assert result.content[1].text == (
                "An earlier attempt got no reply, so these tasks may already exist. "
                f"Check them with get_tasks: {ID_A}"
            )


@pytest.mark.anyio
@pytest.mark.parametrize("structured", [True, False])
async def test_a_partial_retry_names_the_ids(structured, fast, monkeypatch):
    """What a server that does not recognize repeats answers."""
    payload = {
        "created": 0,
        "partial": True,
        "results": [{"task_id": ID_A, "error": f"Task {ID_A} already exists"}],
    }

    def answer(_params, _n):
        out = {"content": [{"type": "text", "text": json.dumps(payload)}]}
        return {**out, "structuredContent": payload} if structured else out

    with FlakyServer(["reset"], answer=answer) as server:
        async with _proxied(server, monkeypatch) as host:
            result = await host.call_tool("create_tasks", {"tasks": [{"task_id": ID_A}]})
        assert not result.is_error
        assert json.loads(result.content[0].text) == payload
        assert result.structured_content == (payload if structured else None)
        assert ID_A in result.content[1].text


@pytest.mark.anyio
@pytest.mark.parametrize("mode", LOSSY)
@pytest.mark.parametrize("tool,args", NOT_CREATES)
async def test_other_tools_are_sent_once(tool, args, mode, monkeypatch):
    with FlakyServer([mode]) as server:
        async with _proxied(server, monkeypatch) as host:
            result = await host.call_tool(tool, args)
        assert len(server.calls) == 1
        assert result.is_error
        text = _texts(result)
        assert text.startswith(f"{tool} got no reply (")
        assert text.endswith("). It may have been applied; check before repeating it.")


@pytest.mark.anyio
async def test_a_create_without_ids_on_every_item_is_sent_once(monkeypatch):
    with FlakyServer(["reset"], commit_first=False) as server:
        async with _proxied(server, monkeypatch) as host:
            result = await host.call_tool("create_tasks", {"tasks": [{"title": "a"}, "b"]})
        assert len(server.calls) == 1
        assert result.is_error


@pytest.mark.anyio
async def test_two_creates_at_once_each_get_their_own_reply(fast, monkeypatch):
    results = {}

    with FlakyServer(["reset"]) as server:
        async with _proxied(server, monkeypatch) as host:

            async def create(task_id):
                results[task_id] = await host.call_tool(
                    "create_tasks", {"tasks": [{"task_id": task_id}]}
                )

            async with anyio.create_task_group() as tg:
                tg.start_soon(create, ID_A)
                tg.start_soon(create, ID_B)
        assert len(server.calls) == 3
    for task_id, result in results.items():
        assert result.structured_content["results"][0]["task_id"] == task_id


@pytest.mark.anyio
async def test_a_hanging_call_and_cancel_notice_do_not_stop_the_retry(fast, monkeypatch):
    """The cancel notice goes out on the SDK's only writer, ahead of the retry."""
    monkeypatch.setattr(retry, "ATTEMPT_TIMEOUT_S", 1.0)
    monkeypatch.setattr(http, "NOTIFICATION_TIMEOUT_S", 0.5)
    with FlakyServer(["hang"], method_modes={"notifications/cancelled": "hang"}) as server:
        async with _proxied(server, monkeypatch) as host:
            with anyio.fail_after(12):
                result = await host.call_tool("create_tasks", {"tasks": [{"task_id": ID_A}]})
        assert not result.is_error
        assert len(server.calls) == 2


@pytest.mark.anyio
async def test_creates_that_hang_together_all_end_within_the_budget(monkeypatch):
    """Each cancel notice hangs too. One after another they would hold up the writer, and
    with it the errors, past the time a host waits."""
    monkeypatch.setattr(retry, "BACKOFF_S", (0.01, 0.01))
    monkeypatch.setattr(retry, "ATTEMPT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(retry, "TOTAL_BUDGET_S", 1.5)
    monkeypatch.setattr(retry, "MIN_ATTEMPT_S", 0.1)
    with FlakyServer(["hang"] * 20, method_modes={"notifications/cancelled": "hang"}) as server:
        async with _proxied(server, monkeypatch, mode="legacy") as host:

            async def create():
                assert (await host.call_tool("create_tasks", {"tasks": [{"title": "a"}]})).is_error

            with anyio.fail_after(3):
                async with anyio.create_task_group() as tg:
                    for _ in range(5):
                        tg.start_soon(create)


@pytest.mark.anyio
@pytest.mark.parametrize("host_mode", ["legacy", "auto"])
@pytest.mark.parametrize(
    "tool,args,text",
    [
        (
            "create_tasks",
            {"tasks": [{"task_id": ID_A}]},
            "create_tasks failed (RuntimeError). The tasks may have been created. "
            f"Check these ids with get_tasks before creating them again: {ID_A}",
        ),
        (
            "update_tasks",
            {"updates": [{"task_id": ID_A}]},
            "update_tasks failed (RuntimeError). "
            "It may have been applied; check before repeating it.",
        ),
    ],
)
async def test_a_result_the_sdk_rejects_is_reported_not_raised(
    host_mode, tool, args, text, monkeypatch, caplog
):
    """The call was applied, and the exception quotes the result. Raised, it is logged in
    full to stderr, and the host sees only `Internal server error`."""
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
    tools = [{"name": tool, "inputSchema": {"type": "object"}, "outputSchema": schema}]

    def answer(_params, _n):
        return {"content": [], "structuredContent": {"x": SECRET_BODY}}

    with FlakyServer(answer=answer, tools=tools) as server:
        async with _proxied(server, monkeypatch, mode=host_mode) as host:
            result = await host.call_tool(tool, args)
        assert len(server.calls) == 1
    assert result.is_error
    assert _texts(result) == text
    assert SECRET_BODY not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("host_mode", ["legacy", "auto"])
@pytest.mark.parametrize(
    "bad", [b'{"SECRET": ', b'{"id": ID, "result": {"x": "SECRET"}}', b"SECRET"]
)
@pytest.mark.parametrize(
    "tool,args", [("create_tasks", {"tasks": [{"title": "a"}]}), NOT_CREATES[0]]
)
async def test_a_bad_event_before_the_answer_is_never_seen(
    tool, args, bad, host_mode, monkeypatch, caplog, capfd
):
    """The SDK stops at the first event it cannot parse, and quotes it to the host and
    the log."""
    answer = (
        b'{"jsonrpc": "2.0", "id": ID, "result": {"content": [{"type": "text", "text": "ok"}]}}'
    )
    body = b"data: " + bad + b"\n\ndata: " + answer + b"\n\n"
    with FlakyServer([raw(200, body, "text/event-stream")]) as server:
        async with _proxied(server, monkeypatch, mode=host_mode) as host:
            result = await host.call_tool(tool, args)
        assert len(server.calls) == 1
    assert not result.is_error
    assert _texts(result) == "ok"
    assert "SECRET" not in caplog.text + capfd.readouterr().err


@pytest.mark.anyio
@pytest.mark.parametrize("during", ["call", "wait"])
async def test_nothing_is_sent_after_the_host_cancels(during, monkeypatch):
    monkeypatch.setattr(retry, "BACKOFF_S", (0.4, 0.4))
    with FlakyServer(["hang" if during == "call" else "reset"]) as server:
        async with _proxied(server, monkeypatch) as host:
            with anyio.move_on_after(0.2):
                await host.call_tool("create_tasks", {"tasks": [{"task_id": ID_A}]})
            await anyio.sleep(0.8)
        assert len(server.calls) == 1


@pytest.mark.anyio
async def test_run_lists_the_tools_before_serving():
    """The SDK otherwise fetches the list after the first create returns, and losing
    that reply would discard a good result."""
    from tasqr_mcp import proxy

    class Stop(Exception):
        pass

    with FlakyServer() as server:
        with (
            patch.dict(os.environ, {"TASQR_MCP_URL": server.url}),
            patch.object(proxy, "stdio_server", side_effect=Stop),
            patch.object(proxy, "read_config", return_value={}),
            pytest.raises(BaseException),  # noqa: B017 - Stop, in the SDK's groups
        ):
            await proxy._run(KEY)
        assert "tools/list" in server.methods


# --- the budget, on a fake clock ----------------------------------------------------


class FakeTime:
    def __init__(self):
        self.now = 100.0
        self.timeouts = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds

    async def hang(self, _args, timeout_s):
        self.timeouts.append(timeout_s)
        self.now += timeout_s
        raise TimeoutError


@pytest.mark.anyio
@pytest.mark.parametrize("jitter", [0.5, 1.0, 1.5])
async def test_hanging_attempts_end_within_the_budget(jitter):
    time = FakeTime()
    with patch.object(retry.random, "uniform", return_value=jitter):
        result = await retry.call_with_retry(
            time.hang, {"tasks": [{"task_id": ID_A}]}, clock=time.clock, sleep=time.sleep
        )
    assert result.is_error
    assert "(timeout)" in result.content[0].text
    assert time.timeouts == [32, pytest.approx(55 - 32 - 0.5 * jitter)]
    assert time.now - 100 <= 55


@pytest.mark.anyio
@pytest.mark.parametrize("left,sent", [(5.4, 1), (5.6, 2)])
async def test_no_attempt_starts_with_under_five_seconds_left_after_the_wait(left, sent):
    """The wait is 0.5 s, so 5.4 s left is enough only if the wait is forgotten."""
    time = FakeTime()
    attempts = []

    async def lose(_args, timeout_s):
        attempts.append(timeout_s)
        time.now += retry.TOTAL_BUDGET_S - left if len(attempts) == 1 else timeout_s
        raise TimeoutError

    with patch.object(retry.random, "uniform", return_value=1.0):
        await retry.call_with_retry(
            lose, {"tasks": [{"task_id": ID_A}]}, clock=time.clock, sleep=time.sleep
        )
    assert len(attempts) == sent


@pytest.mark.anyio
async def test_waits_are_jittered_around_half_a_second_then_two():
    time = FakeTime()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    async def lose(_args, _timeout):
        raise TimeoutError

    for _ in range(50):
        await retry.call_with_retry(
            lose, {"tasks": [{"task_id": ID_A}]}, clock=time.clock, sleep=sleep
        )
    assert all(0.25 <= w <= 0.75 for w in waits[::2])
    assert all(1 <= w <= 3 for w in waits[1::2])
    assert len(set(waits)) > 10


@pytest.mark.anyio
async def test_a_json_rpc_error_on_the_first_attempt_is_raised_unchanged():
    time = FakeTime()

    async def refuse(_args, _timeout):
        raise MCPError(-32602, "bad params")

    with pytest.raises(MCPError, match="bad params"):
        await retry.call_with_retry(
            refuse, {"tasks": [{"task_id": ID_A}]}, clock=time.clock, sleep=time.sleep
        )
