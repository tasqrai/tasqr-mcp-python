"""A loopback MCP server that loses replies on purpose.

It speaks just enough of the handshake-era protocol for the real client to connect.
`modes` is consumed one entry per tools/call, then every call is `ok`; other methods
are lossy only through `method_modes`, or the startup calls would use the modes up.
A mode is a name, or a `raw(...)` reply sent as is without committing.

`created` holds what a real server would have stored: a lossy mode still commits first
unless `commit_first` is off, which is the case a retry has to survive.
"""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOSSY = [
    "reset",
    "truncated_json",
    "truncated_sse",
    "short_json",
    "short_sse",
    "bad_gzip",
    "status:500",
    "status:502",
    "status:503",
    "status:504",
]
SECRET_BODY = "SECRET-RESPONSE-BODY"
TOOLS = [{"name": n, "inputSchema": {"type": "object"}} for n in ("create_tasks", "update_tasks")]


def raw(status, body=b"", ctype="application/json", cut=False, **headers):
    """A literal reply. `ID` in the body becomes the request's id. `cut` drops the
    connection before the end of the body."""
    return {"status": status, "body": body, "ctype": ctype, "headers": headers, "cut": cut}


class FlakyServer:
    def __init__(self, modes=(), *, method_modes=None, commit_first=True, answer=None, tools=None):
        self.modes = list(modes)
        self.method_modes = method_modes or {}
        self.commit_first = commit_first
        self.answer = answer
        self.tools = tools or TOOLS
        self.calls = []  # the arguments of every tools/call received
        self.methods = []  # every JSON-RPC method received, in order
        self.created = {}
        self.released = threading.Event()  # lets hanging handlers go at shutdown
        self._lock = threading.Lock()

    def __enter__(self):
        flaky = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                self._send(405, b"")

            do_DELETE = do_GET

            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                flaky._serve(self, json.loads(body))

            def _send(self, status, body, ctype="application/json", length=None, extra=None):
                self.send_response(status)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(body) if length is None else length))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

            def _drop(self):
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self._httpd.handle_error = lambda *_: None
        self.url = f"http://127.0.0.1:{self._httpd.server_port}/mcp"
        threading.Thread(target=self._httpd.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *_):
        self.released.set()
        self._httpd.shutdown()
        self._httpd.server_close()

    def _result(self, msg):
        method = msg["method"]
        if method == "initialize":
            return {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "flaky", "version": "0"},
            }
        if method == "tools/list":
            return {"tools": self.tools}
        if self.answer:
            return self.answer(msg["params"], len(self.calls))
        return self._commit(msg["params"])

    def _commit(self, params):
        args = params.get("arguments") or {}
        results = []
        for item in args.get("tasks") or []:
            replayed = item.get("task_id") in self.created
            self.created.setdefault(item.get("task_id"), item)
            results.append({"task_id": item.get("task_id"), "replayed": replayed})
        payload = {"created": len(results), "results": results}
        return {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload,
        }

    def _serve(self, http, msg):
        method = msg.get("method")
        with self._lock:
            self.methods.append(method)
            mode = self.method_modes.get(method, "ok")
            if method == "tools/call":
                self.calls.append(msg["params"].get("arguments"))
                if self.modes:
                    mode = self.modes.pop(0)
        if isinstance(mode, dict):
            body = mode["body"].replace(b"ID", json.dumps(msg.get("id")).encode())
            length = len(body) + 10 if mode["cut"] else None
            http._send(mode["status"], body, mode["ctype"], length, mode["headers"])
            return http._drop() if mode["cut"] else None
        if mode == "hang":
            if method == "tools/call" and self.commit_first:
                self._commit(msg["params"])
            self.released.wait(30)
            return http._drop()
        if mode.startswith("slow:"):
            time.sleep(float(mode[5:]))
            mode = "ok"
        if "id" not in msg and mode == "ok":
            return http._send(202, b"")
        if method == "server/discover" and mode == "ok":
            error = {"code": -32601, "message": "Method not found"}
            return http._send(
                200, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": error}).encode()
            )
        if mode.startswith("status:"):
            status = int(mode[7:])
            if status >= 500 and method == "tools/call" and self.commit_first:
                self._commit(msg["params"])
            body = b"" if status == 204 else json.dumps({"message": SECRET_BODY}).encode()
            return http._send(status, body)
        if mode != "ok" and method == "tools/call" and not self.commit_first:
            result = {"content": []}
        else:
            result = self._result(msg) if "id" in msg else {}
        reply = json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": result}).encode()
        sse = b"event: message\r\ndata: " + reply + b"\r\n\r\n"
        if mode == "ok":
            http._send(200, reply)
        elif mode == "ok_sse":
            http._send(200, sse, "text/event-stream")
        elif mode == "reset":
            http._drop()
        elif mode == "truncated_json":
            http._send(200, reply[:-10], length=len(reply))
            http._drop()
        elif mode == "truncated_sse":
            http._send(200, sse[:-10], "text/event-stream", length=len(sse))
            http._drop()
        elif mode == "short_json":
            http._send(200, reply[:-10])
        elif mode == "short_sse":
            http._send(200, sse[:-12], "text/event-stream")
        elif mode == "bad_gzip":
            http._send(200, b"not gzip at all", extra={"content-encoding": "gzip"})
        else:
            raise AssertionError(f"unknown mode {mode}")
