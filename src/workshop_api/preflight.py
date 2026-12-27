"""Read-only legacy cutover inventory and deployment-owned reconciliation gate."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
from datetime import datetime
from pathlib import Path
from stat import S_ISREG

from sqlalchemy import text

from .db import V23_REVISION, V23_SCHEMA_TABLES, V23Database

# Historical public tables created by the preserved phase-one migration.
PHASE_ONE_TABLES = (
    "team_workspaces",
    "generation_jobs",
    "job_execution_logs",
    "assets",
    "asset_write_ops",
    "common_configs",
    "robot_library_assets",
    "job_runtime_config",
)
CHECKS = frozenset(
    {
        "officialTeamAndActorMapping",
        "objectChecksumsAndOwnership",
        "activeJobsAndReviewState",
        "assemblyPinnedReferences",
        "softDeletesAndVisibility",
        "rollbackRehearsed",
        "legacyWritersStopped",
    }
)
MAX_REPORT_BYTES = 65_536


async def legacy_inventory(db):
    """Report only relation presence and counts, not private legacy record contents."""
    async with db.transaction() as c:
        # Count source and target in a consistent snapshot. Do not lock out writers
        # or imply that the inventory proves equivalent record contents.
        await c.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        version = sorted(
            (await c.scalars(text("SELECT version_num FROM public.alembic_version"))).all()
        )
        # The migration-owned SECURITY DEFINER function exposes counts only.
        # Runtime principals do not need SELECT on any historical public table.
        source = await c.scalar(text("SELECT workbench.legacy_source_counts()"))
        if (
            type(source) is not dict
            or set(source)
            != {
                "legacyProjectCount",
                "legacyPhaseOnePresent",
                "legacyPhaseOneCounts",
                "legacyPhaseOneRuntimeBootstrapOnly",
            }
            or type(source["legacyProjectCount"]) is not int
            or source["legacyProjectCount"] < 0
            or type(source["legacyPhaseOnePresent"]) is not bool
            or type(source["legacyPhaseOneRuntimeBootstrapOnly"]) is not bool
            or not _valid_count_map(source["legacyPhaseOneCounts"], PHASE_ONE_TABLES)
        ):
            raise RuntimeError("Historical inventory guard is incompatible.")
        domains = {
            table: await c.scalar(text(f"SELECT count(*) FROM workbench.{table}"))
            for table in sorted(V23_SCHEMA_TABLES - {"surface_cut_intents", "prompt_check_conversations"})
        }
        return {
            "migrationHeads": version,
            **source,
            "normalizedCounts": domains,
        }


def _requires_evidence(inventory):
    counts = inventory["legacyPhaseOneCounts"]
    return (
        inventory["legacyProjectCount"] > 0
        or any(count for table, count in counts.items() if table != "job_runtime_config")
        or (
            counts["job_runtime_config"] > 0
            and not inventory["legacyPhaseOneRuntimeBootstrapOnly"]
        )
    )


def _unique_pairs(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate evidence field.")
        data[key] = value
    return data


def _invalid_constant(_):
    raise ValueError("Non-finite evidence number.")


def _load_report(path, digest):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid evidence digest.")
    if not isinstance(path, (str, os.PathLike)) or not str(path):
        raise ValueError("Missing evidence report.")
    file = Path(path)
    # Only a deployment-configured, regular report file is read, never a URL,
    # request value or unbounded FIFO/device. A mounted ConfigMap symlink is OK.
    if not S_ISREG(file.stat().st_mode):
        raise ValueError("Invalid evidence report file.")
    with file.open("rb") as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if not 0 < len(raw) <= MAX_REPORT_BYTES or not hmac.compare_digest(
        hashlib.sha256(raw).hexdigest(), digest
    ):
        raise ValueError("Evidence digest mismatch.")
    return json.loads(
        raw.decode("utf-8", errors="strict"),
        object_pairs_hook=_unique_pairs,
        parse_constant=_invalid_constant,
    )


def _valid_count_map(value, keys):
    return (
        type(value) is dict
        and set(value) == set(keys)
        and all(type(count) is int and count >= 0 for count in value.values())
    )


def _validate_report(report, current, *, strict_target):
    if type(report) is not dict or set(report) != {
        "schemaVersion",
        "decision",
        "reviewedBy",
        "reviewedAt",
        "inventory",
        "checks",
    }:
        raise ValueError("Malformed evidence report.")
    if type(report["schemaVersion"]) is not int or report["schemaVersion"] != 1:
        raise ValueError("Unknown evidence schema.")
    if report["decision"] != "approved":
        raise ValueError("Reconciliation not approved.")
    actor = report["reviewedBy"]
    if (
        not isinstance(actor, str)
        or not 1 <= len(actor.strip()) <= 200
        or any(ord(ch) < 32 for ch in actor)
    ):
        raise ValueError("Review actor required.")
    reviewed = report["reviewedAt"]
    if not isinstance(reviewed, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z",
        reviewed,
    ):
        raise ValueError("Review date required.")
    datetime.fromisoformat(reviewed.replace("Z", "+00:00"))
    checks = report["checks"]
    if (
        type(checks) is not dict
        or set(checks) != CHECKS
        or any(value is not True for value in checks.values())
    ):
        raise ValueError("Required reconciliation checks missing.")
    recorded = report["inventory"]
    if type(recorded) is not dict or set(recorded) != set(current):
        raise ValueError("Evidence inventory incomplete.")
    if (
        recorded["migrationHeads"] != [V23_REVISION]
        or type(recorded["legacyProjectCount"]) is not int
        or recorded["legacyProjectCount"] < 0
        or type(recorded["legacyPhaseOnePresent"]) is not bool
        or type(recorded["legacyPhaseOneRuntimeBootstrapOnly"]) is not bool
        or not _valid_count_map(recorded["legacyPhaseOneCounts"], PHASE_ONE_TABLES)
        or not _valid_count_map(
            recorded["normalizedCounts"], V23_SCHEMA_TABLES - {"surface_cut_intents", "prompt_check_conversations"}
        )
    ):
        raise ValueError("Invalid evidence counts.")
    # Legacy writes must be stopped and revoked before cutover. Counts alone
    # cannot prove unchanged contents; report attests this separately.
    for key in current:
        if key != "normalizedCounts" and recorded[key] != current[key]:
            raise ValueError("Legacy source changed since reconciliation.")
    if strict_target:
        if recorded["normalizedCounts"] != current["normalizedCounts"]:
            raise ValueError("Target counts changed since reconciliation.")
    elif any(
        current["normalizedCounts"][key] < value
        for key, value in recorded["normalizedCounts"].items()
    ):
        # Runtime permits normal additions after approval, but not disappearance
        # below the approved baseline. V2.3 uses retained rows and soft deletes.
        raise ValueError("Target counts fell below the approved baseline.")


async def assert_legacy_cutover(db, evidence=None, *, report_path=None, strict_target=False):
    """Fail closed for legacy business data without a corresponding approved report.

    The digest pins operator-reviewed report bytes; it is not by itself a
    reconciliation proof. Read-only counts validate report scope and drift, not
    record equivalence. Deployment owners must perform and approve the checks.
    CLI strict_target=True verifies exact target baseline before enabling traffic.
    Runtime allows normal target additions, but requires the same legacy counts.
    """
    current = await legacy_inventory(db)
    # A configured report remains binding even if all historical rows have
    # disappeared. Otherwise deletion of a previously nonempty source could
    # accidentally turn the gate into the empty-database bypass.
    if not _requires_evidence(current) and not evidence and not report_path:
        return
    try:
        report = await asyncio.to_thread(_load_report, report_path, evidence)
        _validate_report(report, current, strict_target=strict_target)
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        # Never print private record values, report contents, path or credentials.
        raise RuntimeError(
            "Legacy business data exists. Verified deployment-owned migration evidence "
            "is required; missing, invalid or drifted reconciliation blocks V2.3 traffic."
        ) from None


async def _main():
    db = V23Database(
        os.environ["DATABASE_URL"],
        ca_file=os.getenv("PG_CA_FILE") or None,
        allow_compose_local=os.getenv("WORKSHOP_COMPOSE_LOCAL_STORAGE") == "1",
    )
    try:
        await db.check_schema()
        print(json.dumps(await legacy_inventory(db), indent=2))
        await assert_legacy_cutover(
            db,
            os.getenv("WORKSHOP_LEGACY_CUTOVER_EVIDENCE"),
            report_path=os.getenv("WORKSHOP_LEGACY_CUTOVER_REPORT"),
            strict_target=True,
        )
    finally:
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
