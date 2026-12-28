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


async def seed_database(db, *, fixture):
    """Initialize only the current schema; v2.4 protocol is no longer stored per row."""
    await db.check_schema()
    await assert_legacy_cutover(db)
    await db.probe_ready({
        "image_video": os.getenv("IMAGE_CAD_PROTOCOL", "callback_v24"),
        "text": os.getenv("TEXT_CAD_PROTOCOL", "callback_v24"),
    })
    if not fixture:
        return
    # Synthetic fixture only. Existing runtime limits and policy are never reset.
    async with db.transaction() as conn:
        await conn.execute(text(
            "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE"
        ))
        if not await conn.scalar(text("SELECT count(*) FROM workbench.generation_jobs")):
            await conn.execute(text(
                "INSERT INTO workbench.user_roles(nt,role,priority,updated_by) "
                "VALUES('local-fixture-admin','admin',1,'fixture') ON CONFLICT(nt) DO NOTHING"
            ))
    await sync_verified_roster(
        db,
        RosterSnapshot(
            "local-fixture-team", "Synthetic fixture team", (("local-fixture-member",None),)
        ), operator_nt="fixture",
    )


async def seed():
    db = WorkbenchDatabase(os.environ["DATABASE_URL"], allow_compose_local=True)
    try:
        await seed_database(db, fixture=os.getenv("WORKSHOP_FIXTURE_MODE") == "1")
        await ensure_bucket()
    finally:
        await db.dispose()


if __name__ == "__main__":
    local_config()
    env = dict(os.environ, WORKSHOP_MIGRATION_DATABASE_URL=os.environ["DATABASE_URL"])
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
    asyncio.run(seed())
    print("Local Compose migration, protocol and private bucket ready.")
