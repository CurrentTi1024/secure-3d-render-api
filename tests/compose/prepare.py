"""One-shot bootstrap ONLY for the dedicated local Compose volume and bucket."""

import asyncio
import os
import subprocess
import sys

import botocore.exceptions
from sqlalchemy import text
from sqlalchemy.engine import make_url

from workshop_api.db import WorkbenchDatabase
from workshop_api.object_store import S3Limits, sdk_client
from workshop_api.preflight import assert_legacy_cutover
from workshop_api.roster_sync import RosterSnapshot, sync_verified_roster


def local_config():
    url = make_url(os.environ["DATABASE_URL"])
    if (
        os.getenv("WORKSHOP_COMPOSE_LOCAL_STORAGE") != "1"
        or url.host != "postgres"
        or url.port not in (None, 5432)
        or url.database != "robotic-3d-workbench"
        or url.username != "workshop"
        or os.getenv("MINIO_ENDPOINT_URL") != "http://minio:9000"
        or os.getenv("MINIO_BUCKET") != "workshop-local"
    ):
        raise RuntimeError("Local bootstrap refused a non-disposable storage target.")
    if not url.password or len(url.password) < 16 or "REPLACE" in url.password:
        raise RuntimeError("Set a fresh local PG password.")
    if any(
        not os.getenv(name) or "REPLACE" in os.environ[name]
        for name in ("MINIO_ACCESS_KEY", "MINIO_SECRET_KEY", "WORKSHOP_INTERNAL_API_KEY")
    ):
        raise RuntimeError("Set fresh local MinIO credentials and private Render token.")
    if os.getenv("WORKSHOP_FIXTURE_MODE") == "1":
        from workshop_fixture_identity import factory

        factory()
    return url


async def ensure_bucket():
    client = sdk_client(
        endpoint=os.environ["MINIO_ENDPOINT_URL"],
        access_key=os.environ["MINIO_ACCESS_KEY"],
        secret_key=os.environ["MINIO_SECRET_KEY"],
        region=os.getenv("MINIO_REGION", "us-east-1"),
        limits=S3Limits(slots=1, read_seconds=3),
        allow_compose_local=True,
    )
    bucket = os.environ["MINIO_BUCKET"]
    try:
        for attempt in range(30):
            try:
                try:
                    await asyncio.to_thread(client.head_bucket, Bucket=bucket)
                except botocore.exceptions.ClientError as exc:
                    code = str(exc.response.get("Error", {}).get("Code"))
                    if code not in {"404", "NoSuchBucket", "NotFound"}:
                        raise
                    await asyncio.to_thread(client.create_bucket, Bucket=bucket)
                await asyncio.to_thread(client.head_bucket, Bucket=bucket)
                return
            except botocore.exceptions.EndpointConnectionError:
                if attempt == 29:
                    raise RuntimeError("Local MinIO unavailable.") from None
                await asyncio.sleep(2)
            except botocore.exceptions.ClientError as exc:
                if (
                    str(exc.response.get("Error", {}).get("Code"))
                    not in {"503", "ServiceUnavailable"}
                    or attempt == 29
                ):
                    raise
                await asyncio.sleep(2)
    finally:
        client.close()


async def seed():
    db = WorkbenchDatabase(os.environ["DATABASE_URL"], allow_compose_local=True)
    try:
        await db.check_schema()
        await assert_legacy_cutover(db)
        async with db.transaction() as conn:
            # Only a fresh, isolated DB can select protocol. Existing jobs keep config;
            # any mismatch fails closed instead of mutating queued/running attempts.
            await conn.execute(
                text(
                    "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE"
                )
            )
            count = await conn.scalar(text("SELECT count(*) FROM workbench.generation_jobs"))
            for scope, key in (
                ("image_video", "IMAGE_CAD_PROTOCOL"),
                ("text", "TEXT_CAD_PROTOCOL"),
            ):
                protocol = os.getenv(key, "callback_v24")
                if protocol != "callback_v24":
                    raise RuntimeError("New Compose installs use V2.4 callback protocol.")
                current = await conn.scalar(
                    text(
                        "SELECT provider_protocol FROM workbench.job_runtime_config WHERE scope=:scope FOR UPDATE"
                    ),
                    {"scope": scope},
                )
                if current != protocol:
                    if count:
                        raise RuntimeError(
                            "Local protocol mismatch: use reviewed runbook; existing jobs are not rewritten."
                        )
                    await conn.execute(
                        text(
                            "UPDATE workbench.job_runtime_config SET provider_protocol=:protocol WHERE scope=:scope"
                        ),
                        {"protocol": protocol, "scope": scope},
                    )
            # Synthetic fixture only: tune isolated empty DB for deterministic smoke tests.
            # Never perform this shortcut in external storage/company mode.
            if not count and os.getenv("WORKSHOP_FIXTURE_MODE") == "1":
                await conn.execute(text("INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES('local-fixture-admin','admin',1,'fixture') ON CONFLICT(nt) DO NOTHING"))
                await conn.execute(
                    text(
                        "UPDATE workbench.job_runtime_config SET poll_seconds=1, rate_paused_until=NULL, window_seconds=1, max_starts=4 WHERE revision=0"
                    )
                )
        if os.getenv("WORKSHOP_FIXTURE_MODE") == "1":
            await sync_verified_roster(
                db,
                RosterSnapshot(
                    "local-fixture-team", "Synthetic fixture team", (("local-fixture-member",None),)
                ),operator_nt="fixture",
            )
        await ensure_bucket()
    finally:
        await db.dispose()


if __name__ == "__main__":
    local_config()
    env = dict(os.environ, WORKSHOP_MIGRATION_DATABASE_URL=os.environ["DATABASE_URL"])
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
    asyncio.run(seed())
    print("Local Compose migration, protocol and private bucket ready.")
