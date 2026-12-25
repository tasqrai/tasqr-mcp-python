# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`tasqr-mcp` is a thin local MCP proxy. It runs as a stdio process, authenticates with a Tasqr API key, and forwards every `list_tools`/`call_tool` request to the remote Tasqr Lambda MCP server over streamable HTTP (`https://mcp.tasqr.ai/mcp` by default). The actual task-management logic (task storage, claiming, tags, etc.) lives server-side — this repo does not implement it. The only substantial local logic is credential/auth bootstrapping and optional client-side (BYOK) encryption of task fields before they leave the process.

## Commands

```bash
# Install for local dev (editable + dev deps)
pip install -e ".[dev]"

# Run the full test suite
uv run pytest        # or: pytest

# Run a single test file / test
uv run pytest tests/test_crypto.py
uv run pytest tests/test_crypto.py::test_create_task_encrypts_title

# Lint / format
uv run ruff check .
uv run ruff format .

# Run against a local dev server instead of production
TASQR_MCP_URL=http://localhost:8000/mcp uvx tasqr-mcp

# Check version / run the CLI directly
tasqr-mcp --version
```

Lint and format with `ruff check .` and `ruff format .` (configured in `pyproject.toml`, line length 100). CI fails on either. There is no type checker configured.

**`main` takes changes only through a pull request whose `ci-passed` check is green on a branch that is up to date with `main`** (a repository ruleset, added 2026-12-05). `ci-passed` is the last job in `ci.yml` and stands for every other job through its `needs` list, so a new CI job is required by adding it there, and a matrix change needs no settings edit. Renaming or removing `ci-passed` blocks every merge until the ruleset is changed to match. The up-to-date requirement is what makes a green check mean the change passes against `main` as it is now, not as it was when CI last ran. CI runs on pull requests and on pushes to `main`; a push to any other branch runs nothing until it has a pull request.

Tests use `pytest-anyio` (`pytest_plugins = ('anyio',)` in `tests/conftest.py`), so any `@pytest.mark.anyio` test runs once under `asyncio` and once under `trio` — expect `[asyncio]`/`[trio]` variants in test output.

## Releasing

Merge the version bump to `main` first. The version is written in both `pyproject.toml` and `src/tasqr_mcp/__init__.py`, and a test fails if they differ. Then run these from an up-to-date `main`:

```bash
# 1. Tag. This runs the tests and the build, and publishes nothing.
git tag -a vX.Y.Z -m vX.Y.Z && git push origin vX.Y.Z

# 2. Publish to PyPI. Run it from the tag; from a branch it fails before uploading.
gh workflow run release.yml --repo tasqrai/tasqr-mcp-python --ref vX.Y.Z
```

Homebrew needs no step here. The tap checks PyPI every day and updates itself once the release is a day old, a wait that gives a compromised release time to be caught. Once that day has passed, you can skip the wait for the next daily check with `gh workflow run update-formula.yml --repo tasqrai/homebrew-tasqr`. That uses your own `gh` login on purpose, so this repo holds no token for the tap.

## Architecture

**Entry point** (`__main__.py`): reads the API key via `credentials.read_api_key()`. If missing and stdin is a TTY, runs the GitHub Device Flow signup (`device_flow.py`) and persists the resulting key; otherwise exits with an error telling the user to run `uvx tasqr-mcp` interactively first. Then hands off to `proxy.run(api_key)`.

**Proxy loop** (`proxy.py`): opens a `streamable_http_client` session to the upstream Tasqr MCP server, then starts a local `mcp.server.Server` over stdio that mirrors it — `on_list_tools` passes the upstream listing through directly (cursor included), `on_call_tool` optionally encrypts args before forwarding and decrypts the result after. Both handlers come from `_handlers(upstream, crypto)` and are passed to the `Server` constructor: the SDK registers handlers as constructor callables, not decorators, and building them apart from the server is what makes them testable (`tests/test_handlers.py`) without a live connection. `_server(upstream, crypto)` builds that `Server` and relays the upstream server's `instructions` verbatim (`None` stays `None`) — with tool search on they are most of what a client sees at session start, and relaying them keeps the server the only place that text is written (`tests/test_server.py` connects a real in-process client over both protocol eras). The transport takes no `headers=` of its own — auth rides on an `httpx2.AsyncClient` the proxy builds and therefore closes (the transport only manages a client it created itself). A `kms_key_id` in the credentials config is *necessary but not sufficient* to encrypt: it only makes the proxy ask. The server has the final say (see BYOK below) and can refuse, in which case `ClientCrypto` is never constructed and the proxy exits with a `ManagedOrgError`. With no `kms_key_id`, nothing is encrypted.

**Dependency ceilings** (`pyproject.toml`): every runtime dep is capped at its next major, and `tests/test_dependency_bounds.py` fails if a new one is added uncapped. `uvx --from git+…` ignores `uv.lock` and resolves fresh on every launch, so an uncapped floor ships the next major to every user the day it lands — which is how mcp 2.0 (renamed `streamablehttp_client`) broke every launch at once. Lifting a cap belongs in the same commit as the migration it needs. Floors are versions the suite has passed against, not the oldest that might work — a fresh launch takes the newest anyway, so the floor only matters to someone installing this as a library. Because every user runs the newest-in-range tree, the `fresh-deps` workflow installs fresh and runs the suite daily: `ci` only does that on push, and the index changes between pushes while our code doesn't. The JS proxy caps the same way (a tilde on its MCP SDK) and has the same daily job.

**Lost replies** (`src/tasqr_mcp/http.py`, `src/tasqr_mcp/retry.py`): a dropped connection, a cut-off reply, a timeout or a 500, 502, 503 or 504 all mean the request may have been applied. The HTTP layer reads each POST reply in full and turns all but our own timeout into one error; `lost_reply` recognizes both. A reply the SDK could not parse counts as cut off. `create_tasks` is then sent again, up to twice within 55 s (hosts built on the TypeScript SDK give up at 60 s). This is safe only because `prepare_args` puts a `task_id` on every item, by which the server recognizes a repeat. Rules that hold it together:

- **Retry nothing else.** No other tool has ids the server can recognize a repeat by. A create with an item that has no id is not retried either.
- **Encrypt once, resend the same payload.** Encrypting again gives different bytes, which the server refuses as different content.
- **A 4xx, a tool error or a cancellation is never retried.**
- **Errors we write are returned as results with `isError`, not raised**, and hold fixed text, the HTTP status or error class, and task ids: never a response body, URL, header or printed exception. Only a JSON-RPC error on a first attempt is raised as it came. On the 2026 protocol the SDK replaces a raised exception with `Internal server error`.
- **Do not pass `transport=` to the HTTP client.** It turns off proxy settings from the environment (`HTTPS_PROXY`).
- **The SDK gets one message its own parser has accepted, never the raw body.** It quotes whatever it cannot parse to the host and to stderr.
- **A refusal (3xx or 4xx) is reported by its status alone**, unless it carries a JSON-RPC error, which the SDK may act on. Only a redirect that repeats the POST on the same origin is followed.
- **A notification gets 2 s and may fail silently.** The SDK sends them from its only writer loop, so one that hangs would block every later call. `notifications/cancelled` does not wait even that long: it is sent from a task of its own, and also closes the connection of the call it names, which the SDK leaves open on the handshake-era protocol.

`tests/flaky_server.py` is a local server that loses replies in each of these ways.

**Credentials/config** (`credentials.py`): all local state lives in one INI file — `~/.config/tasqr/credentials` (or `%APPDATA%\tasqr\credentials` on Windows), keyed by profile (`[default]`, overridable via `TASQR_PROFILE`). Holds `api_key`, and optionally `kms_key_id`, `aws_profile`, `mcp_url`, `auth_url`, `api_url`, and a cached `wrapped_dek`. Config precedence throughout the codebase is: env var → credentials file → hardcoded default (see `_mcp_url()` in `proxy.py` and `_auth_url()` in `device_flow.py` for the pattern).

**Client-side encryption / BYOK** (`crypto.py` + `fetch_or_generate_dek` in `credentials.py`): when a `kms_key_id` is configured, `ClientCrypto.init()` runs once at proxy startup and resolves a single AES-256 data encryption key (DEK).

**The server decides whether we may encrypt at all — never local config.** `GET /org/dek` is consulted *first*, before any local state is touched:
1. **409** → the org is server-managed. Raise `ManagedOrgError`; do **not** construct `ClientCrypto`, even though `kms_key_id` is set. Client-encrypting here would corrupt the data for every other reader (dashboard, REST, other agents) and make it unrecoverable if the client key is lost.
2. **200** → the org is `client_byok`. Only now is the cached `wrapped_dek` safe to use: KMS `Decrypt` it (saving a round trip). If that fails (stale ciphertext), delete the cached value and fall back to the server's blob.
3. **404** → BYOK-eligible but unenrolled. Generate a DEK via KMS `GenerateDataKey`, `PUT /org/dek` to register it (racing PUTs resolve via a 409 → re-fetch-the-winner path), then cache the wrapped form locally.

This ordering is load-bearing. Never unwrap the cached `wrapped_dek` without first confirming with the server that the org is `client_byok` — a local short-circuit would client-encrypt against a managed org, and the server would then wrap that ciphertext again with the org DEK, leaving the data readable only by a key it has no record of.

This is a hard invariant covered by `tests/test_kms_count.py`: exactly one KMS `Decrypt` call happens per proxy session (at init), and zero further KMS calls occur no matter how many tool calls follow — all subsequent encrypt/decrypt is pure in-memory AES-256-GCM using the resolved DEK. Don't add code paths that call KMS outside of `fetch_or_generate_dek`.

Field-level encryption is declarative, driven by lookup tables in `crypto.py` that are **keyed by server tool name**. The server's task tools are all array-taking (`create_tasks`, `update_tasks`, `get_tasks`, plus `list_tasks` / `claim_next_task`) — a single task is just a list of one — so:
- `ENCRYPT_LIST_TOOLS` — outbound args holding a list of task-like objects, each item encrypted per the field list (`create_tasks`'s `tasks[]`, `update_tasks`'s `updates[]`). There is no single-object encrypt table — every task tool the server exposes is array-taking.
- `DECRYPT_TOOLS` / `TASK_DEC_FIELDS` — which inbound tool responses get decrypted, including nested shapes (`claim_next_task`'s `{"task": {...}}`, and the `{"tasks": [...]}` envelope returned by both `list_tasks` and `get_tasks`, which also carries `history[].note` entries).
- `PLAIN_ITEM_FIELDS` — the item fields of each `ENCRYPT_LIST_TOOLS` tool that go readable (ids, refs, status, priority, assignee, tags, project, blockers, and on updates `cost` and `agent_id`). `project` is a tag key (the server stores it in `tags`), so it tells the server nothing tags didn't.
- `PLAIN_TOOLS` — every other tool an encrypting proxy sends, with the only arguments each may carry. `REFUSED_TOOLS` are refused outright: `search_tasks` and `plan_tasks` carry task text the server can't use for an encrypted org, and `create_runbook`, `update_runbook` and `suggest_runbook_change` carry a runbook's topic and body (runbooks are read-only for encrypted orgs until their bodies are encrypted; Stephen's call, Dec 25).

**Outbound fails closed (since 0.1.6).** `encrypt_args` refuses, with a `ClientCryptoError` that names the key and never its value, any tool in no table, any argument a tool doesn't list, and any item field in neither its encrypt list nor `PLAIN_ITEM_FIELDS`. The proxy turns that into an error result, and nothing is sent. Before 0.1.6 all three went out in plain text. The readable item fields are also shape-checked (UUIDs, a known `status`, lists of strings, a well-formed `cost`), so text put in the wrong field is refused rather than sent readable. On a create, an unknown key set to null is dropped instead (the server ignores unknown create keys, and a null carries nothing). The cost is deliberate: a tool, argument or field the server adds is unusable for encrypted orgs until a release lists it. `tests/test_tool_surface.py` compares the tables with `tests/fixtures/server_tool_surface.json`, a byte-for-byte copy of the server repo's `services/mcp/tests/fixtures/tool_surface.json` (pinned there by `test_tool_surface.py`), so the server failing its test, then this one failing on the copied snapshot, is how a new name gets decided. Copy the snapshot in both ports in the same change, byte for byte.

The decrypt lookup still **fails open**: a response from a tool not in `DECRYPT_TOOLS` is passed through as it came, ciphertext and all. A rename server-side is a breaking change here — grep the tables for the old name and sync both this repo and `tasqr-mcp-node` in the same change. Tests don't catch this on their own: a suite written against a stale tool name still passes, because "no plaintext in logs" is trivially true when nothing is encrypted. Assert on the ciphertext (`_is_enc_marker`), not on the absence of plaintext.

Encrypted values are JSON "marker" objects: `{"__tasqr_enc__": 2, "n": <base64 nonce>, "ct": <base64 ciphertext+tag>}`. Dict-typed fields (`metadata`, `output`) are JSON-serialized before encryption and the marker is embedded as a dict (not a string) so the field still validates against the server's `dict | None` pydantic schema. When adding a new tool that should be encrypted, add it to the appropriate table rather than special-casing it in `encrypt_args`/`decrypt_result`.

**AAD binding (format v2 — the only format).** Every ciphertext carries GCM associated data `v2|{org_id}|{task_id}|{field}`, so a blob only decrypts in the exact slot it was sealed for — relocating it across fields, tasks, or orgs is a hard `InvalidTag` failure. The pieces of that string are byte-exact contracts:
- `org_id` comes verbatim from `/org/dek` (the server added it to the 200 and PUT-201 bodies for exactly this purpose); `fetch_or_generate_dek` returns `(dek, source, org_id)` and refuses to run against a server that doesn't send it.
- `task_id`: on `create_tasks` the proxy **mints** each item's id (canonical lowercase `uuid4`) before encrypting and sends it with the call — the server stores it as the primary key and rejects (never overwrites) an existing id. On `update_tasks` the item's own `task_id` is used; an update item with encryptable fields but no `task_id` raises `ClientCryptoError` rather than sending plaintext.
- Decrypt-side reconstruction: a task's fields and its `history[].note` were sealed under the task's own id; a `dependencies[].title` is the **blocker's** ciphertext, sealed under the blocker's id — rebuild from `dep["task_id"]`, never the enclosing task's.

Version handling: `_decrypt_str` reads the marker's `__tasqr_enc__` value and raises the typed `UnsupportedCiphertextError` (naming the version) for anything ≠ 2. **There is no v1 read path** — v1 was a dead pre-release format (no AAD) that no released client ever wrote; do not add compatibility for it. The relocation-must-fail tests in `tests/test_crypto.py` are what prove the AAD is actually wired in on both sides — a round-trip test alone passes even when no AAD is sent at all; keep them.

**The server uses this same binding.** Tasqr-managed (non-BYOK) orgs are encrypted server-side under the identical `v2|{org_id}|{task_id}|{field}` AAD (`services/shared/src/tasqr/crypto.py` in the `llm_task_tracker` repo), and the server likewise has no v1 reader. The two never decrypt each other's blobs — a managed org's data never passes through this proxy's crypto, and a BYOK org's never passes through the server's — so the formats can't break each other at runtime. Keep them identical anyway: one format, one mental model, and one thing to reason about when auditing.

**Device flow** (`device_flow.py`): GitHub OAuth Device Flow used only for first-time signup. Polls GitHub for a token, then exchanges it with the Tasqr auth service (`POST {auth_url}/device`), which may prompt the user to pick a workspace (`_prompt_choice`) if their GitHub account belongs to multiple.

**Logging** (`logging.py`): append-only JSON-lines event log. Only structured event metadata is ever logged (e.g. `kms_decrypt`, `dek_loaded`, `encrypt`/`decrypt` with field *names*, never values) — never log plaintext DEK material or task content.

Level and path are configurable, both following the usual env var → credentials file → default precedence: `log_level` (`TASQR_LOG_LEVEL`) and `log_path` (`TASQR_LOG`, default `~/.config/tasqr/tasqr-mcp.log`). Levels are `off` (**default** — logging is opt-in; nothing touches disk unless asked for) / `info` / `debug`, and each event is assigned a level in `_EVENT_LEVEL`: lifecycle events (`dek_loaded`, `kms_decrypt`, ~once per session) are `info`; per-tool-call events (`encrypt`, `decrypt`) are `debug`. An event missing from the table defaults to `info` so a new event stays visible rather than silently vanishing. An *absent* level means `off`, but a level that is set-but-unrecognised (`debbug`) falls back to `info` rather than `off` — the user plainly wanted logging, so a typo must not silently give them none.

When adding an event, add it to `_EVENT_LEVEL` (in **both** ports). Note that any test asserting "no plaintext in the log" must pin `TASQR_LOG_LEVEL=debug` **and** assert the event was actually written — otherwise the assertion is trivially true when nothing is logged, which is the same fail-open trap as the crypto tables.
