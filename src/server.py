"""
Claude Memory MCP Server

A persistent memory system for Claude Code sessions.
Provides structured storage and semantic search across lessons, patterns, and project context.
"""

import html
import ipaddress
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator

import asyncpg
from openai import AsyncOpenAI
from anthropic import AsyncAnthropic
from mcp.server.fastmcp import FastMCP
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, HTMLResponse, RedirectResponse

from src.config import DATABASE_URL, OPENAI_API_KEY, ISSUER_URL, security_settings
from src.auth import MemoryOAuthProvider
from src import approve_gate
from src.instructions import INSTRUCTIONS

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ============================================
# Application Setup
# ============================================

@dataclass
class AppContext:
    """Shared application resources."""
    db: asyncpg.Pool
    openai: AsyncOpenAI
    anthropic: AsyncAnthropic


# App-level shared resources (outlive individual MCP sessions)
_db_pool: asyncpg.Pool | None = None
_openai_client: AsyncOpenAI | None = None
_anthropic_client: AsyncAnthropic | None = None


async def _ensure_pool() -> tuple[asyncpg.Pool, AsyncOpenAI, AsyncAnthropic]:
    """Create or return the shared connection pool, OpenAI, and Anthropic clients.

    The pool lives at the ASGI app level, NOT per-MCP-session.
    With stateless_http=True the MCP lifespan runs per-request;
    creating/closing the pool there left OAuth routes (which run
    outside MCP sessions) hitting a dead pool.
    """
    global _db_pool, _openai_client, _anthropic_client
    if _db_pool is None or _db_pool._closed:
        _db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
        oauth_provider.set_pool(_db_pool)
        logger.info("Database connection pool created")
    if _openai_client is None:
        _openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)
    if _anthropic_client is None:
        _anthropic_client = AsyncAnthropic()  # reads ANTHROPIC_API_KEY from env
    return _db_pool, _openai_client, _anthropic_client


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    """Provide shared resources to MCP tool handlers.

    Pool is managed at ASGI app level (_ensure_pool / shutdown event),
    NOT created or closed here — this runs per-session in stateless mode.
    """
    pool, openai_client, anthropic_client = await _ensure_pool()
    yield AppContext(db=pool, openai=openai_client, anthropic=anthropic_client)


# Create OAuth provider
oauth_provider = MemoryOAuthProvider()

# Rate limiter for failed /approve attempts, keyed by client IP. In-memory and
# per-process — fine for the single-replica MCP server.
_approve_rate_limiter = approve_gate.RateLimiter(max_attempts=10, window=900)

# The /approve page must not be framed (clickjacking the one-click button).
_APPROVE_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
}


def _peer_is_trusted_proxy(peer: str) -> bool:
    """Whether X-Real-IP from this peer may be trusted.

    The app's only published ingress is nginx on the host loopback; because that
    port is published on 127.0.0.1, Docker's userland proxy relays it and the
    container sees the *private bridge gateway* as the peer, not loopback. So we
    trust loopback and private-range peers (the controlled compose network) but
    never a public peer — a public peer would mean the app was exposed without
    nginx, where a client could forge the header to evade rate limiting.
    """
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _client_ip(request: "Request") -> str:
    """Client IP for rate-limiting, from nginx's X-Real-IP when the peer is a
    trusted proxy, else the raw peer."""
    peer = request.client.host if request.client else "unknown"
    if _peer_is_trusted_proxy(peer):
        xri = request.headers.get("x-real-ip")
        if xri:
            return xri.strip()
    return peer

# Configure OAuth auth settings
auth_settings = AuthSettings(
    issuer_url=ISSUER_URL,
    resource_server_url=f"{ISSUER_URL}/mcp",
    client_registration_options=ClientRegistrationOptions(
        enabled=True,
    ),
    revocation_options=RevocationOptions(enabled=True),
)

# Create the MCP server with OAuth
mcp = FastMCP(
    "Claude Memory",
    lifespan=app_lifespan,
    stateless_http=True,
    json_response=True,
    transport_security=security_settings,
    auth=auth_settings,
    auth_server_provider=oauth_provider,
    instructions=INSTRUCTIONS,
)


# ============================================
# Custom Routes (no auth required)
# ============================================

@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    """Health check endpoint for monitoring."""
    return JSONResponse({"status": "healthy", "service": "claude-memory"})


@mcp.custom_route("/ready", methods=["GET"])
async def ready_check(request: Request) -> PlainTextResponse:
    """Readiness check endpoint."""
    return PlainTextResponse("ready")


@mcp.custom_route("/approve", methods=["GET", "POST"])
async def approve_authorization(request: Request):
    """OAuth authorization approval page, gated by a passphrase.

    A POST here issues an auth code (exchangeable for a read/write token), so it
    must prove the human: either a valid remember-this-browser cookie or the
    correct passphrase. See src/approve_gate.py.
    """
    if request.method == "GET":
        request_id = request.query_params.get("id")
        if not request_id or request_id not in oauth_provider._pending_auth:
            return HTMLResponse(
                "<h1>Invalid or expired authorization request</h1>",
                status_code=400,
                headers=_APPROVE_HEADERS,
            )

        # Show what is being authorized so the human can refuse an unexpected
        # client or redirect (confused-deputy defense). The redirect host is the
        # security-relevant identifier and goes first; the client name is
        # attacker-controllable, so it's escaped and labeled unverified. Scopes
        # are NOT shown as requested — every OAuth token is granted full
        # non-admin read+write regardless (see identity.py), so we state the
        # real grant instead of the client's (meaningless) requested scopes.
        pending = oauth_provider._pending_auth[request_id]
        _client = pending["client"]
        _params = pending["params"]
        _name = html.escape(_client.client_name or "(unnamed client)")
        _redirect = html.escape(str(_params.redirect_uri))
        details_html = (
            '<div class="details">'
            f"<div><span>Redirects to</span><code>{_redirect}</code></div>"
            f"<div><span>Application</span><code>{_name} "
            "<em>(self-reported, unverified)</em></code></div>"
            "<div><span>Grants</span><code>Full read and write access "
            "(non-admin)</code></div>"
            "</div>"
        )

        # A browser that has passed the passphrase recently skips re-typing it.
        remembered = approve_gate.verify_cookie(request.cookies.get(approve_gate.COOKIE_NAME))
        passphrase_field = "" if remembered else (
            '<input type="password" name="passphrase" placeholder="Passphrase" '
            'autofocus required autocomplete="current-password">'
        )

        page = f"""<!DOCTYPE html>
<html>
<head>
    <title>Authorize - Claude Memory</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            display: flex; justify-content: center; align-items: center;
            min-height: 100vh; margin: 0; background: #f0f2f5;
        }}
        .card {{
            background: white; padding: 2.5rem; border-radius: 16px;
            box-shadow: 0 4px 24px rgba(0,0,0,0.08); max-width: 420px;
            text-align: center; width: 90%;
        }}
        .icon {{ font-size: 3rem; margin-bottom: 1rem; }}
        h1 {{ font-size: 1.4rem; margin: 0 0 0.5rem; color: #1a1a2e; }}
        p {{ color: #555; line-height: 1.5; margin: 0.5rem 0 1.5rem; }}
        button {{
            background: #6366f1; color: white; border: none;
            padding: 14px 32px; border-radius: 10px; font-size: 1rem;
            cursor: pointer; width: 100%; font-weight: 600;
            transition: background 0.2s;
        }}
        button:hover {{ background: #4f46e5; }}
        input[type=password] {{
            width: 100%; box-sizing: border-box; padding: 13px 14px;
            margin-bottom: 0.75rem; border: 1px solid #d1d5db;
            border-radius: 10px; font-size: 1rem;
        }}
        .details {{
            text-align: left; background: #f8f9fb; border: 1px solid #e5e7eb;
            border-radius: 10px; padding: 0.9rem 1rem; margin-bottom: 1.25rem;
            font-size: 0.9rem;
        }}
        .details div {{ display: flex; justify-content: space-between; gap: 1rem; margin: 0.25rem 0; }}
        .details span {{ color: #6b7280; }}
        .details code {{ color: #1a1a2e; word-break: break-all; text-align: right; }}
    </style>
</head>
<body>
    <div class="card">
        <div class="icon">&#129302;</div>
        <h1>Claude Memory</h1>
        <p>An application is requesting access to your memory server. Confirm these details before authorizing.</p>
        {details_html}
        <form method="POST">
            <input type="hidden" name="id" value="{html.escape(request_id)}">
            {passphrase_field}
            <button type="submit">Authorize Access</button>
        </form>
    </div>
</body>
</html>"""
        return HTMLResponse(page, headers=_APPROVE_HEADERS)

    else:  # POST
        form = await request.form()
        request_id = form.get("id")
        if not request_id:
            return HTMLResponse("<h1>Missing request ID</h1>", status_code=400,
                                headers=_APPROVE_HEADERS)

        # Authorize if this browser is remembered, else require the passphrase.
        # The remembered-cookie check runs BEFORE the rate limiter, so an
        # attacker's failed attempts can never lock out a remembered browser.
        set_cookie = False
        if approve_gate.verify_cookie(request.cookies.get(approve_gate.COOKIE_NAME)):
            pass  # remembered → authorized, skip the limiter entirely
        else:
            client_ip = _client_ip(request)
            if not _approve_rate_limiter.allowed(client_ip):
                logger.warning("Rate-limited /approve attempts from %s", client_ip)
                return HTMLResponse(
                    "<h1>Too many attempts</h1><p>Try again later.</p>",
                    status_code=429,
                    headers=_APPROVE_HEADERS,
                )
            if approve_gate.verify_passphrase(form.get("passphrase")):
                set_cookie = True
            else:
                _approve_rate_limiter.record_failure(client_ip)
                logger.warning("Rejected /approve (bad/missing passphrase) from %s", client_ip)
                return HTMLResponse(
                    "<h1>Authorization denied</h1><p>Incorrect or missing passphrase.</p>",
                    status_code=403,
                    headers=_APPROVE_HEADERS,
                )

        try:
            redirect_url = await oauth_provider.approve_authorization(str(request_id))
        except ValueError as e:
            return HTMLResponse(f"<h1>{html.escape(str(e))}</h1>", status_code=400,
                                headers=_APPROVE_HEADERS)

        response = RedirectResponse(url=redirect_url, status_code=302, headers=_APPROVE_HEADERS)
        if set_cookie:
            token = approve_gate.make_cookie()
            if token:
                response.set_cookie(
                    approve_gate.COOKIE_NAME, token,
                    max_age=approve_gate.DEFAULT_TTL,
                    httponly=True, secure=True, samesite="lax",
                )
        return response


# ============================================
# Register tool modules (must be after mcp is created)
# ============================================

import src.tools.search      # noqa: E402, F401
import src.tools.projects    # noqa: E402, F401
import src.tools.infra       # noqa: E402, F401
import src.tools.lessons     # noqa: E402, F401
import src.tools.sessions    # noqa: E402, F401
import src.tools.journal     # noqa: E402, F401
import src.tools.admin       # noqa: E402, F401
import src.tools.agents      # noqa: E402, F401
import src.tools.specs       # noqa: E402, F401
import src.tools.mcp_registry  # noqa: E402, F401
import src.tools.annotations  # noqa: E402, F401
import src.tools.consolidation  # noqa: E402, F401
import src.tools.backlog_apply  # noqa: E402, F401
import src.tools.session_context  # noqa: E402, F401


# ============================================
# ASGI App for uvicorn
# ============================================

app = mcp.streamable_http_app()


# `@app.on_event("startup"/"shutdown")` is silently ignored by the Starlette app that
# `mcp.streamable_http_app()` returns (modern Starlette uses lifespan context managers;
# on_event is deprecated and no longer routed). Compose our pool init around MCP's
# own lifespan (which initializes the StreamableHTTPSessionManager's task group).
_mcp_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _app_lifespan(_app):
    """Create the shared DB pool, then delegate to MCP's lifespan, then teardown."""
    await _ensure_pool()
    logger.info("ASGI app startup complete — pool ready for OAuth and MCP")
    try:
        async with _mcp_lifespan(_app):
            yield
    finally:
        global _db_pool
        if _db_pool is not None:
            await _db_pool.close()
            _db_pool = None
            logger.info("Database connection pool closed")


app.router.lifespan_context = _app_lifespan


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "src.server:app",
        host="0.0.0.0",
        port=8003,
        reload=False,
        log_level="info",
        access_log=True
    )
