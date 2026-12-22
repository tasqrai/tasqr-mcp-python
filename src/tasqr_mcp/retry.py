"""Sending a tool call upstream, and sending a create again when its reply is lost.

Only `create_tasks` is repeated, and only when every task carries its own id: the server
then recognizes the repeat and returns the tasks it already made. The same payload is
resent, never rebuilt, because encrypting again gives different bytes.
"""

import json
import random
import time

import anyio
from mcp import MCPError, types

from .http import http_status, lost_reply

MAX_RETRIES = 2
BACKOFF_S = (0.5, 2.0)
ATTEMPT_TIMEOUT_S = 32
# Hosts built on the TypeScript SDK give up at 60 s, and would never see our error.
TOTAL_BUDGET_S = 55
MIN_ATTEMPT_S = 5


def error_result(text: str) -> types.CallToolResult:
    """An error the host will see as written.

    Returned rather than raised: on the 2026 protocol the SDK replaces a raised
    exception's text with `Internal server error`.
    """
    return types.CallToolResult(content=[_text(text)], is_error=True)


def create_ids(tool_name: str, args: dict) -> list[str]:
    """The ids of a create that is safe to repeat, or an empty list if it is not."""
    items = args.get("tasks") if tool_name == "create_tasks" else None
    if not isinstance(items, list):
        return []
    ids = [item.get("task_id") if isinstance(item, dict) else None for item in items]
    return ids if all(isinstance(i, str) and i for i in ids) else []


async def call_once(tool_name: str, send) -> types.CallToolResult:
    """One attempt. Any failure becomes a result, except a JSON-RPC error from the server."""
    try:
        return await send()
    except Exception as exc:
        if label := lost_reply(exc):
            return error_result(
                f"{tool_name} got no reply ({label}). "
                "It may have been applied; check before repeating it."
            )
        if status := http_status(exc):
            return error_result(f"{tool_name} failed ({status}).")
        if isinstance(exc, MCPError):
            raise
        return error_result(
            f"{tool_name} failed ({type(exc).__name__}). "
            "It may have been applied; check before repeating it."
        )


async def call_with_retry(send, args: dict, *, clock=time.monotonic, sleep=anyio.sleep):
    """Send a create, and again if its reply is lost. `send(args, timeout_s)` is one attempt.

    Cancellation is not an `Exception`, so it passes straight through and stops the loop.
    """
    ids = ", ".join(create_ids("create_tasks", args))
    deadline = clock() + TOTAL_BUDGET_S
    lost = None
    for attempt in range(MAX_RETRIES + 1):
        if attempt:
            wait = BACKOFF_S[attempt - 1] * random.uniform(0.5, 1.5)
            if deadline - clock() - wait < MIN_ATTEMPT_S:
                break
            await sleep(wait)
        try:
            result = await send(args, min(ATTEMPT_TIMEOUT_S, deadline - clock()))
        except Exception as exc:
            if label := lost_reply(exc):
                lost = label
                continue
            status = http_status(exc)
            # Not an MCPError: the SDK got a reply and rejected it, so the call was applied.
            # Raised, its text would be logged to stderr, and it quotes the reply.
            if lost or not isinstance(exc, MCPError):
                return _unconfirmed("failed", status or type(exc).__name__, ids)
            if status:
                return error_result(f"create_tasks failed ({status}).")
            raise
        return _with_warning(result, ids) if lost else result
    return _unconfirmed("got no reply", lost, ids)


def _text(text: str) -> types.TextContent:
    return types.TextContent(type="text", text=text)


def _unconfirmed(what: str, label: str, ids: str) -> types.CallToolResult:
    return error_result(
        f"create_tasks {what} ({label}). The tasks may have been created. "
        f"Check these ids with get_tasks before creating them again: {ids}"
    )


def _with_warning(result: types.CallToolResult, ids: str) -> types.CallToolResult:
    """Name the ids if a retry did not fully succeed: the lost attempt may have."""
    if not result.is_error and not _is_partial(result):
        return result
    warning = _text(
        "An earlier attempt got no reply, so these tasks may already exist. "
        f"Check them with get_tasks: {ids}"
    )
    return result.model_copy(update={"content": [*result.content, warning]})


def _is_partial(result: types.CallToolResult) -> bool:
    payload = result.structured_content
    if payload is None and result.content and isinstance(result.content[0], types.TextContent):
        try:
            payload = json.loads(result.content[0].text)
        except ValueError:
            return False
    return isinstance(payload, dict) and payload.get("partial") is True
