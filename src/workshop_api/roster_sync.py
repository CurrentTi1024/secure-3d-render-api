"""One-shot ingestion of a reviewed official team roster.

Only an audited deployment operator can write. The canonical membership is
stored in the team row; its updated_at is the optimistic concurrency fence.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text

from .db import WorkbenchDatabase

_TEAM = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", re.ASCII)


def _printable(value, limit):
    return (
        isinstance(value, str)
        and 1 <= len(value) <= limit
        and value == value.strip()
        and value.isprintable()
    )


def _nt(value):
    return _printable(value, 128)


def _parse_expected_time(value):
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise ValueError("Invalid expectedUpdateTime; use an exact RFC3339 UTC timestamp.")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid expectedUpdateTime; use an exact RFC3339 UTC timestamp.") from None


@dataclass(frozen=True)
class RosterSnapshot:
    team_id: str
    team_name: str
    members: tuple[tuple[str, str | None], ...]
    expected_update_time: datetime | None = None

    def __post_init__(self):
        if (
            not isinstance(self.team_id, str)
            or not _TEAM.fullmatch(self.team_id)
            or self.team_id.lower() == "robot_library"
            or not isinstance(self.team_name, str)
            or not 1 <= len(self.team_name.strip()) <= 256
            or not self.team_name.isprintable()
            or not isinstance(self.members, tuple)
            or len(self.members) > 1000
            or not all(
                isinstance(item, tuple) and len(item) == 2 and _nt(item[0])
                and (item[1] is None or _printable(item[1], 256))
                for item in self.members
            )
            or len({nt.lower() for nt, _ in self.members}) != len(self.members)
            or (
                self.expected_update_time is not None
                and (
                    not isinstance(self.expected_update_time, datetime)
                    or self.expected_update_time.utcoffset() != timedelta(0)
                )
            )
        ):
            raise ValueError("Invalid authoritative team roster.")


@dataclass(frozen=True)
class RosterResult:
    team_id: str | None  # None for a dry-run planned insert or missing stale row.
    update_time: datetime | None
    status: str


def _roster_values(snapshot: RosterSnapshot):
    if not isinstance(snapshot, RosterSnapshot):
        raise ValueError("Expected a verified roster snapshot.")
    return {
        "team": snapshot.team_id,
        "name": snapshot.team_name.strip(),
        "members": [{"nt": nt.lower(), "username": username} for nt, username in sorted(snapshot.members, key=lambda item: item[0].lower())],
    }


async def _sync_verified_roster_in_tx(conn, snapshot: RosterSnapshot, *, dry_run=False,
                                      operator_nt=None):
    values = _roster_values(snapshot)
    if not dry_run and not _nt(operator_nt):
        raise ValueError("An explicit valid operator NT is required to apply a roster.")
    expected = snapshot.expected_update_time
    if not dry_run and expected is None:
        created = (
            (await conn.execute(
                text("""
                    WITH t AS (SELECT clock_timestamp() AS ts)
                    INSERT INTO workbench.team_workspaces
                        (team_id,team_name,members,created_at,updated_at,updated_by)
                    SELECT :team,:name,CAST(:members AS jsonb),ts,ts,:operator FROM t
                    ON CONFLICT (team_id) DO NOTHING RETURNING team_id,updated_at
                """),
                {**values, "members": json.dumps(values["members"]), "operator": operator_nt.lower()},
            )).mappings().one_or_none()
        )
        if created is not None:
            return RosterResult(created["team_id"], created["updated_at"], "created")

    sql = """SELECT team_id,team_name,members,updated_at
                FROM workbench.team_workspaces WHERE team_id=:team"""
    current = (
        (await conn.execute(
            text(sql if dry_run else sql + " FOR UPDATE"), {"team": snapshot.team_id}
        )).mappings().one_or_none()
    )
    if current is None:
        if expected is not None:
            return RosterResult(None, None, "stale")
        if not dry_run:
            raise RuntimeError("Roster changed during import.")
        return RosterResult(None, None, "created")

    # Legacy NT-only imports cannot erase a previously supplied display name.
    existing = sorted(current["members"], key=lambda member: member["nt"])
    names = {member["nt"]: member["username"] for member in existing}
    desired = [
        {"nt": member["nt"], "username": (
            member["username"] if member["username"] is not None else names.get(member["nt"])
        )}
        for member in values["members"]
    ]
    if current["team_name"] == values["name"] and existing == desired:
        return RosterResult(current["team_id"], current["updated_at"], "replayed")
    if expected is None:
        raise ValueError(
            "Existing roster differs; review its current updateTime and explicitly "
            "supply expectedUpdateTime before applying a change."
        )
    if expected != current["updated_at"]:
        return RosterResult(current["team_id"], current["updated_at"], "stale")
    if dry_run:
        return RosterResult(current["team_id"], current["updated_at"], "updated")
    new_time = await conn.scalar(
        text("""
            UPDATE workbench.team_workspaces
            SET team_name=:name,members=CAST(:members AS jsonb),
                updated_at=GREATEST(clock_timestamp(),updated_at+interval '1 microsecond'),
                updated_by=:operator
            WHERE team_id=:id AND updated_at=:expected
            RETURNING updated_at
        """),
        {
            "id": current["team_id"], "name": values["name"], "members": json.dumps(desired),
            "expected": expected, "operator": operator_nt.lower(),
        },
    )
    if new_time is None:
        raise RuntimeError("Roster changed during import.")
    return RosterResult(current["team_id"], new_time, "updated")


async def sync_verified_roster(db, snapshot: RosterSnapshot, *, operator_nt) -> RosterResult:
    """Apply one reviewed snapshot. No missing team is implicitly changed."""
    async with db.transaction() as conn:
        return await _sync_verified_roster_in_tx(conn, snapshot, operator_nt=operator_nt)


MAX_FILE_BYTES = 2 * 1024**2
MAX_FILE_TEAMS = 1000


def load_roster_file(path: Path, *, expected_count=None) -> tuple[RosterSnapshot, ...]:
    """Load reviewed UTF-8 JSON; accept old NT-only snapshots without old state fields."""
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
    modern = {"teamId", "teamName", "members"}
    legacy = {"teamId", "teamName", "revision", "memberNt", "isActive"}
    for entry in data:
        if not isinstance(entry, dict):
            raise ValueError("Invalid official roster row.")
        if set(entry) in (modern, modern | {"expectedUpdateTime"}):
            if not isinstance(entry["members"], list) or not all(
                isinstance(member, dict) and set(member) == {"nt", "username"}
                and _nt(member["nt"]) and _printable(member["username"], 256)
                for member in entry["members"]
            ):
                raise ValueError("Invalid structured roster member; NT and username are required.")
            members = tuple((member["nt"], member["username"]) for member in entry["members"])
            expected = (
                _parse_expected_time(entry["expectedUpdateTime"])
                if "expectedUpdateTime" in entry else None
            )
        elif set(entry) == legacy:
            if (entry["isActive"] is not True or type(entry["revision"]) is not int
                    or not 0 <= entry["revision"] < 2**63
                    or not isinstance(entry["memberNt"], list)):
                raise ValueError("Invalid legacy roster row; inactive teams must be reconciled.")
            members = tuple((nt, None) for nt in entry["memberNt"])
            expected = None  # Legacy revisions cannot authorize replacement.
        else:
            raise ValueError("Invalid official roster row.")
        snapshots.append(RosterSnapshot(
            team_id=entry["teamId"], team_name=entry["teamName"],
            members=members, expected_update_time=expected,
        ))
    if len({item.team_id for item in snapshots}) != len(snapshots):
        raise ValueError("Official roster contains duplicate teams.")
    return tuple(snapshots)


async def import_roster_file(db, snapshots: tuple[RosterSnapshot, ...], *,
                             apply=False, operator_nt=None):
    """Dry-run by default; stale or conflicting rows abort the entire apply."""
    if (not isinstance(snapshots, tuple) or not 1 <= len(snapshots) <= MAX_FILE_TEAMS
            or not all(isinstance(item, RosterSnapshot) for item in snapshots)
            or len({item.team_id for item in snapshots}) != len(snapshots)):
        raise ValueError("Invalid official roster snapshot collection.")
    if (apply or operator_nt is not None) and not _nt(operator_nt):
        raise ValueError("An explicit valid operator NT is required to apply a roster.")
    counts = {"created": 0, "updated": 0, "replayed": 0}
    async with db.transaction() as conn:
        # Stable lock ordering and all-or-nothing apply. No implicit removal.
        for item in sorted(snapshots, key=lambda snapshot: snapshot.team_id):
            result = await _sync_verified_roster_in_tx(
                conn, item, dry_run=not apply, operator_nt=operator_nt,
            )
            if result.status == "stale":
                raise ValueError("Roster updateTime is stale; entire import not applied.")
            counts[result.status] += 1
    return counts


async def run_sync(*, file=None, apply=False, expected_count=None, operator_nt=None):
    """Deployment-owned, single-shot roster ingestion; no HTTP route or scheduler."""
    snapshots = load_roster_file(file, expected_count=expected_count) if file else None
    operator = operator_nt if operator_nt is not None else os.getenv("WORKBENCH_ROSTER_OPERATOR_NT")
    # Live adapter mode historically applies once; never allow unaudited writes.
    if (apply or snapshots is None) and not _nt(operator):
        raise ValueError("Set --operator-nt or WORKBENCH_ROSTER_OPERATOR_NT for roster writes.")
    if snapshots is None:
        adapter = os.getenv("WORKSHOP_ROSTER_FACTORY", "").strip()
        if adapter.count(":") != 1:
            raise RuntimeError("Use --file or configure an official WORKSHOP_ROSTER_FACTORY module:factory.")
        module, name = adapter.split(":")
        fetch = getattr(importlib.import_module(module), name)()
        if not callable(fetch):
            raise RuntimeError("Roster factory must return an async snapshot fetcher.")
    db = WorkbenchDatabase(
        os.environ["DATABASE_URL"],
        ca_file=os.getenv("PG_CA_FILE") or None,
        allow_compose_local=os.getenv("WORKSHOP_COMPOSE_LOCAL_STORAGE") == "1",
    )
    try:
        await db.check_schema()
        if snapshots is not None:
            counts = await import_roster_file(db, snapshots, apply=apply, operator_nt=operator)
            print("Roster import applied:" if apply else "Roster import dry-run:", counts)
            return
        async with asyncio.timeout(120):
            snapshots = await fetch()
        if not isinstance(snapshots, (list, tuple)):
            raise RuntimeError("Official roster adapter returned invalid snapshot collection.")
        counts = await import_roster_file(db, tuple(snapshots), apply=True, operator_nt=operator)
        print("Roster synchronization:", counts)
    finally:
        await db.dispose()


def main():
    parser = argparse.ArgumentParser(description="Trusted official team roster sync (one shot)")
    parser.add_argument("--file", type=Path, help="Reviewed official UTF-8 JSON roster export.")
    parser.add_argument("--apply", action="store_true", help="Commit file import (default: dry run).")
    parser.add_argument("--expect-count", type=int, help="Require exact number of exported teams.")
    parser.add_argument("--operator-nt", help="Actual authorized operator NT for audit on writes.")
    args = parser.parse_args()
    if ((args.apply or args.expect_count is not None) and args.file is None
            or args.expect_count is not None and not 1 <= args.expect_count <= MAX_FILE_TEAMS):
        parser.error("--apply and a valid --expect-count require --file")
    asyncio.run(run_sync(file=args.file, apply=args.apply, expected_count=args.expect_count,
                         operator_nt=args.operator_nt))


if __name__ == "__main__":
    main()
