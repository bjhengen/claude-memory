"""The session-start hook, run only as a subprocess against local stub servers.

Every run's environment comes from clean_env(): HOME is a temporary directory
and CLAUDE_MEMORY_CONFIG points at a temporary file that registers a stub's URL
with the bearer test-bearer-123. No test can read a real registration or reach
a real server.
"""

import itertools
import json
import os
import pathlib
import shlex
import shutil
import socket
import ssl
import subprocess
import time

import pytest

from tests.http_stub import HOOK_PYTHON, StubServer, clean_env

REPO = pathlib.Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "session_context_hook.py"
BEARER = "test-bearer-123"
RUN_TIMEOUT = 8


# ---- fixtures and helpers -------------------------------------------------

@pytest.fixture
def stub():
    with StubServer() as server:
        yield server


@pytest.fixture
def other_stub():
    with StubServer() as server:
        yield server


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def _git(args, cwd, home):
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com",
         "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, env=clean_env(home), check=True, capture_output=True, timeout=30,
    )


@pytest.fixture
def git_repo(tmp_path, home):
    repo = tmp_path / "example-api"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.txt").write_text("hello\n")
    _git(["init", "-q"], repo, home)
    _git(["add", "src/app.txt"], repo, home)
    _git(["commit", "-q", "-m", "initial"], repo, home)
    return repo


def _entry(url, authorization=f"Bearer {BEARER}"):
    entry = {"type": "http", "url": url}
    if authorization is not None:
        entry["headers"] = {"Authorization": authorization}
    return entry


def _config_document(variant, stub):
    """Every registration that names a URL names the stub, so a hook that wrongly sends shows up."""
    if isinstance(variant, dict):
        return variant
    ok = _entry(stub.url)
    return {
        "ok": {"mcpServers": {"claude-memory": ok}},
        "no_server": {"mcpServers": {"some-other-server": ok}},
        "no_url": {"mcpServers": {"claude-memory": {"type": "http",
                                                    "headers": ok["headers"]}}},
        "no_headers": {"mcpServers": {"claude-memory": _entry(stub.url, authorization=None)}},
        "variable_in_header": {"mcpServers": {"claude-memory": _entry(
            stub.url, "Bearer ${CLAUDE_MEMORY_TOKEN}")}},
        "project_scope_only": {"mcpServers": {},
                               "projects": {"/work/example-api": {"mcpServers": {
                                   "claude-memory": ok}}}},
    }[variant]


@pytest.fixture
def write_config(tmp_path, stub):
    counter = itertools.count()

    def write(variant="ok"):
        path = tmp_path / f"claude-config-{next(counter)}.json"
        if variant == "missing_file":
            return path
        if variant == "not_json":
            path.write_text("{ this is not json")
            return path
        path.write_text(json.dumps(_config_document(variant, stub)))
        return path

    return write


@pytest.fixture
def proc_cwd(tmp_path):
    # The hook process runs from a neutral directory, so normal mode cannot
    # quietly fall back to its own working directory.
    path = tmp_path / "proc-cwd"
    path.mkdir()
    return path


@pytest.fixture
def run_hook(home, write_config, proc_cwd):
    def run(cwd=None, config="ok", env=None, raw_stdin=None, stdout=subprocess.PIPE):
        if raw_stdin is None:
            raw_stdin = json.dumps({"session_id": "test-session", "hook_event_name": "SessionStart",
                                    "source": "startup", "cwd": str(cwd)})
        child_env = clean_env(home, CLAUDE_MEMORY_CONFIG=write_config(config), **(env or {}))
        return subprocess.run([HOOK_PYTHON, str(HOOK)], input=raw_stdin, stdout=stdout,
                              stderr=subprocess.PIPE, text=True, cwd=proc_cwd, env=child_env,
                              timeout=RUN_TIMEOUT)

    return run


@pytest.fixture
def run_check(home, write_config, proc_cwd):
    def run(directory=None, config="ok", env=None, cwd=None):
        args = [HOOK_PYTHON, str(HOOK), "--check"]
        if directory is not None:
            args.append(str(directory))
        child_env = clean_env(home, CLAUDE_MEMORY_CONFIG=write_config(config), **(env or {}))
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              cwd=cwd or proc_cwd, env=child_env, timeout=RUN_TIMEOUT)

    return run


class _FakeGit:
    def __init__(self, record):
        self._record = record

    @property
    def recorded(self):
        return self._record.read_text() if self._record.exists() else ""


@pytest.fixture
def fake_git_on_path(tmp_path, monkeypatch):
    """A git first on PATH that records its argv and environment, then runs the real git."""
    real_git = shutil.which("git")
    assert real_git, "git must be installed to run these tests"
    bin_dir = tmp_path / "fake-git-bin"
    bin_dir.mkdir()
    record = tmp_path / "fake-git-record.txt"
    script = bin_dir / "git"
    script.write_text(
        "#!/bin/sh\n"
        f"{{ echo argv:; for a in \"$@\"; do echo \"$a\"; done; echo env:; env; }}"
        f" >> {shlex.quote(str(record))}\n"
        f"exec {shlex.quote(real_git)} \"$@\"\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return _FakeGit(record)


def _folder_sent(stub):
    return stub.requests[0].json["params"]["arguments"]["folder"]


# ---- normal mode ----------------------------------------------------------

def test_prints_block_as_additional_context(stub, run_hook, git_repo):
    stub.reply_block("[claude-memory] hello")
    out = run_hook(cwd=git_repo / "src")
    assert out.returncode == 0
    assert json.loads(out.stdout) == {"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": "[claude-memory] hello"}}
    assert out.stderr == ""
    assert len(stub.requests) == 1
    req = stub.requests[0]
    assert req.headers["Authorization"] == "Bearer test-bearer-123"
    assert req.json["params"] == {"name": "session_context", "arguments": {"folder": "example-api"}}
    # The rest of the wire contract proven against the real server.
    assert (req.method, req.path) == ("POST", "/mcp")
    assert req.headers["Accept"] == "application/json, text/event-stream"
    assert req.headers["Content-Type"] == "application/json"
    assert req.json == {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "session_context",
                                   "arguments": {"folder": "example-api"}}}


def test_worktree_resolves_to_its_repository(stub, run_hook, git_repo, home):
    worktree = git_repo.parent / "wt-feature"
    _git(["worktree", "add", "-q", str(worktree)], git_repo, home)
    out = run_hook(cwd=worktree)
    assert out.returncode == 0
    assert _folder_sent(stub) == "example-api"


def test_non_git_folder_uses_directory_name(stub, run_hook, tmp_path):
    plain = tmp_path / "plain-dir"
    plain.mkdir()
    out = run_hook(cwd=plain)
    assert out.returncode == 0
    assert _folder_sent(stub) == "plain-dir"


def test_missing_git_falls_back_to_directory_name(stub, run_hook, git_repo, tmp_path):
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    out = run_hook(cwd=git_repo / "src", env={"PATH": str(empty_bin)})
    assert out.returncode == 0
    assert _folder_sent(stub) == "src"


def test_old_git_that_echoes_the_flag_is_not_trusted(stub, run_hook, git_repo, tmp_path):
    # Git before 2.31 echoes an unknown --path-format back. Its last line here is
    # a valid-looking path, so only the single-line rule rejects it.
    bin_dir = tmp_path / "old-git-bin"
    bin_dir.mkdir()
    script = bin_dir / "git"
    script.write_text("#!/bin/sh\n"
                      f"printf '%s\\n' --path-format=absolute {shlex.quote(str(git_repo / '.git'))}\n")
    script.chmod(0o755)
    out = run_hook(cwd=git_repo / "src", env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
    assert out.returncode == 0
    assert _folder_sent(stub) == "src"


@pytest.mark.parametrize("reply", ["status_401", "status_500", "error_result", "empty_block",
                                   "not_json", "redirect", "error_payload"])
def test_server_side_failures_are_silent(stub, run_hook, git_repo, reply):
    getattr(stub, reply)()
    out = run_hook(cwd=git_repo)
    assert (out.returncode, out.stdout) == (0, "")
    assert out.stderr == ""
    # Exactly one request: silence came from the reply, and no redirect was followed.
    assert len(stub.requests) == 1


def test_text_that_is_not_a_session_block_is_silent(stub, run_hook, git_repo):
    stub.reply_block("hello from some other tool")
    out = run_hook(cwd=git_repo)
    assert (out.returncode, out.stdout, out.stderr) == (0, "", "")
    assert len(stub.requests) == 1


def test_redirect_never_reaches_the_second_host(stub, other_stub, run_hook, git_repo):
    stub.redirect(to=other_stub.url)
    other_stub.reply_block("[claude-memory] second host")
    out = run_hook(cwd=git_repo)
    assert other_stub.requests == []
    assert (out.returncode, out.stdout) == (0, "")
    assert len(stub.requests) == 1


@pytest.mark.parametrize("config", ["missing_file", "not_json", "no_server", "no_headers",
                                    "variable_in_header", "project_scope_only"])
def test_unusable_registration_is_silent_and_sends_nothing(stub, run_hook, git_repo, config):
    out = run_hook(cwd=git_repo, config=config)
    assert (out.returncode, out.stdout, stub.requests) == (0, "", [])
    assert out.stderr == ""


def test_missing_cwd_and_bad_stdin_are_silent(stub, run_hook, tmp_path):
    assert run_hook(cwd=tmp_path / "gone").stdout == ""
    assert run_hook(raw_stdin="not json").returncode == 0
    assert stub.requests == []


@pytest.mark.parametrize("raw_stdin", ["", "[]", "{}", '{"cwd": 5}', '{"cwd": ""}'])
def test_unusable_stdin_is_silent(stub, run_hook, raw_stdin):
    out = run_hook(raw_stdin=raw_stdin)
    assert (out.returncode, out.stdout, out.stderr, stub.requests) == (0, "", "", [])


def test_off_switch_sends_nothing(stub, run_hook, git_repo):
    out = run_hook(cwd=git_repo, env={"CLAUDE_MEMORY_HOOK": "off"})
    assert stub.requests == []
    assert (out.returncode, out.stdout) == (0, "")


def test_stalled_server_is_bounded(stub, run_hook, git_repo):
    stub.stall(10)
    start = time.monotonic()
    out = run_hook(cwd=git_repo)
    assert time.monotonic() - start < 2.5 and (out.returncode, out.stdout) == (0, "")
    assert len(stub.requests) == 1


def test_trickling_server_is_bounded_by_the_watchdog(stub, run_hook, git_repo):
    stub.trickle(10)                     # the 1.5 s socket timeout never fires; only the watchdog ends this
    start = time.monotonic()
    out = run_hook(cwd=git_repo)
    assert time.monotonic() - start < 2.5 and (out.returncode, out.stdout) == (0, "")
    assert len(stub.requests) == 1


def test_closed_stdout_pipe_still_exits_cleanly(stub, run_hook, git_repo):
    # The block is fetched, then the write hits a pipe nobody is reading.
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        out = run_hook(cwd=git_repo, stdout=write_end)
    finally:
        os.close(write_end)
    assert (out.returncode, out.stderr) == (0, "")
    assert len(stub.requests) == 1


def _unused_local_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_proxy_variables_never_reach_the_child(stub, run_hook, git_repo, monkeypatch):
    dead_proxy = f"http://127.0.0.1:{_unused_local_port()}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, dead_proxy)
    stub.reply_block("[claude-memory] direct")
    out = run_hook(cwd=git_repo)
    assert json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"] == \
        "[claude-memory] direct"
    assert len(stub.requests) == 1


def test_child_never_consults_system_proxy_settings(home):
    # On macOS urllib falls back to the System Settings proxy when the environment
    # names none; no_proxy=* in the child's environment rules that out.
    probe = "import json, urllib.request; print(json.dumps(urllib.request.getproxies()))"
    out = subprocess.run([HOOK_PYTHON, "-c", probe], capture_output=True, text=True,
                         env=clean_env(home), timeout=RUN_TIMEOUT, check=True)
    assert json.loads(out.stdout) == {"no": "*"}


@pytest.mark.parametrize("headers", [
    {"authorization": f"Bearer {BEARER}"},
    # An exact-case key wins even when a lowercase one comes first.
    {"authorization": "Bearer wrong-bearer", "Authorization": f"Bearer {BEARER}"},
], ids=["lowercase", "exact-case-preferred"])
def test_authorization_header_name_is_case_insensitive(stub, run_hook, git_repo, headers):
    stub.reply_block("[claude-memory] any case")
    config = {"mcpServers": {"claude-memory": {"type": "http", "url": stub.url,
                                               "headers": headers}}}
    out = run_hook(cwd=git_repo, config=config)
    assert len(stub.requests) == 1
    assert stub.requests[0].headers["Authorization"] == f"Bearer {BEARER}"
    assert json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"] == \
        "[claude-memory] any case"


def test_server_name_override(stub, other_stub, run_hook, git_repo):
    stub.reply_block("[claude-memory] from my-memory")
    config = {"mcpServers": {"claude-memory": _entry(other_stub.url),
                             "my-memory": _entry(stub.url)}}
    out = run_hook(cwd=git_repo, config=config, env={"CLAUDE_MEMORY_SERVER_NAME": "my-memory"})
    assert json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"] == \
        "[claude-memory] from my-memory"
    assert len(stub.requests) == 1 and other_stub.requests == []


def test_bearer_never_reaches_git(stub, run_hook, git_repo, fake_git_on_path):
    run_hook(cwd=git_repo)                       # fake git records its argv and environment
    assert "rev-parse" in fake_git_on_path.recorded   # the fake really ran
    assert "test-bearer-123" not in fake_git_on_path.recorded
    assert stub.requests[0].headers["Authorization"] == "Bearer test-bearer-123"


# ---- check mode -----------------------------------------------------------

def test_check_mode_diagnoses_without_the_bearer(stub, run_check, git_repo):
    stub.reply_block("[claude-memory] hello")
    ok = run_check(git_repo)
    assert ok.returncode == 0 and "example-api" in ok.stdout and "200" in ok.stdout
    assert "test-bearer-123" not in ok.stdout + ok.stderr
    stub.status_401()
    bad = run_check(git_repo)
    assert bad.returncode == 1 and "401" in bad.stdout
    assert "no authorization header" in run_check(git_repo, config="no_headers").stdout
    # One line each, in order; exact lines, since a temporary path could contain "200".
    lines = ok.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == ["registration", "folder", "fetch", "block"]
    assert lines[1:] == ["folder: example-api", "fetch: 200",
                         f"block: {len('[claude-memory] hello')} characters"]
    assert "fetch: 401" in bad.stdout.splitlines()


@pytest.mark.parametrize("config, reason", [
    ("missing_file", "no config file"),
    ("not_json", "config unreadable"),
    ("no_server", "server not registered"),
    ("project_scope_only", "server not registered"),
    ("no_url", "no url"),
    ("no_headers", "no authorization header"),
    ("variable_in_header", "authorization uses a variable"),
])
def test_check_names_each_unusable_registration(stub, run_check, git_repo, config, reason):
    out = run_check(git_repo, config=config)
    assert out.returncode == 1 and reason in out.stdout
    assert out.stdout.splitlines()[0].startswith(f"registration: {reason} ")
    assert "test-bearer-123" not in out.stdout + out.stderr
    assert stub.requests == []


def test_check_mode_counts_an_empty_match_as_success(stub, run_check, git_repo):
    stub.empty_block()
    out = run_check(git_repo)
    assert out.returncode == 0 and "fetch: 200" in out.stdout.splitlines()
    assert out.stdout.splitlines()[-1].startswith("block: empty")


def test_check_mode_reports_an_error_payload_as_a_failure(stub, run_check, git_repo):
    stub.error_payload()
    out = run_check(git_repo)
    assert out.returncode == 1
    assert "fetch: not a session block" in out.stdout.splitlines()
    assert out.stdout.splitlines()[-1] == "block: none"
    assert "test-bearer-123" not in out.stdout and "test-bearer-123" not in out.stderr


def test_check_mode_reports_a_missing_directory(stub, run_check, tmp_path):
    out = run_check(tmp_path / "gone")
    assert out.returncode == 1 and out.stdout.splitlines()[1].startswith("folder: none")
    assert stub.requests == []


def test_check_without_a_directory_uses_the_current_one(stub, run_check, git_repo):
    out = run_check(cwd=git_repo / "src")
    assert out.returncode == 0 and "example-api" in out.stdout
    assert _folder_sent(stub) == "example-api"


# ---- certificates ---------------------------------------------------------

def test_source_never_disables_certificate_checks():
    src = HOOK.read_text()
    assert "_create_unverified_context" not in src and "CERT_NONE" not in src


@pytest.fixture
def self_signed_stub(tmp_path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl is needed to make a self-signed certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True, timeout=30)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    with StubServer(ssl_context=context) as server:
        yield server


def test_untrusted_certificate_is_refused(self_signed_stub, run_hook, run_check, git_repo):
    config = {"mcpServers": {"claude-memory": _entry(self_signed_stub.url)}}
    assert self_signed_stub.url.startswith("https://")
    out = run_hook(cwd=git_repo, config=config)
    assert (out.returncode, out.stdout) == (0, "")
    check = run_check(git_repo, config=config)
    assert check.returncode == 1 and "tls" in check.stdout
    assert self_signed_stub.requests == []
