"""Reviewed offline roster export and atomic real PostgreSQL ingestion."""

import asyncio
import json

import pytest
from sqlalchemy import text
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn

from workshop_api.db import V23Database
from workshop_api.roster_sync import RosterSnapshot, import_roster_file, load_roster_file


def row(team="TEAM001", revision=1, *, active=True, members=None):
    return {
        "teamId": team,
        "teamName": team,
        "revision": revision,
        "memberNt": ["Member"] if members is None else members,
        "isActive": active,
    }


def test_load_valid_file_preserves_exact_members_and_count(tmp_path):
    path = tmp_path / "roster.json"
    path.write_text(json.dumps([row(), row("TEAM002", active=False, members=[])]), encoding="utf-8")
    snapshots = load_roster_file(path, expected_count=2)
    assert snapshots == (
        RosterSnapshot("TEAM001", "TEAM001", 1, ("Member",)),
        RosterSnapshot("TEAM002", "TEAM002", 1, (), is_active=False),
    )
    with pytest.raises(ValueError, match="count"):
        load_roster_file(path, expected_count=75)


@pytest.mark.parametrize("data", [
    b"[]", b"{}",
    b'[{"teamId":"X","teamId":"Y"}]',
    b'[{"teamId":NaN}]',
    b"\xff",
    [row(), row()],
    [row("robot_library")],
    [row(revision=True)],
    [row(revision=-1)],
    [row(active=1)],
    [row(members="MEMBER")],
    [row(members=["NT", "NT"])],
    [row(members=[" NT"])],
    [row(members=["NT\x00"])],
    [{"teamId": "A", "teamName": "A", "revision": 1, "memberNt": []}],
    [{**row(), "isAdmin": True}],
])
def test_invalid_file_fails_before_db(tmp_path, data):
    path = tmp_path / "invalid.json"
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode("utf-8"))
    with pytest.raises(ValueError):
        load_roster_file(path)


def test_atomic_75_roster_file_dry_run_replay_stale_conflict_and_explicit_disable(dsn, tmp_path):
    alembic(dsn, "upgrade", "head")
    path = tmp_path / "roster.json"
    export = [row(f"TEAM{i:03}", members=[f"MEMBER{i:03}"]) for i in range(75)]
    path.write_text(json.dumps(export), encoding="utf-8")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)

        async def current():
            async with db.transaction() as session:
                return (await session.execute(text("""
                    SELECT id,official_team_id,team_name,member_nt,roster_revision,is_active
                    FROM workbench.team_workspaces ORDER BY official_team_id
                """))).all()

        try:
            snapshots = load_roster_file(path, expected_count=75)
            assert await import_roster_file(db, snapshots) == {
                "created": 75, "updated": 0, "replayed": 0}
            assert await current() == []
            assert await import_roster_file(db, snapshots, apply=True) == {
                "created": 75, "updated": 0, "replayed": 0}
            original = await current()
            assert len(original) == 75
            assert await import_roster_file(db, snapshots, apply=True) == {
                "created": 0, "updated": 0, "replayed": 75}
            assert await current() == original
            # A stale second row must roll back a preceding valid update.
            with pytest.raises(ValueError, match="stale"):
                await import_roster_file(db, (
                    RosterSnapshot("TEAM000", "Changed", 2, ("NEW",)),
                    RosterSnapshot("TEAM074", "Old", 0, ("NEW",)),
                ), apply=True)
            assert await current() == original
            # Same revision with changed members also rolls back entire batch.
            with pytest.raises(ValueError, match="conflicts"):
                await import_roster_file(db, (
                    RosterSnapshot("TEAM000", "Changed", 2, ("NEW",)),
                    RosterSnapshot("TEAM074", "TEAM074", 1, ("NEW",)),
                ), apply=True)
            assert await current() == original
            deactivate = (RosterSnapshot("TEAM000", "TEAM000", 2, (), is_active=False),)
            assert await import_roster_file(db, deactivate) == {
                "created": 0, "updated": 1, "replayed": 0}
            assert await current() == original
            assert (await import_roster_file(db, deactivate, apply=True))["updated"] == 1
            active = await current()
            assert active[0][0] == original[0][0]  # durable workspace identity preserved
            assert active[0][-1] is False and active[0][-2] == 2
            assert active[1:] == original[1:]  # missing teams untouched
        finally:
            await db.dispose()

    asyncio.run(scenario())
