"""Shared helper functions used across tool modules."""

import asyncpg


async def resolve_project_id(pool: asyncpg.Pool, name: str) -> int | None:
    """
    Resolve a project name to its ID, checking aliases first.
    Case-insensitive matching.

    Returns project ID or None if not found.
    """
    # Check aliases first
    row = await pool.fetchrow(
        "SELECT project_id FROM project_aliases WHERE LOWER(alias) = LOWER($1)",
        name
    )
    if row:
        return row["project_id"]

    # Fall back to direct name match
    row = await pool.fetchrow(
        "SELECT id FROM projects WHERE LOWER(name) = LOWER($1)",
        name
    )
    return row["id"] if row else None


async def resolve_project_from_folder(pool: asyncpg.Pool, folder: str) -> int | None:
    """
    Resolve a bare folder name to a project id.

    Tries alias then name (via resolve_project_id), then falls back to the last
    segment of a project's path. Equality only, never LIKE, so wildcard
    characters in the input are literal. An ambiguous path match is no match.
    """
    folder = (folder or "").strip()
    if not folder or len(folder) > 100 or "/" in folder:
        return None

    project_id = await resolve_project_id(pool, folder)
    if project_id is not None:
        return project_id

    rows = await pool.fetch(
        """
        SELECT id FROM projects
        WHERE path IS NOT NULL
          AND LOWER(regexp_replace(rtrim(path, '/'), '^.*/', '')) = LOWER($1)
        LIMIT 2
        """,
        folder,
    )
    return rows[0]["id"] if len(rows) == 1 else None


async def fetch_annotations(pool: asyncpg.Pool, entity_type: str, entity_id: int) -> list[dict]:
    """Fetch all annotations for an entity. Used by get_* tools for auto-injection."""
    rows = await pool.fetch(
        "SELECT id, note, updated_at FROM annotations "
        "WHERE entity_type = $1 AND entity_id = $2 ORDER BY created_at",
        entity_type, entity_id
    )
    return [
        {"id": r["id"], "note": r["note"], "updated_at": r["updated_at"].isoformat()}
        for r in rows
    ]
