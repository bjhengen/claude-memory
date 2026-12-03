"""resolve_project_from_folder maps a bare folder name to a project id."""

import uuid
from contextlib import asynccontextmanager

import pytest

from src.helpers import resolve_project_from_folder


def _u():
    return uuid.uuid4().hex[:8]


@asynccontextmanager
async def _projects(db_pool, rows):
    """Insert (name, path) projects; yield their ids; delete them afterwards."""
    ids = []
    try:
        for name, path in rows:
            r = await db_pool.fetchrow(
                "INSERT INTO projects (name, path) VALUES ($1, $2) RETURNING id",
                name, path,
            )
            ids.append(r["id"])
        yield ids
    finally:
        await db_pool.execute("DELETE FROM project_aliases WHERE project_id = ANY($1)", ids)
        await db_pool.execute("DELETE FROM projects WHERE id = ANY($1)", ids)


async def test_alias_and_name_match(db_pool):
    u = _u()
    async with _projects(db_pool, [(f"fr-aliased-{u}", None), (f"FR-Named-{u}", None)]) as (pid_a, pid_n):
        await db_pool.execute(
            "INSERT INTO project_aliases (alias, project_id) VALUES ($1, $2)",
            f"fr-alias-{u}", pid_a,
        )
        assert await resolve_project_from_folder(db_pool, f"fr-alias-{u}") == pid_a
        assert await resolve_project_from_folder(db_pool, f"fr-named-{u}") == pid_n


async def test_path_segment_match(db_pool):
    u = _u()
    async with _projects(db_pool, [(f"fr-path-{u}", f"/srv/work/FR-Tools-{u}/")]) as (pid,):
        assert await resolve_project_from_folder(db_pool, f"fr-tools-{u}") == pid


async def test_name_wins_over_path(db_pool):
    u = _u()
    async with _projects(db_pool, [(f"fr-x-{u}", None), (f"fr-other-{u}", f"/a/fr-x-{u}")]) as (pid_named, _):
        assert await resolve_project_from_folder(db_pool, f"fr-x-{u}") == pid_named


async def test_ambiguous_path_is_no_match(db_pool):
    u = _u()
    async with _projects(db_pool, [(f"fr-d1-{u}", f"/a/fr-dup-{u}"), (f"fr-d2-{u}", f"/b/fr-dup-{u}")]):
        assert await resolve_project_from_folder(db_pool, f"fr-dup-{u}") is None


async def test_wildcards_are_literal(db_pool):
    u = _u()
    async with _projects(db_pool, [(f"fr-w-{u}", f"/a/frxb{u}")]):
        assert await resolve_project_from_folder(db_pool, f"fr_b{u}") is None
        assert await resolve_project_from_folder(db_pool, "fr%") is None


@pytest.mark.parametrize("folder", ["", "   ", "a/b", "x" * 101, "fr-no-such-project"])
async def test_bad_or_unknown_input_is_no_match(db_pool, folder):
    assert await resolve_project_from_folder(db_pool, folder) is None
