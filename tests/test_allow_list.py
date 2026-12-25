"""An encrypting proxy sends only what its tables know, and refuses the rest.

Before 0.1.6, encrypt_args encrypted a fixed list of fields and passed everything
else through: a misspelled field, an extra argument, or any tool outside the
encrypt table left the machine in plain text. These pin that each is now refused,
that the error names the key but never its value, and that what is meant to go
readable still does. Mirrors tests/test_allow_list.test.js in the Node port.
"""

import json
import os
import re
from unittest.mock import AsyncMock

import pytest
from mcp import types

from tasqr_mcp.crypto import (
    PLAIN_TOOLS,
    REFUSED_TOOLS,
    ClientCrypto,
    ClientCryptoError,
    _is_enc_marker,
)

ORG = "00000000-0000-4000-8000-000000000001"
TID = "22222222-0000-4000-8000-000000000002"
SECRET = "the launch date is March 3"


def crypto():
    return ClientCrypto(os.urandom(32), ORG)


def refuses(tool, args, pattern):
    with pytest.raises(ClientCryptoError) as exc:
        crypto().encrypt_args(tool, args)
    message = str(exc.value)
    assert re.search(pattern, message), message
    assert SECRET not in message, f"the error leaked the value: {message}"


# ── unknown item fields ──────────────────────────────────────────────────────


def test_an_unknown_key_on_a_new_task():
    refuses(
        "create_tasks",
        {"tasks": [{"title": "t", "description": "d", "details": SECRET}]},
        r'tasks\[0\]: refused unknown field "details"',
    )


def test_a_misspelled_field_is_not_taken_for_the_real_one():
    refuses("create_tasks", {"tasks": [{"Title": SECRET, "description": "d"}]}, r'"Title"')


def test_an_unknown_key_on_an_update():
    refuses(
        "update_tasks",
        {"updates": [{"task_id": TID, "summary": SECRET}]},
        r'updates\[0\]: refused unknown field "summary"',
    )


def test_an_update_only_field_on_a_create():
    # status and agent_id are readable on an update; a create doesn't take them.
    refuses(
        "create_tasks",
        {"tasks": [{"title": "t", "description": "d", "status": SECRET}]},
        r'"status"',
    )


def test_a_later_item_is_checked_too():
    refuses(
        "create_tasks",
        {"tasks": [{"title": "ok", "description": "d"}, {"title": "t", "notes": SECRET}]},
        r"tasks\[1\]",
    )


def test_many_unknown_keys_are_named_a_few_at_a_time():
    item = {"task_id": TID, **{f"k{i}": SECRET for i in range(8)}}
    refuses("update_tasks", {"updates": [item]}, r"and 3 more")


def test_a_long_key_is_cut_in_the_error():
    with pytest.raises(ClientCryptoError) as exc:
        crypto().encrypt_args("update_tasks", {"updates": [{"task_id": TID, "x" * 500: SECRET}]})
    assert "x" * 65 not in str(exc.value)


# ── readable fields of the wrong shape ───────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "extra", "pattern"),
    [
        ("create_tasks", {"tags": {"note": SECRET}}, r"'tags' must be a list of strings"),
        ("create_tasks", {"blocked_by": [{"note": SECRET}]}, r"'blocked_by' must be a list"),
        ("create_tasks", {"task_id": SECRET}, r"'task_id' must be a canonical lowercase UUID"),
        ("create_tasks", {"parent_task_id": SECRET}, r"'parent_task_id' must be a canonical"),
        ("create_tasks", {"priority": SECRET}, r"'priority' must be a whole number"),
        ("create_tasks", {"assignee": {"note": SECRET}}, r"'assignee' must be a string"),
        ("create_tasks", {"project": {"note": SECRET}}, r"'project' must be a string"),
        ("update_tasks", {"project": [SECRET]}, r"'project' must be a string"),
        ("update_tasks", {"status": SECRET}, r"'status' must be one of"),
        ("update_tasks", {"cost": {"note": SECRET}}, r"'cost' takes only"),
        ("update_tasks", {"cost": {"amount": 1, "currency": SECRET}}, r"three-letter"),
        ("update_tasks", {"cost": {"session_ids": [SECRET]}}, r"session ids"),
        ("update_tasks", {"cost": {"tokens": {SECRET: {"input": 1}}}}, r"model names"),
        ("update_tasks", {"agent_id": [SECRET]}, r"'agent_id' must be a string"),
    ],
)
def test_a_readable_field_of_the_wrong_shape(tool, extra, pattern):
    if tool == "create_tasks":
        args = {"tasks": [{"title": "t", "description": "d", **extra}]}
    else:
        args = {"updates": [{"task_id": TID, **extra}]}
    refuses(tool, args, pattern)


def test_get_tasks_ids_that_are_not_strings():
    refuses("get_tasks", {"task_ids": [{"note": SECRET}]}, r"'task_ids' must be a list of strings")


def test_a_real_cost_goes_readable():
    cost = {
        "amount": 1.25,
        "currency": "USD",
        "estimated": False,
        "tokens": {"claude-x": {"input": 10, "output": 2}},
        "session_ids": ["s-1"],
    }
    [sent] = crypto().encrypt_args("update_tasks", {"updates": [{"task_id": TID, "cost": cost}]})[
        "updates"
    ]
    assert sent["cost"] == cost


# ── names in errors, and None on a create ────────────────────────────────────


def test_a_key_outside_ascii_is_escaped_like_the_node_port():
    with pytest.raises(ClientCryptoError) as exc:
        crypto().encrypt_args("update_tasks", {"updates": [{"task_id": TID, "a\u202eb😀": 1}]})
    assert '"a\\u202eb\\ud83d\\ude00"' in str(exc.value)


def test_a_non_string_key_is_refused():
    refuses("update_tasks", {"updates": [{"task_id": TID, 7: SECRET}]}, r'"7"')


def test_an_unknown_key_set_to_none_on_a_create_is_dropped():
    [sent] = crypto().encrypt_args(
        "create_tasks",
        {"tasks": [{"title": "t", "description": "d", "output": None, "note": None, "cost": None}]},
    )["tasks"]
    assert not {"output", "note", "cost"} & set(sent)


def test_an_unknown_key_set_to_none_on_an_update_is_still_refused():
    refuses("update_tasks", {"updates": [{"task_id": TID, "summary": None}]}, r'"summary"')


# ── unknown arguments ────────────────────────────────────────────────────────


def test_an_argument_beside_tasks():
    refuses(
        "create_tasks",
        {"tasks": [{"title": "t", "description": "d"}], "context": SECRET},
        r"create_tasks: refused unknown argument \"context\" beside 'tasks'",
    )


def test_an_argument_beside_updates():
    refuses(
        "update_tasks",
        {"updates": [{"task_id": TID, "note": "n"}], "note": SECRET},
        r"\"note\" beside 'updates'",
    )


def test_an_unknown_argument_on_a_tool_sent_readable():
    refuses(
        "list_tasks",
        {"status": "pending", "query": SECRET},
        r'list_tasks: refused unknown argument "query"',
    )


@pytest.mark.parametrize("args", [None, [], "text"])
def test_arguments_that_are_not_an_object(args):
    with pytest.raises(ClientCryptoError):
        crypto().encrypt_args("get_quota", args)


# ── tools outside the tables ─────────────────────────────────────────────────


def test_a_tool_the_client_does_not_know():
    refuses("summarize_tasks", {"text": SECRET}, r'Refused the tool "summarize_tasks"')


@pytest.mark.parametrize("tool", REFUSED_TOOLS)
def test_refused_tools_always(tool):
    refuses(
        tool,
        {"goal": SECRET, "query": SECRET},
        rf"{tool} isn't available with client-side encryption",
    )


# ── what is meant to go readable still does ──────────────────────────────────


@pytest.mark.parametrize("tool", sorted(PLAIN_TOOLS))
def test_every_readable_tool_with_all_its_arguments(tool):
    args = {k: [TID] if k == "task_ids" else "v" for k in PLAIN_TOOLS[tool]}
    assert crypto().encrypt_args(tool, args) == args
    assert crypto().encrypt_args(tool, {}) == {}


def test_every_readable_field_of_a_new_task_and_its_text_encrypted():
    item = {
        "task_id": TID,
        "ref": "a",
        "parent_task_id": "44444444-0000-4000-8000-000000000004",
        "assignee": "self",
        "priority": 2,
        "tags": ["x"],
        "project": "apollo",
        "blocked_by": ["ref:b"],
        "title": SECRET,
        "description": SECRET,
        "metadata": {"k": SECRET},
    }
    [sent] = crypto().encrypt_args("create_tasks", {"tasks": [item]})["tasks"]
    for k in (
        "task_id",
        "ref",
        "parent_task_id",
        "assignee",
        "priority",
        "tags",
        "project",
        "blocked_by",
    ):
        assert sent[k] == item[k], k
    for k in ("title", "description", "metadata"):
        assert _is_enc_marker(sent[k]), k
    assert SECRET not in json.dumps(sent)


def test_a_project_on_an_update_goes_readable_and_an_empty_one_too():
    moved, cleared = crypto().encrypt_args(
        "update_tasks",
        {
            "updates": [
                {"task_id": TID, "project": "apollo", "note": SECRET},
                {"task_id": TID, "project": ""},
            ]
        },
    )["updates"]
    assert moved["project"] == "apollo"
    assert _is_enc_marker(moved["note"])
    assert cleared["project"] == ""


def test_cost_and_agent_id_on_an_update_go_readable():
    cost = {"amount": 1.25, "currency": "USD", "session_ids": ["s1"]}
    [sent] = crypto().encrypt_args(
        "update_tasks",
        {
            "updates": [
                {
                    "task_id": TID,
                    "status": "completed",
                    "note": SECRET,
                    "cost": cost,
                    "agent_id": "a1",
                }
            ]
        },
    )["updates"]
    assert sent["cost"] == cost
    assert sent["agent_id"] == "a1"
    assert _is_enc_marker(sent["note"])


# ── through the proxy, a refusal sends nothing ───────────────────────────────

REFUSED = [
    ("create_tasks", {"tasks": [{"title": "t", "description": "d", "details": SECRET}]}),
    ("create_tasks", {"tasks": [{"title": "t", "description": "d"}], "extra": SECRET}),
    ("update_tasks", {"updates": [{"task_id": TID, "Note": SECRET}]}),
    ("plan_tasks", {"goal": SECRET}),
    ("search_tasks", {"query": SECRET}),
    ("brand_new_tool", {"text": SECRET}),
    ("list_tasks", {"status": "pending", "text": SECRET}),
]


def _upstream():
    session = AsyncMock()
    session.call_tool = AsyncMock(
        return_value=types.CallToolResult(content=[types.TextContent(type="text", text="{}")])
    )
    return session


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "args"), REFUSED)
async def test_a_refusal_sends_nothing(name, args):
    from tasqr_mcp.proxy import _handlers

    upstream = _upstream()
    _, on_call_tool = _handlers(upstream, crypto())

    result = await on_call_tool(None, types.CallToolRequestParams(name=name, arguments=args))

    assert result.is_error is True
    assert SECRET not in result.model_dump_json()
    upstream.call_tool.assert_not_awaited()


@pytest.mark.anyio
async def test_a_managed_org_sends_all_of_them_as_before():
    from tasqr_mcp.proxy import _handlers

    upstream = _upstream()
    _, on_call_tool = _handlers(upstream, None)

    for name, args in REFUSED:
        result = await on_call_tool(None, types.CallToolRequestParams(name=name, arguments=args))
        assert not result.is_error, name

    assert upstream.call_tool.await_count == len(REFUSED)


@pytest.mark.anyio
async def test_an_allowed_call_still_goes_encrypted():
    from tasqr_mcp.proxy import _handlers

    upstream = _upstream()
    _, on_call_tool = _handlers(upstream, crypto())

    await on_call_tool(
        None,
        types.CallToolRequestParams(
            name="create_tasks",
            arguments={"tasks": [{"title": SECRET, "description": SECRET, "tags": ["x"]}]},
        ),
    )

    upstream.call_tool.assert_awaited_once()
    name, sent = upstream.call_tool.await_args.args
    assert name == "create_tasks"
    assert SECRET not in json.dumps(sent)
    assert sent["tasks"][0]["tags"] == ["x"]
