"""Local HTTP stub and clean child environment for tests that run scripts as subprocesses.

Tests that run the session-start hook (and later the admin script) never let the
child see the real environment or reach a real server. Each child gets its
environment from ``clean_env()``, and every URL it is given points at a
``StubServer`` bound to 127.0.0.1.
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def _hook_python() -> str:
    override = os.environ.get("HOOK_TEST_PYTHON")
    if override:
        return override
    if os.path.exists("/usr/bin/python3"):
        return "/usr/bin/python3"
    return sys.executable


# The interpreter the stock-python scripts are run under: $HOOK_TEST_PYTHON if
# set, else /usr/bin/python3 if it exists, else the interpreter running pytest.
HOOK_PYTHON = _hook_python()


_PROXY_VARIABLES = {name for base in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
                    for name in (base, base.upper())}


def clean_env(home, **extra) -> dict:
    """A child environment with HOME set to ``home``, no CLAUDE_MEMORY_* variables, and no proxy.

    Every proxy variable is dropped and then ``no_proxy`` and ``NO_PROXY`` are set
    to ``*``. Dropping alone is not enough: on macOS, urllib falls back to the
    System Settings proxy when the environment names none, and a no_proxy entry
    stops that lookup and bypasses every proxy, so test requests stay on the
    local stub. PATH and everything else are kept, so git is still found.
    ``extra`` is applied last, so a test can set any of these deliberately.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("CLAUDE_MEMORY_") and k not in _PROXY_VARIABLES}
    env["no_proxy"] = env["NO_PROXY"] = "*"
    env["HOME"] = str(home)
    env.update({k: str(v) for k, v in extra.items()})
    return env


REDIRECT_TARGET_PATH = "/redirected"
REDIRECT_TARGET_BLOCK = "[claude-memory] reached through a redirect"
TRICKLE_INTERVAL = 0.5
TRICKLE_DECLARED_LENGTH = 100_000


class RecordedRequest:
    """One request the stub received, whatever its method."""

    def __init__(self, method: str, path: str, headers, body: Any):
        self.method = method
        self.path = path
        self.headers = headers   # http.client.HTTPMessage: case-insensitive lookup
        self.json = body         # parsed body, or None when absent or not JSON

    def __repr__(self) -> str:
        return f"RecordedRequest({self.method} {self.path})"


def _result(text: str, is_error: bool, request_id: Any) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
    }


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 5            # bounds reads from a client that goes quiet
    stub: "StubServer"     # set on the per-server subclass

    def log_message(self, format, *args):  # noqa: A002 - signature fixed by the base class
        pass

    def _handle(self):
        self.close_connection = True
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        self.stub._record(RecordedRequest(self.command, self.path, self.headers, body))
        request_id = body.get("id", 1) if isinstance(body, dict) else 1

        try:
            if self.path == REDIRECT_TARGET_PATH:
                self._send_json(200, _result(REDIRECT_TARGET_BLOCK, False, request_id))
                return
            mode, arg = self.stub._mode
            if mode == "block":
                self._send_json(200, _result(arg, False, request_id))
            elif mode == "status":
                self._send_bytes(arg, b'{"error": "stub status"}', "application/json")
            elif mode == "error_result":
                self._send_json(200, _result("Error executing tool session_context: stub failure",
                                             True, request_id))
            elif mode == "not_json":
                self._send_bytes(200, b"this is not json", "application/json")
            elif mode == "redirect":
                self.send_response(302)
                self.send_header("Location", arg)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
            elif mode == "stall":
                self.stub._closing.wait(arg)
            elif mode == "trickle":
                self._trickle(arg)
        except OSError:
            # The client went away mid-response, for example a hook ended by its watchdog.
            pass

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

    def _send_bytes(self, status: int, payload: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, status: int, obj: dict):
        self._send_bytes(status, json.dumps(obj).encode("utf-8"), "application/json")

    def _trickle(self, seconds: float):
        # Headers go out at once with a large declared length; then one body byte
        # every half second. Every read the client makes succeeds well inside a
        # 1.5 second socket timeout, so only a whole-run bound can end it.
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(TRICKLE_DECLARED_LENGTH))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        waited = 0.0
        while waited < seconds:
            if self.stub._closing.wait(TRICKLE_INTERVAL):
                return
            waited += TRICKLE_INTERVAL
            self.wfile.write(b" ")
            self.wfile.flush()


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):
        pass


class StubServer:
    """A threaded HTTP server on 127.0.0.1 with a settable reply.

    ``url`` is the endpoint to register. ``requests`` lists every request
    received, of any method. The default reply is a small block. Close it with
    ``close()`` (the fixtures do); a stalled or trickling handler ends at once.

    With ``ssl_context`` (a server-side context) it serves HTTPS; a client that
    rejects the certificate never gets as far as sending a request.
    """

    def __init__(self, ssl_context=None):
        self.requests = []
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._mode = ("block", "[claude-memory] stub block")
        handler = type("BoundStubHandler", (_StubHandler,), {"stub": self})
        self._httpd = _QuietThreadingHTTPServer(("127.0.0.1", 0), handler)
        scheme = "http"
        if ssl_context is not None:
            # The handshake runs on the handler thread's first read, which the
            # handler's timeout bounds, so a silent client cannot block shutdown.
            self._httpd.socket = ssl_context.wrap_socket(
                self._httpd.socket, server_side=True, do_handshake_on_connect=False)
            scheme = "https"
        port = self._httpd.server_address[1]
        self.base_url = f"{scheme}://127.0.0.1:{port}"
        self.url = f"{self.base_url}/mcp"
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def _record(self, request: RecordedRequest) -> None:
        with self._lock:
            self.requests.append(request)

    # ---- reply setters -------------------------------------------------

    def reply_block(self, text: str) -> None:
        """200 with a successful tool result whose text is ``text``."""
        self._mode = ("block", text)

    def empty_block(self) -> None:
        """200 with a successful tool result whose text is empty (no project matched)."""
        self._mode = ("block", "")

    def error_payload(self) -> None:
        """200 with a successful tool result whose text is {"error": "refused"}."""
        self._mode = ("block", json.dumps({"error": "refused"}))

    def error_result(self) -> None:
        """200 with a tool result marked isError."""
        self._mode = ("error_result", None)

    def status_401(self) -> None:
        self._mode = ("status", 401)

    def status_500(self) -> None:
        self._mode = ("status", 500)

    def not_json(self) -> None:
        """200 whose body is not JSON."""
        self._mode = ("not_json", None)

    def redirect(self, to: str = None) -> None:
        """302 to ``to``, or to a second path on this stub that answers any method with a block."""
        self._mode = ("redirect", to or f"{self.base_url}{REDIRECT_TARGET_PATH}")

    def stall(self, seconds: float) -> None:
        """Read the request, then send nothing for ``seconds`` (or until close)."""
        self._mode = ("stall", seconds)

    def trickle(self, seconds: float) -> None:
        """Send headers, then one body byte every half second for ``seconds`` (or until close)."""
        self._mode = ("trickle", seconds)

    # ---- lifecycle -----------------------------------------------------

    def close(self) -> None:
        self._closing.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
