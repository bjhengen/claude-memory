"""The session_context tool: one block of project state for session-start hooks."""

import json
import uuid
from unittest.mock import MagicMock

import pytest

from src.helpers import client_label
from src.identity import Identity, reset_identity, set_identity
from src.server import AppContext
from src.tools.session_context import session_context


def _ctx(pool):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = AppContext(
        db=pool, openai=MagicMock(), anthropic=MagicMock(),
    )
    return ctx


@pytest.fixture
async def client(db_pool):
    client_id = f"apikey:sc-{uuid.uuid4().hex[:12]}"
    set_identity(Identity(family="codex", client_id=client_id,
                          scopes=["read", "write"], source="apikey"))
    yield client_id
    reset_identity()
    await db_pool.execute(
        "DELETE FROM retrieval_log WHERE source_client_id = $1", client_id)


@pytest.fixture
def uniq():
    return uuid.uuid4().hex[:8]


async def _last_log(db_pool, client_id):
    return await db_pool.fetchrow(
        """SELECT * FROM retrieval_log WHERE source_client_id = $1
           ORDER BY id DESC LIMIT 1""", client_id)


async def _seed(db_pool, name, focus="a focus", age_days=0, agent="claude",
                client_id=None, with_state=True):
    pid = await db_pool.fetchval(
        "INSERT INTO projects (name) VALUES ($1) RETURNING id", name)
    if with_state:
        await db_pool.execute(
            """INSERT INTO project_state
                   (project_id, current_focus, blockers, next_steps, updated_at,
                    source_agent, source_client_id)
               VALUES ($1, $2, ARRAY[]::text[], ARRAY['do it'],
                       NOW() - make_interval(days => $3), $4, $5)""",
            pid, focus, age_days, agent, client_id)
    return pid


async def _drop(db_pool, pid):
    await db_pool.execute("DELETE FROM projects WHERE id = $1", pid)


@pytest.mark.asyncio
async def test_match_returns_block_and_logs_project(db_pool, client, uniq):
    name = f"sc-proj-{uniq}"
    pid = await _seed(db_pool, name, focus="ship the thing")
    try:
        text = await session_context(folder=name.replace("sc-proj", "SC-Proj"),
                                     ctx=_ctx(db_pool))
        assert text.startswith(f'[claude-memory] Project "{name}":')
        assert "Focus: ship the thing" in text
        row = await _last_log(db_pool, client)
        items = json.loads(row["items"])
        assert row["tool"] == "session_context" and row["result_count"] == len(items)
        assert items[0] == {"type": "project", "id": pid}
        assert all(i["type"] == "guardrail" for i in items[1:])
    finally:
        await _drop(db_pool, pid)


@pytest.mark.asyncio
async def test_no_match_is_empty_and_logs_zero(db_pool, client, uniq):
    assert await session_context(folder=f"sc-no-such-{uniq}", ctx=_ctx(db_pool)) == ""
    row = await _last_log(db_pool, client)
    assert (row["tool"], row["result_count"], json.loads(row["items"])) == (
        "session_context", 0, [])


@pytest.mark.asyncio
async def test_header_names_the_writer(db_pool, client, uniq):
    name = f"sc-writer-{uniq}"
    key_id = await db_pool.fetchval(
        """INSERT INTO api_keys (api_key_hash, family, client_name, label, scopes)
           VALUES ($1, 'claude', 'cn', 'laptop', ARRAY['read']) RETURNING id""",
        f"sc-hash-{uniq}")
    pid = await _seed(db_pool, name, agent="claude", client_id=f"apikey:{key_id}")
    try:
        text = await session_context(folder=name, ctx=_ctx(db_pool))
        assert "by claude (laptop)" in text
        assert await client_label(db_pool, f"apikey:{key_id}") == "laptop"
    finally:
        await _drop(db_pool, pid)
        await db_pool.execute("DELETE FROM api_keys WHERE id = $1", key_id)


@pytest.mark.asyncio
async def test_unknown_client_shows_raw_id(db_pool, client, uniq):
    name = f"sc-raw-{uniq}"
    pid = await _seed(db_pool, name, agent="codex", client_id="apikey:999999999")
    try:
        text = await session_context(folder=name, ctx=_ctx(db_pool))
        assert "by codex (apikey:999999999)" in text
        assert await client_label(db_pool, "apikey:not-a-number") == "apikey:not-a-number"
        assert await client_label(db_pool, None) is None
    finally:
        await _drop(db_pool, pid)


@pytest.mark.asyncio
async def test_oauth_client_label(db_pool, uniq):
    cid = f"sc-oauth-{uniq}"
    await db_pool.execute(
        "INSERT INTO oauth_clients (client_id, client_name, raw_data) VALUES ($1, 'Phone App', '{}'::jsonb)",
        cid)
    try:
        assert await client_label(db_pool, f"oauth:{cid}") == "Phone App"
        assert await client_label(db_pool, "oauth:missing") == "oauth:missing"
    finally:
        await db_pool.execute("DELETE FROM oauth_clients WHERE client_id = $1", cid)


@pytest.mark.asyncio
async def test_stale_state_and_no_state(db_pool, client, uniq):
    stale = await _seed(db_pool, f"sc-stale-{uniq}", age_days=30)
    nostate = await _seed(db_pool, f"sc-nostate-{uniq}", with_state=False)
    try:
        assert "is 30 days old" in await session_context(
            folder=f"sc-stale-{uniq}", ctx=_ctx(db_pool))
        assert "no state recorded" in await session_context(
            folder=f"sc-nostate-{uniq}", ctx=_ctx(db_pool))
    finally:
        await _drop(db_pool, stale)
        await _drop(db_pool, nostate)


@pytest.mark.asyncio
async def test_cap_applies_through_the_tool(db_pool, client, monkeypatch, uniq):
    monkeypatch.setattr("src.tools.session_context.SESSION_CONTEXT_MAX_CHARS", 600)
    pid = await _seed(db_pool, f"sc-huge-{uniq}", focus="x" * 20000)
    try:
        text = await session_context(folder=f"sc-huge-{uniq}", ctx=_ctx(db_pool))
        assert 0 < len(text) <= 600
    finally:
        await _drop(db_pool, pid)
