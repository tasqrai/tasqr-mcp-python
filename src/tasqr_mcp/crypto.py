import base64
import json
import os
import re
import uuid

from .logging import log_event

ENC_MARKER = "__tasqr_enc__"
ENC_VERSION = 2

# Tools whose args hold a list of task-like dicts; each item is encrypted with the
# given field list. A single task is just a list of one. (Every task tool the server
# exposes is array-taking — there is no single-object encrypt table.)
ENCRYPT_LIST_TOOLS = {
    "create_tasks": ("tasks", ["title", "description", "metadata"]),
    "update_tasks": ("updates", ["title", "description", "metadata", "output", "note"]),
}

# The fields of an ENCRYPT_LIST_TOOLS item that go to the server as they are. The
# server needs each to store, route or count the work. An item key in neither this
# list nor the tool's encrypt list is refused, never sent (it could be anything, a
# typo of "description" included).
PLAIN_ITEM_FIELDS = {
    "create_tasks": [
        "task_id",
        "ref",
        "parent_task_id",
        "assignee",
        "priority",
        "tags",
        "project",
        "blocked_by",
    ],
    "update_tasks": [
        "task_id",
        "status",
        "assignee",
        "priority",
        "tags",
        "project",
        "blocked_by",
        "cost",
        "agent_id",
    ],
}

# Every other tool an encrypting proxy will send, with the only arguments each may
# carry, all sent as they are: ids, filters, and tag, team and member settings the
# server has to read. A tool in no table is refused, so a tool the server adds stays
# unusable for encrypted orgs until a release says how to send it. That is the
# point: before 0.1.6 such a tool's arguments went out in plain text.
PLAIN_TOOLS = {
    "get_tasks": ["task_ids"],
    "list_tasks": [
        "assignee",
        "cursor",
        "full",
        "limit",
        "parent_task_id",
        "priority_max",
        "project",
        "status",
        "tags",
    ],
    "claim_next_task": ["include_context", "lease_seconds", "project", "tags"],
    "get_quota": [],
    "get_insights": [],
    "list_runbooks": ["tags"],
    "get_runbook": ["name", "suggestion_id", "version"],
    "delete_runbook": ["base_version", "name"],
    "get_standup": ["cadence", "period", "scope"],
    "list_projects": ["include_archived"],
    "list_tags": [],
    "create_tags": ["tags"],
    "update_tags": ["tags"],
    "delete_tags": ["names"],
    "list_teams": [],
    "get_team": ["name"],
    "create_team": ["description", "idp_only", "name", "tags"],
    "update_team": ["description", "idp_only", "name", "tags"],
    "delete_team": ["name"],
    "add_team_member": ["email", "team"],
    "remove_team_member": ["email", "team"],
    "list_members": [],
    "update_member": ["email", "profile_tags", "role", "seated"],
    "get_profile": [],
    "get_org_dek": [],
    "put_org_dek": ["kms_key_id", "wrapped_dek"],
    "update_profile": ["profile_tags"],
    "submit_feedback": ["message", "type"],
}

# Tools refused outright for an encrypted org: each sends text that would leave
# unencrypted. search_tasks and plan_tasks carry task text (a query, a goal) the
# server can't use for such an org. create_runbook, update_runbook and
# suggest_runbook_change carry a runbook's topic and body: read-only runbooks for
# now, until bodies are encrypted.
REFUSED_TOOLS = [
    "create_runbook",
    "plan_tasks",
    "search_tasks",
    "suggest_runbook_change",
    "update_runbook",
]

_UPDATE_HINT = (
    "Your organization encrypts task text on this machine, so tasqr-mcp sends only "
    "what it knows how to protect. If Tasqr has added it, update tasqr-mcp."
)


def _names(keys: list) -> str:
    """Names from the caller, bounded and escaped before they go into an error: an
    agent reads it. Never a value. Byte-identical to the Node port: 64 code points,
    then everything outside ASCII as \\uXXXX (json.dumps's ensure_ascii)."""
    shown = ", ".join(json.dumps(str(k)[:64]) for k in keys[:5])
    more = f" and {len(keys) - 5} more" if len(keys) > 5 else ""
    return shown + more


def _unknown_keys(obj: dict, allowed: list) -> list:
    return sorted((k for k in obj if k not in allowed), key=str)


def _plural(keys: list) -> str:
    return "s" if len(keys) > 1 else ""


# The readable item fields carry ids, enums, numbers and short names, never text, so a
# value of the wrong shape is refused here, before the server would refuse it having
# already received it: an agent that puts text in the wrong field must not have it
# sent readable. These mirror the server's own checks (task_write_field_error,
# plan_task_batch, task_cost.normalize_cost), only the shapes. Same as the Node port.
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_STATUSES = [
    "pending",
    "in_progress",
    "blocked",
    "paused",
    "completed",
    "failed",
    "canceled",
    "feedback",
]
_COST_KEYS = ["amount", "currency", "estimated", "tokens", "session_ids"]
_TOKEN_KEYS = ["input", "output", "cache_write", "cache_read"]
_MODEL_RE = re.compile(r"[A-Za-z0-9._:/@\[\]-]{1,128}")
_SESSION_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_CURRENCY_RE = re.compile(r"[A-Za-z]{3}")


def _is_strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _cost_shape_error(cost) -> str | None:
    if not isinstance(cost, dict):
        return "'cost' must be an object"
    if _unknown_keys(cost, _COST_KEYS):
        return f"'cost' takes only {', '.join(_COST_KEYS)}"
    if "amount" in cost and not _is_number(cost["amount"]):
        return "'cost.amount' must be a number"
    currency = cost.get("currency")
    if "currency" in cost and not (isinstance(currency, str) and _CURRENCY_RE.fullmatch(currency)):
        return "'cost.currency' must be a three-letter code"
    if "estimated" in cost and not isinstance(cost["estimated"], bool):
        return "'cost.estimated' must be true or false"
    if "tokens" in cost:
        tokens = cost["tokens"]
        ok = isinstance(tokens, dict) and all(
            isinstance(model, str)
            and _MODEL_RE.fullmatch(model)
            and isinstance(counts, dict)
            and not _unknown_keys(counts, _TOKEN_KEYS)
            and all(_is_int(n) for n in counts.values())
            for model, counts in tokens.items()
        )
        if not ok:
            return "'cost.tokens' must map model names to whole-number token counts"
    if "session_ids" in cost:
        ids = cost["session_ids"]
        if not (_is_strings(ids) and all(_SESSION_RE.fullmatch(x) for x in ids)):
            return "'cost.session_ids' must be a list of session ids"
    return None


def _readable_shape_error(field: str, value) -> str | None:
    if value is None:
        return None
    if field in ("task_id", "parent_task_id"):
        if isinstance(value, str) and _UUID_RE.fullmatch(value):
            return None
        return f"'{field}' must be a canonical lowercase UUID"
    if field in ("tags", "blocked_by"):
        return None if _is_strings(value) else f"'{field}' must be a list of strings"
    if field == "priority":
        return None if _is_int(value) else "'priority' must be a whole number"
    if field == "status":
        if isinstance(value, str) and value in _STATUSES:
            return None
        return f"'status' must be one of {', '.join(_STATUSES)}"
    if field in ("ref", "project", "assignee", "agent_id"):
        return None if isinstance(value, str) else f"'{field}' must be a string"
    if field == "cost":
        return _cost_shape_error(value)
    return None


# Tools whose responses need decryption. get_tasks and list_tasks both return a
# {tasks:[...]} envelope, handled by the tasks-list branch in decrypt_result (which
# also covers history notes and dependency titles).
DECRYPT_TOOLS = {"get_tasks", "list_tasks", "claim_next_task"}

# Task fields to decrypt in responses (history notes and dependency titles are
# handled structurally in _decrypt_task, not via this list)
TASK_DEC_FIELDS = ["title", "description", "metadata", "output"]


class ClientCryptoError(Exception):
    """A client-side crypto invariant was violated (not a GCM tag failure)."""


class UnsupportedCiphertextError(ClientCryptoError):
    """The marker's version is not the one this client speaks.

    v2 is the only format ever published. v1 was a dead pre-release format;
    nothing reads or writes it.
    """


def _is_enc_marker(value) -> bool:
    """Check if a value is an encrypted marker (string or dict form)."""
    if isinstance(value, dict):
        return ENC_MARKER in value and "n" in value and "ct" in value
    if not isinstance(value, str):
        return False
    try:
        obj = json.loads(value)
        return isinstance(obj, dict) and ENC_MARKER in obj and "n" in obj and "ct" in obj
    except (json.JSONDecodeError, TypeError):
        return False


class ClientCrypto:
    def __init__(self, dek: bytes, org_id: str):
        if not org_id:
            raise ClientCryptoError("org_id is required — the AAD binds every ciphertext to it")
        if len(dek) != 32:
            # AESGCM would silently run AES-128 with a 16-byte key, producing
            # ciphertext no other client can read. AES-256 is the wire contract.
            raise ClientCryptoError(f"DEK must be 32 bytes (AES-256), got {len(dek)}")
        self._dek = dek
        self._org_id = org_id

    @classmethod
    async def init(cls, cfg: dict) -> "ClientCrypto":
        """Fetch or generate the DEK and learn the org_id.

        Called once at proxy startup, and makes exactly one KMS Decrypt call.
        """
        from .credentials import fetch_or_generate_dek

        dek, source, org_id = await fetch_or_generate_dek(cfg)
        log_event("dek_loaded", source=source)
        return cls(dek, org_id)

    def _aad(self, task_id: str, field: str) -> bytes:
        """The associated data that binds a ciphertext to its slot.

        Must be reconstructible byte-for-byte at decrypt time: org_id comes from
        /org/dek verbatim, task_id from the record the blob arrived in (for
        dependency titles, the *blocker's* id), field is the fixed field name.
        """
        return f"v{ENC_VERSION}|{self._org_id}|{task_id}|{field}".encode()

    def _encrypt_str(self, plaintext: str, task_id: str, field: str) -> str:
        """Encrypt a string bound to (org, task, field); returns a marker string."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        aes = AESGCM(self._dek)
        nonce = os.urandom(12)
        ct = aes.encrypt(nonce, plaintext.encode(), self._aad(task_id, field))
        marker = {
            ENC_MARKER: ENC_VERSION,
            "n": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(ct).decode(),
        }
        return json.dumps(marker)

    def _decrypt_str(self, marker, task_id: str, field: str) -> str:
        """Decrypt a marker (JSON string or dict) bound to (org, task, field)."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        if isinstance(marker, dict):
            marker = json.dumps(marker)
        obj = json.loads(marker)
        version = obj.get(ENC_MARKER)
        if version != ENC_VERSION:
            raise UnsupportedCiphertextError(
                f"This value was encrypted with tasqr-mcp ciphertext format v{version}; "
                f"this client only reads v{ENC_VERSION}. Upgrade tasqr-mcp on every "
                "machine in your org (v1 was a pre-release format that no released "
                "client reads or writes)."
            )
        from cryptography.exceptions import InvalidTag

        aes = AESGCM(self._dek)
        nonce = base64.b64decode(obj["n"])
        ct = base64.b64decode(obj["ct"])
        try:
            return aes.decrypt(nonce, ct, self._aad(task_id, field)).decode()
        except InvalidTag:
            # InvalidTag has an empty str() — surfaced raw it becomes a blank MCP
            # error, and the rejection is meant to be a *signal*.
            raise ClientCryptoError(
                f"Failed to authenticate the encrypted '{field}' of task {task_id} — "
                "the ciphertext was moved, tampered with, or sealed for a different "
                "slot. Refusing to decrypt."
            ) from None

    def _encrypt_fields(self, d: dict, fields: list[str], task_id: str) -> tuple[dict, list[str]]:
        """Return a copy of d with the given fields encrypted, plus the fields touched."""
        d = dict(d)
        encrypted_fields = []
        for field in fields:
            if field not in d or d[field] is None:
                continue
            if field in ("metadata", "output"):
                # dict fields — serialise first, then store marker as dict (not string)
                # so the server's dict | None type annotation passes pydantic validation
                d[field] = json.loads(self._encrypt_str(json.dumps(d[field]), task_id, field))
            else:
                d[field] = self._encrypt_str(str(d[field]), task_id, field)
            encrypted_fields.append(field)
        return d, encrypted_fields

    def encrypt_args(self, tool_name: str, args: dict) -> dict:
        """Return a copy of args with sensitive fields encrypted, or refuse the call.

        Fails closed: only the tools, arguments and item fields in the tables above
        are sent. Anything else raises ClientCryptoError naming it (never its value),
        and the proxy sends nothing.

        create_tasks items get a client-minted task_id (canonical UUID) if they
        don't already carry one — the id must exist at encrypt time for the AAD
        to bind it, so the proxy mints it and the server stores it as the task's
        primary key. update_tasks items bind to the task_id they already carry.
        """
        if not isinstance(args, dict):
            raise ClientCryptoError("Tool arguments must be an object.")
        if tool_name in REFUSED_TOOLS:
            raise ClientCryptoError(
                f"{tool_name} isn't available with client-side encryption: it would send "
                "text to Tasqr unencrypted."
            )
        if tool_name in PLAIN_TOOLS:
            extra = _unknown_keys(args, PLAIN_TOOLS[tool_name])
            if extra:
                raise ClientCryptoError(
                    f"{tool_name}: refused unknown argument{_plural(extra)} "
                    f"{_names(extra)}. Nothing was sent. {_UPDATE_HINT}"
                )
            if (
                tool_name == "get_tasks"
                and args.get("task_ids") is not None
                and not _is_strings(args["task_ids"])
            ):
                raise ClientCryptoError(
                    "get_tasks: 'task_ids' must be a list of strings. It would be sent "
                    "unencrypted, so nothing was sent."
                )
            return args
        if tool_name not in ENCRYPT_LIST_TOOLS:
            raise ClientCryptoError(
                f"Refused the tool {_names([tool_name])}: tasqr-mcp doesn't know it. "
                f"Nothing was sent. {_UPDATE_HINT}"
            )
        list_key, fields = ENCRYPT_LIST_TOOLS[tool_name]
        extra_args = _unknown_keys(args, [list_key])
        if extra_args:
            raise ClientCryptoError(
                f"{tool_name}: refused unknown argument{_plural(extra_args)} "
                f"{_names(extra_args)} beside '{list_key}'. Nothing was sent. {_UPDATE_HINT}"
            )
        allowed_item_keys = [*fields, *PLAIN_ITEM_FIELDS[tool_name]]
        items = args.get(list_key)
        # Refused, never passed through: anything this loop cannot read would leave
        # the machine unencrypted.
        if not isinstance(items, list):
            raise ClientCryptoError(f"'{list_key}' must be a list of objects.")
        args = dict(args)
        touched = set()
        new_items = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                raise ClientCryptoError(f"{list_key}[{i}] must be an object.")
            item = dict(item)
            # Not in the encrypt list for a create, and the server ignores them. Checked
            # before the allow list below for the clearer message.
            if tool_name == "create_tasks":
                for field in ("output", "note"):
                    if item.get(field) is not None:
                        raise ClientCryptoError(
                            f"{list_key}[{i}]: '{field}' cannot be set on a new task."
                        )
            # A create the server ignores unknown keys on, so one set to None carries
            # nothing and is dropped rather than refused (an update refuses it either
            # way).
            if tool_name == "create_tasks":
                for k in _unknown_keys(item, allowed_item_keys):
                    if item[k] is None:
                        del item[k]
            unknown = _unknown_keys(item, allowed_item_keys)
            if unknown:
                raise ClientCryptoError(
                    f"{list_key}[{i}]: refused unknown field{_plural(unknown)} "
                    f"{_names(unknown)}. Nothing was sent. Fields: "
                    f"{', '.join(sorted(allowed_item_keys))}. {_UPDATE_HINT}"
                )
            for field in PLAIN_ITEM_FIELDS[tool_name]:
                if err := _readable_shape_error(field, item.get(field)):
                    raise ClientCryptoError(
                        f"{list_key}[{i}]: {err}. It would be sent unencrypted, so "
                        "nothing was sent."
                    )
            # The server rejects a non-object metadata/output, but it only ever
            # sees our ciphertext marker (always an object), so for a BYOK org
            # the check has to happen here or a string is silently accepted.
            for field in ("metadata", "output"):
                value = item.get(field) if field in fields else None
                if value is not None and not isinstance(value, dict):
                    raise ClientCryptoError(f"{list_key}[{i}]: '{field}' must be an object")
            if tool_name == "create_tasks" and not item.get("task_id"):
                item["task_id"] = str(uuid.uuid4())
            task_id = item.get("task_id")
            if not task_id or not isinstance(task_id, str):
                raise ClientCryptoError(
                    f"{list_key}[{i}] has no task_id — cannot bind its "
                    "ciphertext. Include the task_id in every update item."
                )
            item, enc = self._encrypt_fields(item, fields, task_id)
            touched.update(enc)
            new_items.append(item)
        args[list_key] = new_items
        if touched:
            log_event("encrypt", tool=tool_name, fields=sorted(touched))
        return args

    def _decrypt_task(self, task: dict) -> dict:
        """Decrypt encrypted fields in a task dict. Safe to run on any dict.

        AAD reconstruction: the task's own fields and its history notes were
        sealed under the task's id; a dependency summary's title is the
        *blocker's* ciphertext, sealed under the blocker's id (dep["task_id"]).
        """
        task = dict(task)
        task_id = task.get("task_id")
        for field in TASK_DEC_FIELDS:
            val = task.get(field)
            if _is_enc_marker(val):
                plaintext = self._decrypt_str(val, self._require_id(task_id, field), field)
                if field in ("metadata", "output"):
                    task[field] = json.loads(plaintext)
                else:
                    task[field] = plaintext
        # Decrypt history notes (sealed under the enclosing task's id)
        for event in task.get("history", []):
            note = event.get("note")
            if _is_enc_marker(note):
                event["note"] = self._decrypt_str(note, self._require_id(task_id, "note"), "note")
        # Decrypt dependency (blocker) title summaries under the blocker's own id
        for dep in task.get("dependencies", []):
            title = dep.get("title")
            if _is_enc_marker(title):
                dep["title"] = self._decrypt_str(
                    title, self._require_id(dep.get("task_id"), "dependency title"), "title"
                )
        return task

    @staticmethod
    def _require_id(task_id, what: str):
        if not task_id or not isinstance(task_id, str):
            raise ClientCryptoError(
                f"Response carries an encrypted {what} but no task_id to rebuild "
                "its AAD from — refusing to guess."
            )
        return task_id

    def _decrypt_payload(self, data):
        """Decrypt a decoded tool payload, whatever shape it arrives in."""
        if isinstance(data, list):
            return [self._decrypt_task(t) for t in data]
        if isinstance(data, dict):
            if "task" in data and isinstance(data.get("task"), dict):
                # claim_next_task: {"claimed": true, "task": {...}}
                return {**data, "task": self._decrypt_task(data["task"])}
            if "tasks" in data and isinstance(data.get("tasks"), list):
                # list_tasks: {"tasks": [...], "count": N, "cursor": ...} and
                # get_tasks: {"tasks": [...], "count": N, "not_found": [...]}
                # (a single-id get_tasks task carries its history in that dict).
                return {**data, "tasks": [self._decrypt_task(t) for t in data["tasks"]]}
            # Defensive fallback for a bare task dict (no current tool returns one).
            return self._decrypt_task(data)
        return data

    def decrypt_result(self, tool_name: str, result) -> object:
        """Decrypt a CallToolResult.

        Tools that declare an outputSchema return the payload TWICE — serialized JSON in
        `content` and the same object in `structured_content` (MCP spec: a tool returning
        structured content SHOULD also return the serialized JSON in a TextContent block).
        Both carry ciphertext, so both must be decrypted and left in agreement. Dropping
        structured_content violates the tool's own outputSchema and clients reject the
        result with -32600; passing it through untouched leaks ciphertext to any client
        that prefers the structured channel.

        Field names are the SDK's snake_case ones (`structured_content`, `is_error`);
        they serialize to the camelCase wire spelling via their aliases.
        """
        from mcp.types import CallToolResult, TextContent

        if tool_name not in DECRYPT_TOOLS:
            return result

        # Structured channel (an already-decoded object — no JSON parsing needed).
        structured = result.structured_content
        if isinstance(structured, (dict, list)):
            structured = self._decrypt_payload(structured)

        # Text channel (serialized JSON). Leave non-text/unparseable content untouched.
        content = result.content
        if content and isinstance(content[0], TextContent):
            try:
                data = json.loads(content[0].text)
            except (json.JSONDecodeError, TypeError):
                pass
            else:
                decrypted = self._decrypt_payload(data)
                content = [TextContent(type="text", text=json.dumps(decrypted))]

        log_event("decrypt", tool=tool_name, fields=TASK_DEC_FIELDS)
        return CallToolResult(
            content=content,
            structured_content=structured,
            is_error=result.is_error,
            meta=result.meta,
        )
