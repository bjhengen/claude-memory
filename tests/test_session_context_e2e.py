"""session_context through the real HTTP server, with no initialize first."""

import hashlib
import os
import uuid

import asyncpg
import pytest

from src.instructions import INSTRUCTIONS
from tests.e2e_support import authed_client, rpc_call, rpc_initialize


@pytest.mark.asyncio
async def test_single_request_returns_block():
    name = f"sc-e2e-{uuid.uuid4().hex[:8]}"
    pid = None
    async with authed_client() as (client, headers, pool):
        try:
            pid = await pool.fetchval(
                "INSERT INTO projects (name) VALUES ($1) RETURNING id", name)
            await pool.execute(
                "INSERT INTO project_state (project_id, current_focus) VALUES ($1, 'e2e focus')",
                pid)
            r = await client.post("/mcp", headers=headers,
                                  json=rpc_call("session_context", {"folder": name}))
            assert r.status_code == 200
            result = r.json()["result"]
            assert result["isError"] is False
            assert result["content"][0]["text"].startswith(
                f'[claude-memory] Project "{name}":')
        finally:
            if pid is not None:
                await pool.execute("DELETE FROM projects WHERE id = $1", pid)


@pytest.mark.asyncio
async def test_missing_bearer_is_refused():
    async with authed_client() as (client, headers, pool):
        bare = {k: v for k, v in headers.items() if k != "Authorization"}
        r = await client.post("/mcp", headers=bare,
                              json=rpc_call("session_context", {"folder": "x"}))
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_authed_client_removes_its_log_rows():
    async with authed_client() as (client, headers, pool):
        bearer = headers["Authorization"].removeprefix("Bearer ")
        key_id = await pool.fetchval("SELECT id FROM api_keys WHERE api_key_hash = $1",
                                     hashlib.sha256(bearer.encode()).hexdigest())
        client_id = f"apikey:{key_id}"
        r = await client.post("/mcp", headers=headers, json=rpc_call(
            "session_context", {"folder": f"sc-e2e-none-{uuid.uuid4().hex[:8]}"}))
        assert r.status_code == 200
        logged = await pool.fetchval(
            "SELECT count(*) FROM retrieval_log WHERE source_client_id = $1", client_id)
        assert logged == 1      # the call was logged, so the check below is not vacuous
    conn = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    try:
        left = await conn.fetchval(
            "SELECT count(*) FROM retrieval_log WHERE source_client_id = $1", client_id)
    finally:
        await conn.close()
    assert left == 0


@pytest.mark.asyncio
async def test_initialize_carries_instructions():
    async with authed_client() as (client, headers, pool):
        r = await client.post("/mcp", headers=headers, json=rpc_initialize())
        assert r.json()["result"]["instructions"] == INSTRUCTIONS
