"""Session-start context: one size-capped block of project state."""

from mcp.server.fastmcp import Context

from src.config import SESSION_CONTEXT_MAX_CHARS
from src.helpers import client_label, resolve_project_from_folder
from src.retrieval_log import log_retrieval
from src.server import mcp
from src.session_block import StateView, render_block


@mcp.tool()
async def session_context(folder: str, ctx: Context = None) -> str:
    """
    Return a short block of project state for a working folder.

    Called by session-start hooks, which pass the folder name. Agents
    normally use get_project instead. Returns an empty string when the
    folder matches no project.

    Args:
        folder: Folder name (not a path), matched against project names,
            aliases and path endings
    """
    app = ctx.request_context.lifespan_context
    project_id = await resolve_project_from_folder(app.db, folder)
    if project_id is None:
        await log_retrieval(ctx, "session_context")
        return ""

    name = await app.db.fetchval("SELECT name FROM projects WHERE id = $1", project_id)
    row = await app.db.fetchrow(
        """SELECT current_focus, blockers, next_steps, source_agent, source_client_id,
                  floor(EXTRACT(EPOCH FROM (NOW() - updated_at)) / 86400)::int
                      AS state_age_days
           FROM project_state WHERE project_id = $1""",
        project_id,
    )
    state = None
    if row:
        state = StateView(
            current_focus=row["current_focus"],
            blockers=list(row["blockers"] or []),
            next_steps=list(row["next_steps"] or []),
            age_days=row["state_age_days"],
            writer_agent=row["source_agent"],
            writer_label=await client_label(app.db, row["source_client_id"]),
        )

    block = render_block(name, state, (), SESSION_CONTEXT_MAX_CHARS)
    await log_retrieval(
        ctx, "session_context",
        [("project", project_id)] + [("guardrail", g) for g in block.shown_guardrail_ids],
    )
    return block.text
