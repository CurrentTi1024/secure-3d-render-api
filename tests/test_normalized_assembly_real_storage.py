# ruff: noqa: E402
"""Explicit loopback MinIO and PG, no Render dependency."""
import asyncio
from uuid import uuid4

import pytest

pytest.importorskip("boto3")

from test_generation_queue_pg import prepare
from test_generation_real_storage import real_bucket, snapshot  # noqa: F401
from test_normalized_assembly_create_pg import staged
from test_normalized_assembly_pg import instance, scene, seed

from workshop_api.atomic_s3 import S3AtomicObjectStore, sdk_client
from workshop_api.db import AsyncDatabase
from workshop_api.generated_delivery import Blob, ObjectDigestConflict
from workshop_api.normalized_assembly import NormalizedAssembly

pytest_plugins = ("test_postgresql_expand",)


def test_assembly_real_storage_atomic_readback_and_no_overwrite(db_urls, real_bucket):  # noqa: F811
    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, team = (uuid4() for _ in range(4))
    seed(dsn, workspace, team, model, foreign, robot)
    admin, bucket, options = real_bucket

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        client = sdk_client(**options)
        gets, puts = [], []
        client.meta.events.register(
            "before-parameter-build.s3.GetObject",
            lambda params, **_: gets.append(params["Key"]),
        )
        client.meta.events.register(
            "before-parameter-build.s3.PutObject",
            lambda params, **_: puts.append((params["Key"], params.get("IfNoneMatch"))),
        )
        store = S3AtomicObjectStore(client, bucket=bucket)
        try:
            ident = uuid4()
            repo = NormalizedAssembly(db, bucket=bucket)
            result = await repo.create(
                workspace_id=workspace, actor_id="actor", assembly_id=ident, name="fixture",
                manifest=scene(instance("part", model)), store=store,
            )
            key = staged(dsn, ident)[-1]
            assert result.state == "saved"
            assert gets == [key] and puts == [(key, "*")]
            assert snapshot(admin, bucket) == {key: ("application/json", result.manifest_bytes)}
            with pytest.raises(ObjectDigestConflict):
                await store.create_or_same(
                    bucket=bucket, key=key, blob=Blob.of(b"different body", "application/json"),
                )
            assert gets == [key, key] and puts == [(key, "*"), (key, "*")]
            assert snapshot(admin, bucket) == {key: ("application/json", result.manifest_bytes)}
        finally:
            await store.aclose()
            await db.dispose()

    asyncio.run(run())
