"""The contract between the block renderer, the session_context tool and the hook.

The hook is never run here. Its module is loaded by path without running main,
and only its result parser is called, so nothing reads a config or sends a
request.
"""

import importlib.util
import json
import pathlib
import uuid
from datetime import date

import pytest

from src.session_block import GuardrailView, StateView, render_block
from tests.e2e_support import authed_client, rpc_call

HOOK = pathlib.Path(__file__).resolve().parent.parent / "hooks" / "session_context_hook.py"


@pytest.fixture
def hook(tmp_path, monkeypatch):
    # Loading defines functions only; even so, any config read would find nothing.
    monkeypatch.setenv("CLAUDE_MEMORY_CONFIG", str(tmp_path / "absent.json"))
    spec = importlib.util.spec_from_file_location("session_context_hook_under_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tool_result(text: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
        "content": [{"type": "text", "text": text}], "isError": False}}).encode("utf-8")


def _state(**kw):
    base = dict(current_focus="Finishing the token refresh rework.",
                blockers=["Waiting on a decision about session length."],
                next_steps=["Fix the double-submit.", "Re-run the load test."],
                age_days=3, writer_agent="claude", writer_label="laptop")
    base.update(kw)
    return StateView(**base)


_GUARDRAILS = [GuardrailView(i, "Never force-push to main.", "critical", "always", i % 2 == 0,
                             "claude", date(2026, 12, 1), False) for i in range(1, 11)]


@pytest.mark.parametrize("name, state, guardrails, cap", [
    ("example-api", _state(), (), 2000),
    ("example-api", _state(age_days=30), _GUARDRAILS, 2000),
    ("example-mobile-app", None, _GUARDRAILS, 2000),
    ('x": "\\ \x01' * 20, _state(current_focus="f" * 5000, writer_label="x). (y"), _GUARDRAILS, 600),
], ids=["fresh", "stale-with-guardrails", "no-state", "hostile-and-clipped"])
def test_rendered_blocks_pass_the_hook_parser_unchanged(hook, name, state, guardrails, cap):
    text = render_block(name, state, guardrails, max_chars=cap).text
    assert hook._parse_result(_tool_result(text)) == (text, "200")


def test_an_empty_result_is_an_empty_match_to_the_hook(hook):
    assert hook._parse_result(_tool_result("")) == ("", "200")


@pytest.mark.asyncio
async def test_server_replies_pass_the_hook_parser(hook):
    name = f"sc-contract-{uuid.uuid4().hex[:8]}"
    pid = None
    async with authed_client() as (client, headers, pool):
        try:
            none = await client.post("/mcp", headers=headers, json=rpc_call(
                "session_context", {"folder": f"sc-contract-none-{uuid.uuid4().hex[:8]}"}))
            assert none.status_code == 200
            result = none.json()["result"]
            assert result["isError"] is False
            assert result["content"][0]["text"] == ""
            assert hook._parse_result(none.content) == ("", "200")

            pid = await pool.fetchval(
                "INSERT INTO projects (name) VALUES ($1) RETURNING id", name)
            await pool.execute(
                "INSERT INTO project_state (project_id, current_focus) VALUES ($1, 'focus')", pid)
            match = await client.post("/mcp", headers=headers,
                                      json=rpc_call("session_context", {"folder": name}))
            assert match.status_code == 200
            text = match.json()["result"]["content"][0]["text"]
            assert text.startswith(f'[claude-memory] Project "{name}":')
            assert hook._parse_result(match.content) == (text, "200")
        finally:
            if pid is not None:
                await pool.execute("DELETE FROM projects WHERE id = $1", pid)
