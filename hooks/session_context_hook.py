#!/usr/bin/env python3
"""claude-memory session-start hook for Claude Code.

At session start, asks the claude-memory server for a short block of project
state for the working folder and prints it as additional context.

It reads the server's URL and Authorization header from the user-scope
registration in ~/.claude.json, sends one session_context tool call, and prints
the block in the SessionStart form that adds context. On any failure it prints
nothing and exits 0. A watchdog ends the whole run after 2 seconds.

Runs on stock python3 3.9 or later with only the standard library.

  python3 session_context_hook.py            hook mode: reads the hook JSON on stdin
  python3 session_context_hook.py --check    diagnose an install; never prints the bearer

Environment:
  CLAUDE_MEMORY_HOOK=off       do nothing (for unattended, scheduled runs)
  CLAUDE_MEMORY_SERVER_NAME    registration name to use (default: claude-memory)
  CLAUDE_MEMORY_CONFIG         config file to read (default: ~/.claude.json)
"""

import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException
from typing import List, Optional, Tuple

DEFAULT_CONFIG_PATH = "~/.claude.json"
DEFAULT_SERVER_NAME = "claude-memory"
TOOL_NAME = "session_context"
BLOCK_PREFIX = "[claude-memory]"   # every session block starts with this
WATCHDOG_SECONDS = 1.8      # starts after start-up and imports, so the process stays under 2 s
SOCKET_TIMEOUT = 1.5        # bounds each connect and read
GIT_TIMEOUT = 1.0
MAX_RESPONSE_BYTES = 1024 * 1024


# ---- folder -------------------------------------------------------------------

def derive_folder(cwd: str) -> Optional[str]:
    """The name of the repository that holds cwd, else the name of cwd; None if cwd is gone.

    A worktree or a subdirectory resolves to the directory holding the shared .git.
    """
    if not isinstance(cwd, str) or not cwd or not os.path.isdir(cwd):
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is not None and proc.returncode == 0:
        lines = os.fsdecode(proc.stdout).splitlines()
        # Git before 2.31 echoes --path-format back as an extra line, so only a
        # single absolute path ending in /.git is trusted.
        if len(lines) == 1 and os.path.isabs(lines[0]) and lines[0].endswith("/.git"):
            name = os.path.basename(os.path.dirname(lines[0]))
            if name:
                return name
    name = os.path.basename(os.path.normpath(os.path.abspath(cwd)))
    return name or None


# ---- registration -------------------------------------------------------------

def _authorization_header(headers: object) -> object:
    """The Authorization value from a headers object, matching the name in any case.

    An exact-case "Authorization" key wins when several spellings are present.
    """
    if not isinstance(headers, dict):
        return None
    if "Authorization" in headers:
        return headers["Authorization"]
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == "authorization":
            return value
    return None


def load_registration(config_path: str, server_name: str) -> Tuple[Optional[Tuple[str, str]], str]:
    """((url, authorization), "ok") from top-level mcpServers[server_name], or (None, reason)."""
    try:
        handle = open(config_path, "r", encoding="utf-8")
    except FileNotFoundError:
        return None, "no config file"
    except OSError:
        return None, "config unreadable"
    try:
        with handle:
            data = json.load(handle)
    except Exception:
        return None, "config unreadable"

    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get(server_name) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return None, "server not registered"
    url = entry.get("url")
    if not isinstance(url, str) or not url:
        return None, "no url"
    authorization = _authorization_header(entry.get("headers"))
    if not isinstance(authorization, str) or not authorization:
        return None, "no authorization header"
    if "${" in authorization:
        # Claude Code expands ${VAR} itself; this hook cannot, and must not guess.
        return None, "authorization uses a variable"
    return (url, authorization), "ok"


# ---- request ------------------------------------------------------------------

class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect.

    Stock urllib follows a 301, 302 or 303 on a POST and keeps the Authorization
    header, which would carry the bearer to wherever the Location points.
    Returning None here turns every redirect into an HTTPError with its status.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _network_reason(error: object) -> str:
    if isinstance(error, socket.timeout):    # an alias of TimeoutError from 3.10
        return "timeout"
    if isinstance(error, ssl.SSLError):      # includes certificate verification failures
        return "tls"
    if isinstance(error, HTTPException):
        return "bad response"
    if isinstance(error, ValueError):
        return "bad request"
    return "connection failed"


def _parse_result(raw: bytes) -> Tuple[Optional[str], str]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, "bad response"
    if not isinstance(payload, dict):
        return None, "bad response"
    result = payload.get("result")
    if not isinstance(result, dict):
        return None, "rpc error" if "error" in payload else "bad response"
    if result.get("isError", False) is not False:
        return None, "error result"
    content = result.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        return None, "bad response"
    text = content[0].get("text")
    if not isinstance(text, str):
        return None, "bad response"
    if text.strip() and not text.startswith(BLOCK_PREFIX):
        # Tools in this codebase return errors as success text such as
        # {"error": ...}; only a real session block is ever printed.
        return None, "not a session block"
    return text, "200"


def fetch_block(url: str, authorization: str, folder: str, timeout: float) -> Tuple[Optional[str], str]:
    """(text, "200") on a session block or an empty match (text ""), else (None, reason)."""
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        return None, "bad url"
    if scheme not in ("http", "https"):
        return None, "bad url"

    body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": TOOL_NAME, "arguments": {"folder": folder}},
    }).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": authorization,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    })
    # No context argument: https uses the default context, which verifies
    # certificates and host names.
    opener = urllib.request.build_opener(_RefuseRedirects())
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.getcode()
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        error.close()
        return None, str(error.code)
    except urllib.error.URLError as error:
        return None, _network_reason(error.reason)
    except Exception as error:
        return None, _network_reason(error)
    if status != 200:
        return None, str(status)
    if len(raw) > MAX_RESPONSE_BYTES:
        return None, "bad response"
    return _parse_result(raw)


# ---- modes --------------------------------------------------------------------

def _config_path() -> str:
    return os.path.expanduser(os.environ.get("CLAUDE_MEMORY_CONFIG") or DEFAULT_CONFIG_PATH)


def _server_name() -> str:
    return os.environ.get("CLAUDE_MEMORY_SERVER_NAME") or DEFAULT_SERVER_NAME


def _block_for_hook_input() -> Optional[str]:
    try:
        hook_input = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:
        return None
    cwd = hook_input.get("cwd") if isinstance(hook_input, dict) else None
    if not isinstance(cwd, str) or not cwd:
        return None
    folder = derive_folder(cwd)
    if folder is None:
        return None
    registration, _ = load_registration(_config_path(), _server_name())
    if registration is None:
        return None
    url, authorization = registration
    text, _ = fetch_block(url, authorization, folder, SOCKET_TIMEOUT)
    if text is None or not text.strip():
        return None
    return text


def _check(directory: Optional[str]) -> int:
    """Print one line each for registration, folder, fetch and block; 0 on a block or an empty match."""
    config_path, server_name = _config_path(), _server_name()
    registration, reason = load_registration(config_path, server_name)
    if registration is None:
        print("registration: {} (server '{}' in {})".format(reason, server_name, config_path))
    else:
        try:
            host = urllib.parse.urlsplit(registration[0]).hostname or "no host"
        except ValueError:
            host = "unparseable url"
        print("registration: ok (server '{}' in {}, host {})".format(server_name, config_path, host))

    try:
        target = os.path.abspath(directory) if directory else os.getcwd()
    except OSError:
        target = None
    folder = derive_folder(target) if target else None
    if folder is None:
        print("folder: none ({} is not an existing directory)".format(
            target or "the current directory"))
    else:
        print("folder: {}".format(folder))

    if registration is None or folder is None:
        print("fetch: skipped")
        print("block: none")
        return 1
    text, fetch_reason = fetch_block(registration[0], registration[1], folder, SOCKET_TIMEOUT)
    print("fetch: {}".format(fetch_reason))
    if text is None:
        print("block: none")
        return 1
    if not text.strip():
        print("block: empty (no project matches folder '{}')".format(folder))
        return 0
    print("block: {} characters".format(len(text)))
    return 0


# The watchdog and the stdout write share this lock. Whichever takes it first
# decides how the run ends, so the watchdog can never cut the JSON short.
_OUTPUT_LOCK = threading.Lock()


def _watchdog_expired() -> None:
    _OUTPUT_LOCK.acquire()
    os._exit(0)


def _write_stdout(data: bytes) -> None:
    """Write straight to file descriptor 1, bypassing sys.stdout's buffer.

    Nothing is left buffered, so a closed pipe cannot make the interpreter's
    exit-time flush print an error to stderr or change the exit status.
    """
    view = memoryview(data)
    while view:
        written = os.write(1, view)
        if written <= 0:
            return
        view = view[written:]


def main(argv: List[str]) -> int:
    if os.environ.get("CLAUDE_MEMORY_HOOK", "").strip().lower() == "off":
        if argv[:1] == ["--check"]:
            print("hook: off (CLAUDE_MEMORY_HOOK=off), nothing is sent")
        return 0
    if argv[:1] == ["--check"]:
        return _check(argv[1] if len(argv) > 1 else None)

    # Normal mode. The watchdog bounds the whole run, including a name lookup or
    # a server that never finishes answering; a signal alarm could not interrupt
    # a blocked lookup.
    watchdog = threading.Timer(WATCHDOG_SECONDS, _watchdog_expired)
    watchdog.daemon = True
    watchdog.start()
    try:
        text = _block_for_hook_input()
    except Exception:
        text = None
    watchdog.cancel()
    if text:
        # cancel() cannot stop a timer that has already fired, so the lock
        # decides: if the watchdog holds it, it owns the exit and nothing is written.
        if not _OUTPUT_LOCK.acquire(blocking=False):
            return 0
        output = json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": text}})
        try:
            _write_stdout((output + "\n").encode("ascii"))
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
