# ruff: noqa: E402
"""Real PG and real loopback MinIO through the staged HTTP preview endpoint."""
import asyncio
import hashlib
import io
import json
from uuid import uuid4

import httpx
import pytest

pytest.importorskip("boto3")

from fastapi import FastAPI
from test_generated_delivery import glb, image
from test_generation_queue_pg import change, due, prepare, submit
from test_generation_real_storage import real_bucket  # noqa: F401 (pytest fixture)
from test_generation_worker_pg import Provider, database

from workshop_api.atomic_s3 import S3AtomicObjectStore, sdk_client
from workshop_api.generated_delivery import VIEWS, Limits, publish_prepared
from workshop_api.generated_delivery import prepare as validate_delivery
from workshop_api.generated_preview import S3PreviewReader
from workshop_api.generation_queue import GenerationQueue
from workshop_api.generation_worker import (
    DeliveryPlan,
    GenerationWorker,
    TerminalOutcome,
    VerifiedTerminal,
)
from workshop_api.routes.generation_preview import generation_preview_router

pytest_plugins = ("test_postgresql_expand",)


def test_six_preview_binary_real_pg_real_minio(db_urls, real_bucket):  # noqa: F811
    dsn, url, workspace = prepare(db_urls)
    other = uuid4()
    change(dsn, "INSERT INTO team_workspaces VALUES (%s, 'event', 'other', now())", other)
    admin, bucket, options = real_bucket
    images = {
        view: image(color=color, format_="PNG" if index % 2 == 0 else "JPEG")
        for index, (view, color) in enumerate(zip(
            VIEWS, ("red", "blue", "green", "yellow", "purple", "orange"), strict=True,
        ))
    }

    async def exercise():
        db, storage_client, preview_client = database(url), sdk_client(**options), sdk_client(**options)
        reader = S3PreviewReader(preview_client, bucket=bucket)
        writer = S3AtomicObjectStore(storage_client, bucket=bucket)
        gets = []
        preview_client.meta.events.register(
            "before-parameter-build.s3.GetObject",
            lambda params, **_: gets.append((params["Bucket"], params["Key"])),
        )
        queue, provider = GenerationQueue(db), Provider()
        current = workspace
        app = FastAPI()

        async def scope():
            return current

        app.include_router(generation_preview_router(db, scope, reader))
        endpoint = "/api/generation/v1/preview"

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as web:
                class Collector:
                    async def inspect(self, claim):
                        return DeliveryPlan("synthetic machine", "glb")

                    async def collect(self, claim, asset):
                        validated = validate_delivery(
                            "glb", io.BytesIO(glb()),
                            {view: io.BytesIO(data) for view, data in images.items()},
                        )
                        result = await publish_prepared(writer, asset, validated)
                        # Objects already exist, so this proves SQL staging gates data.
                        staging = await web.post(endpoint, json={"assetId": str(asset.id), "view": "front"})
                        assert staging.status_code == 404 and not gets
                        return result

                runner = GenerationWorker(queue, provider, Collector(), owner="integration-pod", bucket=bucket)
                await submit(queue, workspace)
                assert await runner.step_once()
                claim = provider.sent[0]
                provider.observation = VerifiedTerminal(
                    claim.provider_request_id, "stub-task", TerminalOutcome.SUCCEEDED,
                )
                due(dsn, claim)
                assert await runner.step_once()
                assert await runner.step_once()
                asset, state, model_key, keys = change(dsn,
                    "SELECT id, state, model_key, preview_keys FROM assets")[0]
                assert state == "pending_review" and set(keys) == set(VIEWS)
                root = model_key.rsplit("/", 1)[0]
                manifest_file = admin.get_object(Bucket=bucket, Key=f"{root}/delivery-manifest.json")["Body"]
                try:
                    manifest = json.load(manifest_file)["objects"]
                finally:
                    manifest_file.close()

                async def preview(view):
                    return await web.post(endpoint, json={"assetId": str(asset), "view": view})

                for view in VIEWS:
                    response = await preview(view)
                    metadata = manifest[keys[view][len(root) + 1:]]
                    assert response.status_code == 200
                    assert response.content == images[view]
                    assert (
                        response.headers["content-type"], len(response.content),
                        hashlib.sha256(response.content).hexdigest(),
                    ) == (metadata["type"], metadata["size"], metadata["sha256"])
                    assert response.headers["cache-control"] == "private, no-store"
                assert gets == [(bucket, keys[view]) for view in VIEWS]

                current = other
                assert (await preview("front")).status_code == 404 and len(gets) == 6
                current = workspace

                change(dsn, "UPDATE assets SET state='saved' WHERE id=%s", asset)
                assert (await preview("front")).status_code == 200 and len(gets) == 7
                change(dsn, "UPDATE assets SET deleted_at=now() WHERE id=%s", asset)
                assert (await preview("front")).status_code == 404 and len(gets) == 7

                # Test-only privileged corruption of its own disposable bucket.
                change(dsn, "UPDATE assets SET deleted_at=NULL WHERE id=%s", asset)
                admin.put_object(Bucket=bucket, Key=keys["front"], ContentType="image/png",
                                 Body=b"x" * (Limits().image_bytes + 1))
                excessive = await preview("front")
                assert excessive.status_code == 502 and len(gets) == 8
                assert bucket not in excessive.text and keys["front"] not in excessive.text
        finally:
            assert await reader.aclose()
            assert await writer.aclose()
            await db.dispose()

    asyncio.run(exercise())
