import asyncio
import hashlib
import io
import json
import os
from dataclasses import replace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from test_postgresql_expand import alembic
from test_robot_library_import import render_client  # noqa: F401
from test_robot_library_read_http_pg import seed
from test_stage_app_pg import ORIGIN, reader, writer

from workshop_api.atomic_s3 import S3Limits, sdk_client
from workshop_api.common_config import VerifiedConfigAdmin
from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.robot_library_s3 import RobotLibraryS3Store
from workshop_api.robot_library_upload import (
    VIEWS,
    RobotLibraryUploader,
    RobotStorageConflict,
    RobotStorageUnavailable,
)
from workshop_api.routes.common_config import VerifiedConfigPrincipal
from workshop_api.routes.robot_library_preview import create_robot_library_preview_router
from workshop_api.stage_app import create_stage_app

pytest_plugins = ("test_postgresql_expand",)


class MemorySDK:
    def __init__(self):
        self.objects = {}
        self.reads = []
        self.honor_precondition = True

    def put_object(self, *, Bucket, Key, Body, ContentType, ContentLength, IfNoneMatch):
        assert IfNoneMatch == "*" and len(Body) == ContentLength
        if self.honor_precondition and (Bucket, Key) in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412},
                               "Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Bucket, Key] = Body, ContentType
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def get_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 404},
                               "Error": {"Code": "NoSuchKey"}}, "GetObject")
        data, media = self.objects[Bucket, Key]
        self.reads.append(Key)
        return {"ResponseMetadata": {"HTTPStatusCode": 200}, "ContentLength": len(data),
                "ContentType": media, "Body": io.BytesIO(data)}

    def close(self):
        pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def test_catalog_scope_412_readiness_and_complete_invariants():
    async def exercise():
        client = MemorySDK()
        bucket = "private-catalog"
        store = RobotLibraryS3Store(client, bucket=bucket)
        ident = uuid4()
        prefix = f"robotic_workshop/robot_library/vendor/arm/{ident}"
        model_key = f"{prefix}/model.glb"
        views = {view: f"{prefix}/previews/{view}.png" for view in VIEWS}
        try:
            for key in (
                "robotic_workshop/workspaces/" + str(ident),
                f"robotic_workshop/robot_library/廠商/arm/{ident}/model.glb",
                f"{prefix}/../model.glb",
                f"{prefix}/previews/iso.png",
            ):
                with pytest.raises(RobotStorageConflict):
                    await store.create_or_same(bucket=bucket, key=key, data=b"body",
                                               content_type="model/gltf-binary")
            with pytest.raises(RobotStorageConflict):
                await store.create_or_same(bucket="another-bucket", key=model_key, data=b"body",
                                           content_type="model/gltf-binary")
            assert not client.objects
            await store.assert_ready()
            client.honor_precondition = False
            with pytest.raises(RobotStorageUnavailable):
                await store.assert_ready()
            client.honor_precondition = True
            model, preview, meta = b"native-glb", b"captured-png", b"{}"
            manifest = json.dumps({"model": _sha(model), "format": "glb",
                                   "previews": dict.fromkeys(VIEWS, _sha(preview)),
                                   "render_artifacts": {"render-metadata.json": _sha(meta)}}).encode()
            await store.create_or_same(bucket=bucket, key=f"{prefix}/manifest.json",
                                       data=manifest, content_type="application/json")
            await store.create_or_same(bucket=bucket, key=model_key, data=model,
                                       content_type="model/gltf-binary")
            await store.create_or_same(bucket=bucket, key=model_key, data=model,
                                       content_type="model/gltf-binary")
            assert model_key in client.reads
            with pytest.raises(RobotStorageConflict):
                await store.create_or_same(bucket=bucket, key=model_key, data=b"wrong-data",
                                           content_type="model/gltf-binary")
            assert client.objects[bucket, model_key][0] == model
            for key in views.values():
                await store.create_or_same(bucket=bucket, key=key, data=preview,
                                           content_type="image/png")
            args = {"bucket": bucket, "model_key": model_key, "source_checksum": _sha(model),
                    "source_size": len(model), "preview_keys": views}
            with pytest.raises(RobotStorageUnavailable):
                await store.verify_complete(**args)
            await store.create_or_same(bucket=bucket, key=f"{prefix}/render-metadata.json",
                                       data=meta, content_type="application/json")
            await store.verify_complete(**args)
            client.objects[bucket, views["front"]] = (b"corrupt-data", "image/png")
            with pytest.raises(RobotStorageConflict):
                await store.verify_complete(**args)
        finally:
            assert await store.aclose()

    asyncio.run(exercise())


def test_live_catalog_render_postgres_and_minio(db_urls, render_client):  # noqa: F811
    endpoint = os.getenv("WORKSHOP_ATOMIC_STORE_TEST_ENDPOINT")
    if not endpoint:
        pytest.skip("Set disposable loopback WORKSHOP_ATOMIC_STORE_TEST_ENDPOINT.")
    if urlsplit(endpoint).hostname not in {"127.0.0.1", "::1"}:
        pytest.fail("Live tests refuse non-loopback S3 endpoints.")
    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    _, vendor, category, _ = seed(dsn)
    adapter, root = render_client
    options = dict(
        endpoint=endpoint, region="us-east-1",
        access_key=os.environ["WORKSHOP_ATOMIC_STORE_TEST_ACCESS_KEY"],
        secret_key=os.environ["WORKSHOP_ATOMIC_STORE_TEST_SECRET_KEY"],
        ca_file=os.getenv("WORKSHOP_ATOMIC_STORE_TEST_CA"),
        limits=S3Limits(), allow_loopback_http=True,
    )
    bucket = f"workshop-catalog-test-{uuid4().hex}"
    admin_s3 = sdk_client(**options)
    admin_s3.create_bucket(Bucket=bucket)

    async def exercise():
        store = RobotLibraryS3Store(sdk_client(**options), bucket=bucket)
        db = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0), allow_local_plaintext=True)
        admin, ident = VerifiedConfigAdmin("ops"), uuid4()
        prefix = f"robotic_workshop/robot_library/other/arm/{ident}"
        orig = (root / "fixture.7z").read_bytes()
        upload_fields = {"request_id": ident, "vendor": UUID(vendor), "category": UUID(category),
                         "model_name": "Synthetic gripper", "upload": orig}

        class Renderer:
            changed = False

            async def validate(self, upload):
                result = await adapter.validate(upload)
                if not self.changed:
                    return result
                previews = result.png_previews
                other = {**previews, "front": previews["right"], "right": previews["front"]}
                assert previews != other
                return replace(result, png_previews=other)

        class InjectedDisconnect:
            interrupted = True

            async def create_or_same(self, **kwargs):
                if self.interrupted and kwargs["key"].endswith("/back.png"):
                    raise RobotStorageUnavailable("Injected connection loss.")
                await store.create_or_same(**kwargs)

        renderer, interrupted = Renderer(), InjectedDisconnect()
        service = RobotLibraryUploader(db, bucket=bucket, storage=interrupted,
                                       verification=store, validator=renderer)
        try:
            await store.assert_ready()
            with pytest.raises(RobotStorageUnavailable):
                await service.upload_draft(admin, **upload_fields)
            renderer.changed = True
            interrupted.interrupted = False
            with pytest.raises(RobotStorageConflict, match="new upload ID"):
                await service.upload_draft(admin, **upload_fields)
            renderer.changed = False
            draft = await service.upload_draft(admin, **upload_fields)
            assert draft.ready and draft.status == "draft"
            preview_key = f"{prefix}/previews/front.png"
            old = admin_s3.get_object(Bucket=bucket, Key=preview_key)["Body"]
            try:
                preview = old.read()
            finally:
                old.close()
            # Simulate data tampering only inside this disposable test bucket.
            admin_s3.put_object(Bucket=bucket, Key=preview_key, Body=b"x" * len(preview),
                                ContentType="image/png")
            with pytest.raises(RobotStorageConflict):
                await service.publish(admin, ident)
            admin_s3.put_object(Bucket=bucket, Key=preview_key, Body=preview, ContentType="image/png")
            assert (await service.publish(admin, ident)).status == "published"
            preview_router = create_robot_library_preview_router(
                db, store, lambda: VerifiedConfigPrincipal("verified-member"),
            )
            app = create_stage_app(db, origin=ORIGIN, verified_reader=reader, verified_editor=writer,
                                   additional_routers=(preview_router,))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                          headers={"x-workshop": "1", "origin": ORIGIN}) as web:
                endpoint = "/api/robot-library/v1/preview"
                request = {"assetId": str(ident), "view": "front"}
                result = await web.post(endpoint, json=request)
                assert result.status_code == 200 and result.headers["content-type"] == "image/png"
                assert result.content == preview
                await service.unlist(admin, ident)
                assert (await web.post(endpoint, json=request)).json()["code"] == 404
            body = admin_s3.get_object(Bucket=bucket, Key=f"{prefix}/model.7z")["Body"]
            try:
                assert body.read() == orig
            finally:
                body.close()
        finally:
            await db.dispose()
            assert await store.aclose()

    try:
        asyncio.run(exercise())
    finally:
        for entry in admin_s3.list_objects_v2(Bucket=bucket).get("Contents", []):
            admin_s3.delete_object(Bucket=bucket, Key=entry["Key"])
        admin_s3.delete_bucket(Bucket=bucket)
        admin_s3.close()
