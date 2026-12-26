"""Trusted website roster ingestion for normalized Workshop workspaces.

Never infer membership from browser parameters. A deployment-owned adapter must
provide authoritative, monotonically revised snapshots from the official site.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from .db import V23Database

_TEAM = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _nt(value):
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 128
        and value == value.strip()
        and all(ch.isprintable() for ch in value)
    )


@dataclass(frozen=True)
class RosterSnapshot:
    team_id: str
    team_name: str
    revision: int
    member_nt: tuple[str, ...]
    is_active: bool = True

    def __post_init__(self):
        if (
            not isinstance(self.team_id, str)
            or not _TEAM.fullmatch(self.team_id)
            or self.team_id.lower() == "robot_library"
            or not isinstance(self.team_name, str)
            or not 1 <= len(self.team_name.strip()) <= 256
            or any(not ch.isprintable() for ch in self.team_name)
            or type(self.revision) is not int
            or not 0 <= self.revision < 2**63
            or type(self.is_active) is not bool
            or not isinstance(self.member_nt, tuple)
            or len(self.member_nt) > 1000
            or not all(_nt(nt) for nt in self.member_nt)
            or len(set(self.member_nt)) != len(self.member_nt)
        ):
            raise ValueError("Invalid authoritative team roster.")


@dataclass(frozen=True)
class RosterResult:
    workspace_id: UUID | None  # None only for a dry-run planned insert.
    revision: int
    status: str


def _roster_values(snapshot: RosterSnapshot):
    if not isinstance(snapshot, RosterSnapshot):
        raise ValueError("Expected a verified roster snapshot.")
    return {
        "team": snapshot.team_id,
        "name": snapshot.team_name.strip(),
        "revision": snapshot.revision,
        "members": sorted(snapshot.member_nt),
        "active": snapshot.is_active,
    }


async def _sync_verified_roster_in_tx(conn, snapshot: RosterSnapshot, *, dry_run=False):
    values = _roster_values(snapshot)
    if not dry_run:
        created = await conn.scalar(
            text("""
                INSERT INTO workshop.team_workspaces
                    (official_team_id,team_name,member_nt,roster_revision,is_active)
                VALUES (:team,:name,CAST(:members AS text[]),:revision,:active)
                ON CONFLICT (official_team_id) DO NOTHING RETURNING id
            """),
            values,
        )
        if created is not None:
            return RosterResult(created, snapshot.revision, "created")
    sql = """SELECT id, team_name, member_nt, roster_revision, is_active
                FROM workshop.team_workspaces WHERE official_team_id=:team"""
    current = (
        (await conn.execute(
            text(sql if dry_run else sql + " FOR UPDATE"), {"team": snapshot.team_id}
        )).mappings().one_or_none()
    )
    if current is None:
        if not dry_run:
            raise RuntimeError("Roster changed during import.")
        return RosterResult(None, snapshot.revision, "created")
    if snapshot.revision < current["roster_revision"]:
        return RosterResult(current["id"], current["roster_revision"], "stale")
    if snapshot.revision == current["roster_revision"]:
        if (
            current["team_name"] != values["name"]
            or sorted(current["member_nt"]) != values["members"]
            or current["is_active"] != snapshot.is_active
        ):
            raise ValueError("The official roster revision conflicts with its accepted contents.")
        return RosterResult(current["id"], snapshot.revision, "replayed")
    if not dry_run:
        await conn.execute(
            text("""
                UPDATE workshop.team_workspaces
                SET team_name=:name, member_nt=CAST(:members AS text[]), roster_revision=:revision,
                    is_active=:active, roster_updated_at=clock_timestamp()
                WHERE id=:id AND roster_revision<:revision
            """),
            {**values, "id": current["id"]},
        )
    return RosterResult(current["id"], snapshot.revision, "updated")


async def sync_verified_roster(db, snapshot: RosterSnapshot) -> RosterResult:
    """Monotonic sync of one separately verified official snapshot.

    Absence from a partial import never disables a workspace; explicit inactive only.
    """
    async with db.transaction() as conn:
        return await _sync_verified_roster_in_tx(conn, snapshot)


MAX_FILE_BYTES = 2 * 1024**2
MAX_FILE_TEAMS = 1000


def load_roster_file(path: Path, *, expected_count=None) -> tuple[RosterSnapshot, ...]:
    """Load only a deployment operator's reviewed official export; reject malformed data."""
    def unique_pairs(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate roster field.")
            value[key] = item
        return value

    def bad_constant(_):
        raise ValueError("Invalid roster number.")

    with path.open("rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("Roster export exceeds the allowed size.")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs,
                          parse_constant=bad_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("Invalid official roster JSON.") from exc
    if (not isinstance(data, list) or not 1 <= len(data) <= MAX_FILE_TEAMS
            or (expected_count is not None and len(data) != expected_count)):
        raise ValueError("Unexpected official roster team count.")
    snapshots = []
    for entry in data:
        if (not isinstance(entry, dict)
                or set(entry) != {"teamId", "teamName", "revision", "memberNt", "isActive"}
                or not isinstance(entry["memberNt"], list)):
            raise ValueError("Invalid official roster row.")
        snapshots.append(RosterSnapshot(
            team_id=entry["teamId"], team_name=entry["teamName"], revision=entry["revision"],
            member_nt=tuple(entry["memberNt"]), is_active=entry["isActive"],
        ))
    if len({item.team_id for item in snapshots}) != len(snapshots):
        raise ValueError("Official roster contains duplicate teams.")
    return tuple(snapshots)


async def import_roster_file(db, snapshots: tuple[RosterSnapshot, ...], *, apply=False):
    """Dry-run by default. A stale or conflicting row aborts the complete apply."""
    if (not isinstance(snapshots, tuple) or not 1 <= len(snapshots) <= MAX_FILE_TEAMS
            or not all(isinstance(item, RosterSnapshot) for item in snapshots)
            or len({item.team_id for item in snapshots}) != len(snapshots)):
        raise ValueError("Invalid official roster snapshot collection.")
    counts = {"created": 0, "updated": 0, "replayed": 0}
    async with db.transaction() as conn:
        # Sort lock order without inferring deactivation of absent teams. Dry-run
        # makes no writes; apply revalidates each row inside one transaction.
        for item in sorted(snapshots, key=lambda snapshot: snapshot.team_id):
            result = await _sync_verified_roster_in_tx(conn, item, dry_run=not apply)
            if result.status == "stale":
                raise ValueError("Official roster revision is stale; entire import not applied.")
            counts[result.status] += 1
    return counts


async def audit_official_admin_observation(session, nt: str, is_admin: bool, *, observed_at):
    """Return effective Admin and its active grant ID, never independent authority.

    observed_at is the database clock at the start of external verification.
    Serializing results by actor makes later observations authoritative even
    if earlier network calls finish later. Historic grant/revoke timestamps
    remain actual transition times; the watermark is independent.
    """
    if not _nt(nt) or type(is_admin) is not bool or observed_at is None:
        raise ValueError("Invalid authoritative role observation.")
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('workshop-role:' || :nt, 0))"),
        {"nt": nt},
    )
    latest = (
        (
            await session.execute(
                text("""SELECT id,granted_at,revoked_at,observed_at FROM workshop.workspace_role_grants
                WHERE nt=:nt AND role='admin'
                ORDER BY observed_at DESC,id DESC LIMIT 1 FOR UPDATE"""),
                {"nt": nt},
            )
        )
        .mappings()
        .one_or_none()
    )
    if latest is not None and observed_at <= latest["observed_at"]:
        # Out-of-order confirmations of the SAME uninterrupted, already-issued
        # grant are safe. Do not advance/regress the watermark. Never let an
        # older response borrow a grant created after its verification started
        # (including after revoke/regrant), nor authorize timestamp equality.
        if (
            is_admin
            and latest["revoked_at"] is None
            and latest["granted_at"] < observed_at < latest["observed_at"]
        ):
            return True, latest["id"]
        return False, None
    active = await session.scalar(
        text("""SELECT id FROM workshop.workspace_role_grants
            WHERE nt=:nt AND role='admin' AND revoked_at IS NULL FOR UPDATE"""),
        {"nt": nt},
    )
    values = {"nt": nt, "observed": observed_at}
    if is_admin:
        if active is None:
            active = await session.scalar(
                text("""INSERT INTO workshop.workspace_role_grants
                    (nt,role,granted_by,observed_at)
                    VALUES (:nt,'admin','official-identity-adapter',:observed)
                    RETURNING id"""),
                values,
            )
        else:
            await session.execute(
                text(
                    "UPDATE workshop.workspace_role_grants SET observed_at=:observed WHERE id=:id"
                ),
                {**values, "id": active},
            )
        return True, active
    if active is not None:
        await session.execute(
            text("""UPDATE workshop.workspace_role_grants
                SET revoked_by='official-identity-adapter',revoked_at=clock_timestamp(),
                    observed_at=:observed WHERE id=:id"""),
            {**values, "id": active},
        )
    elif latest is not None:
        await session.execute(
            text(
                "UPDATE workshop.workspace_role_grants SET observed_at=:observed WHERE id=:id"
            ),
            {**values, "id": latest["id"]},
        )
    else:
        # A never-admin identity still needs one bounded negative watermark.
        # This explicit, already-revoked observation is NOT an actual grant.
        await session.execute(
            text("""WITH t AS (SELECT clock_timestamp() AS now)
                INSERT INTO workshop.workspace_role_grants
                (nt,role,granted_by,granted_at,revoked_by,revoked_at,observed_at)
                SELECT :nt,'admin','official-identity-deny-observation',t.now,
                    'official-identity-deny-observation',t.now,:observed FROM t"""),
            values,
        )
    return False, None


async def run_sync(*, file=None, apply=False, expected_count=None):
    """Deployment-owned, single-shot roster ingestion, never a public HTTP route."""
    snapshots = load_roster_file(file, expected_count=expected_count) if file else None
    if snapshots is None:
        adapter = os.getenv("WORKSHOP_ROSTER_FACTORY", "").strip()
        if adapter.count(":") != 1:
            raise RuntimeError("Use --file or configure an official WORKSHOP_ROSTER_FACTORY module:factory.")
        module, name = adapter.split(":")
        fetch = getattr(importlib.import_module(module), name)()
        if not callable(fetch):
            raise RuntimeError("Roster factory must return an async snapshot fetcher.")
    db = V23Database(
        os.environ["DATABASE_URL"],
        ca_file=os.getenv("PG_CA_FILE") or None,
        allow_compose_local=os.getenv("WORKSHOP_COMPOSE_LOCAL_STORAGE") == "1",
    )
    try:
        await db.check_schema()
        if snapshots is not None:
            counts = await import_roster_file(db, snapshots, apply=apply)
            print("Roster import applied:" if apply else "Roster import dry-run:", counts)
            return
        async with asyncio.timeout(120):
            snapshots = await fetch()
        if not isinstance(snapshots, (list, tuple)) or len(snapshots) > 10000:
            raise RuntimeError("Official roster adapter returned invalid snapshot collection.")
        if not all(isinstance(item, RosterSnapshot) for item in snapshots):
            raise RuntimeError("Invalid official roster snapshot type.")
        if len({item.team_id for item in snapshots}) != len(snapshots):
            raise RuntimeError("Official roster response contains duplicate teams.")
        results = [await sync_verified_roster(db, item) for item in snapshots]
        counts = {
            state: sum(r.status == state for r in results)
            for state in ("created", "updated", "replayed", "stale")
        }
        print("Roster synchronization:", counts)
    finally:
        await db.dispose()


def main():
    parser = argparse.ArgumentParser(description="Trusted official team roster sync (one shot)")
    parser.add_argument("--file", type=Path, help="Reviewed official UTF-8 JSON roster export.")
    parser.add_argument("--apply", action="store_true", help="Commit file import (default: dry run).")
    parser.add_argument("--expect-count", type=int, help="Require exact number of exported teams.")
    args = parser.parse_args()
    if ((args.apply or args.expect_count is not None) and args.file is None
            or args.expect_count is not None and not 1 <= args.expect_count <= MAX_FILE_TEAMS):
        parser.error("--apply and a valid --expect-count require --file")
    asyncio.run(run_sync(file=args.file, apply=args.apply, expected_count=args.expect_count))


if __name__ == "__main__":
    main()
