import os
import sys
import uuid

import anyio
import httpx2
from mcp import MCPError, types
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server
from mcp.server.stdio import stdio_server

from .credentials import read_config
from .crypto import ENCRYPT_LIST_TOOLS, ClientCrypto, ClientCryptoError
from .http import http_status, lost_reply, make_client
from .retry import call_once, call_with_retry, create_ids, error_result

_DEFAULT_MCP_URL = "https://mcp.tasqr.ai/mcp"


def _mcp_url() -> str:
    return os.environ.get("TASQR_MCP_URL") or read_config().get("mcp_url") or _DEFAULT_MCP_URL


def _upstream_client(http_client: httpx2.AsyncClient) -> Client:
    """The upstream connection to mcp.tasqr.ai, era-negotiated.

    `mode="auto"` is the whole point. MCP 2026-07-28 deletes the `initialize`
    handshake, and a legacy client meeting a modern server does not degrade — it
    fails at process startup, so the symptom is "the MCP server won't start".
    Auto sends a `server/discover` probe and falls back to the handshake on
    anything that is not positive modern evidence, which means one proxy build
    works against both eras and the server can flip without a flag day.

    We do NOT hand-write that negotiation: `mcp.client._probe` owns it, including
    the awkward cases (a `-32022` answer to the fallback handshake re-probes at a
    mutual version). This is §7.2's "the proxy is our dual-era shim" — supplied by
    the SDK rather than maintained here.

    The trap this replaces: migrating to the mcp 2.x SDK gave the proxy the
    capability but not the behavior. `ClientSession(...)` + `.initialize()` sends
    at LATEST_HANDSHAKE_VERSION and raises on any non-handshake reply — an
    explicitly legacy path that never probes. Being on a modern SDK is not the
    same as speaking the modern protocol.

    `server` is the transport instance, not a URL string: auth rides on an httpx
    client we build, and passing a string would have the SDK build its own,
    unauthenticated one. The default `CacheConfig` is kept so a modern server's
    `ttlMs`/`cacheScope` on tools/list are honored.
    """
    return Client(
        server=streamable_http_client(_mcp_url(), http_client=http_client),
        mode="auto",
    )


class BadArguments(Exception):
    """The call is malformed in a way that must not reach the server."""


def prepare_args(name: str, args: dict) -> dict:
    """A copy of the arguments, with an id on every task to be created.

    The id is what makes a create safe to send again: the server recognizes it and
    returns the task it already made. An id the caller chose is kept.

    A list sent as a string is refused here rather than upstream, because a client-
    encrypted organization's text would leave the machine unencrypted.
    """
    if name not in ENCRYPT_LIST_TOOLS:
        return args
    list_key = ENCRYPT_LIST_TOOLS[name][0]
    items = args.get(list_key)
    if not isinstance(items, list):
        raise BadArguments(f"'{list_key}' must be a list of objects.")
    if name == "create_tasks":
        items = [
            {**item, "task_id": item.get("task_id") or str(uuid.uuid4())}
            if isinstance(item, dict)
            else item
            for item in items
        ]
    return {**args, list_key: items}


def _handlers(upstream: Client, crypto):
    """The two request handlers this proxy serves, bound to an upstream client.

    Built apart from the Server so tests can drive them directly: the SDK takes
    handlers as constructor callables, so there is no decorator to reach for.
    """

    async def on_list_tools(_ctx, params: types.PaginatedRequestParams | None):
        # Straight pass-through, pagination included — whatever the server
        # offers, and whichever page of it was asked for. Client takes the cursor
        # as a keyword (it owns the cache lookup that a params object would skip).
        return await upstream.list_tools(cursor=params.cursor if params else None)

    async def on_call_tool(_ctx, params: types.CallToolRequestParams):
        name = params.name

        async def send(args: dict, timeout_s: float):
            # Around the whole attempt: the SDK's own read timeout starts only once the
            # request is written, so it never starts if the writer is blocked.
            with anyio.fail_after(timeout_s):
                return await upstream.call_tool(name, args)

        try:
            args = prepare_args(name, params.arguments or {})
            if crypto:
                args = crypto.encrypt_args(name, args)
            if create_ids(name, args):
                result = await call_with_retry(send, args)
            else:
                result = await call_once(name, lambda: upstream.call_tool(name, args))
            if crypto:
                result = crypto.decrypt_result(name, result)
            return result
        except (BadArguments, ClientCryptoError) as exc:
            return error_result(str(exc))

    return on_list_tools, on_call_tool


def _server(upstream: Client, crypto) -> Server:
    """The local stdio server, advertising what the upstream server advertises.

    The server's `instructions` are relayed, not set here: with tool search on, a
    client sees only tool names and these instructions at session start, so they
    decide whether a model goes looking for the tools. Relaying keeps the server
    the one place that text is written — editing it ships with a server deploy,
    not a client release. Upstream sending none means we advertise none.
    """
    on_list_tools, on_call_tool = _handlers(upstream, crypto)
    return Server(
        "tasqr-mcp",
        instructions=upstream.instructions,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


async def _run(api_key: str) -> None:
    cfg = read_config()
    crypto = None
    if cfg.get("kms_key_id"):
        crypto = await ClientCrypto.init(cfg)

    # The transport takes no headers of its own — auth rides on a client we build,
    # and building it means we close it (the transport only manages the lifecycle
    # of a client it created itself).
    http_client = make_client(api_key)

    # Client owns the connect: it enters the transport, builds the session, and
    # negotiates era (see _upstream_client). There is no explicit initialize()
    # here on purpose — calling one would force the legacy handshake and undo it.
    async with (
        http_client,
        _upstream_client(http_client) as upstream,
    ):
        # The SDK checks each result against the tool's schema, fetching the tool list
        # if it has none. Without this that happens after the first create returns, and
        # losing that reply would discard a good result.
        await upstream.list_tools()
        server = _server(upstream, crypto)

        async with stdio_server() as (reader, writer):
            await server.run(
                reader,
                writer,
                server.create_initialization_options(),
            )


def _startup_error(exc: BaseException) -> str:
    """What to print when the proxy cannot run. Exception groups are unwrapped first.

    A failure to reach the server is named by its status or class: the printed exception
    can hold a URL or the server's reply.
    """
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    lost, refused = lost_reply(exc), http_status(exc)
    if isinstance(exc, httpx2.HTTPStatusError):  # from the encryption key lookup
        status = exc.response.status_code
        lost, refused = (f"HTTP {status}", None) if status >= 500 else (None, f"HTTP {status}")
    elif isinstance(exc, httpx2.RequestError):
        lost = type(exc).__name__
    elif isinstance(exc, MCPError) and not lost and not refused:
        refused = f"error {exc.code}"
    if lost:
        return f"could not reach the Tasqr server ({lost}). Check your connection and try again."
    if refused:
        hint = " Your API key may be invalid or revoked." if refused == "HTTP 401" else ""
        return f"the Tasqr server refused the connection ({refused}).{hint}"
    return str(exc)


def run(api_key: str) -> None:
    try:
        anyio.run(_run, api_key)
    except KeyboardInterrupt:
        pass
    except (Exception, BaseExceptionGroup) as exc:
        print(f"tasqr-mcp: {_startup_error(exc)}", file=sys.stderr)
        sys.exit(1)
