"""Read-only release preflight for an existing legacy projects deployment."""

from __future__ import annotations

import asyncio
import json
import os
import re

from sqlalchemy import text

from .db import V23Database


async def legacy_inventory(db):
    """Only report schema version, legacy count, normalized table counts; no contents."""
    async with db.transaction() as c:
        version = (
            await c.scalars(text("SELECT version_num FROM public.alembic_version"))
        ).all()
        old = await c.scalar(text("SELECT count(*) FROM public.projects"))
        domains = {}
        for table in (
            "team_workspaces",
            "generation_jobs",
            "job_execute_log",
            "assets",
            "robot_library_assets",
        ):
            # Names are closed constants, not request input.
            domains[table] = await c.scalar(text(f"SELECT count(*) FROM workshop.{table}"))
        return {
            "migrationHeads": version,
            "legacyProjectCount": old,
            "normalizedCounts": domains,
        }


async def assert_legacy_cutover(db, evidence=None):
    """Block traffic against a non-empty legacy source without operator attestation.

    An evidence SHA is an explicit deployment-owned record, not proof by itself.
    The operator must verify old→new identity, objects, active assets, soft-delete,
    assembly references and rollback before configuring the evidence digest.
    """
    async with db.transaction() as c:
        nonempty = await c.scalar(text("SELECT EXISTS(SELECT 1 FROM public.projects)"))
    if nonempty and (
        not isinstance(evidence, str) or not re.fullmatch(r"[a-f0-9]{64}", evidence)
    ):
        raise RuntimeError(
            "Legacy projects exist. Verify and attest the controlled migration before V2.3 traffic."
        )


async def _main():
    db = V23Database(os.environ["DATABASE_URL"], ca_file=os.getenv("PG_CA_FILE") or None)
    try:
        await db.check_schema()
        print(json.dumps(await legacy_inventory(db), indent=2))
        await assert_legacy_cutover(db, os.getenv("WORKSHOP_LEGACY_CUTOVER_EVIDENCE"))
    finally:
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
