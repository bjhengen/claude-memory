"""Shared helpers for tests that drive the real MCP server over ASGI."""

import hashlib
import os
import secrets
from contextlib import asynccontextmanager

import asyncpg
import httpx

from tests.test_identity_e2e import _drive_lifespan

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def rpc_call(name: str, arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def rpc_initialize() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 0,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "spike", "version": "0.0.0"},
        },
    }


@asynccontextmanager
async def authed_client(scopes: list[str] | None = None):
    """Yield (client, headers, pool) against a fresh copy of the real server.

    The module-level app cannot be reused: its session manager runs once per
    process. Each use builds a new app and restores the shared state on exit.
    Never send a wrong bearer after a good one inside one block; the identity
    from the first request stays in context under ASGITransport.
    """
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        raise RuntimeError("TEST_DATABASE_URL must be set to run the end-to-end tests")
    os.environ["DATABASE_URL"] = url
    os.environ.setdefault("OPENAI_API_KEY", "sk-dummy")
    os.environ.setdefault("ANTHROPIC_API_KEY", "sk-dummy")

    from src import server as server_module
    from src.server import mcp, oauth_provider

    pool = await asyncpg.create_pool(url, min_size=1, max_size=3)
    bearer = f"e2e-{secrets.token_hex(16)}"
    key_hash = hashlib.sha256(bearer.encode()).hexdigest()
    key_id = None
    saved_manager = mcp._session_manager
    saved_url = server_module.DATABASE_URL
    saved_oauth_pool = oauth_provider._pool
    try:
        key_id = await pool.fetchval(
            """INSERT INTO api_keys (api_key_hash, family, client_name, label, scopes)
               VALUES ($1, 'claude', 'e2e', 'e2e-helper', $2) RETURNING id""",
            key_hash, scopes if scopes is not None else ["read", "write"],
        )
        server_module.DATABASE_URL = url
        server_module._db_pool = pool
        oauth_provider.set_pool(pool)

        mcp._session_manager = None
        fresh = mcp.streamable_http_app()
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {bearer}"}
        transport = httpx.ASGITransport(app=fresh)
        async with _drive_lifespan(fresh), httpx.AsyncClient(
            transport=transport, base_url="http://localhost:8003"
        ) as client:
            yield client, headers, pool
    finally:
        mcp._session_manager = saved_manager
        server_module._db_pool = None
        server_module.DATABASE_URL = saved_url
        oauth_provider._pool = saved_oauth_pool
        await pool.close()
        if key_id is not None:
            conn = await asyncpg.connect(url)
            try:
                # The server logs reads under this key's client id; remove them with the key.
                await conn.execute("DELETE FROM retrieval_log WHERE source_client_id = $1",
                                   f"apikey:{key_id}")
                await conn.execute("DELETE FROM api_keys WHERE id = $1", key_id)
            finally:
                await conn.close()
