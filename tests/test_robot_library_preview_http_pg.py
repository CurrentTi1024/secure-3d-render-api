"""Published preview route with real PG and the scoped store's controlled SDK."""

import hashlib
import io
import json
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from PIL import Image
from test_postgresql_expand import alembic
from test_robot_library_read_http_pg import seed
from test_robot_library_s3 import MemorySDK
from test_stage_app_pg import ORIGIN, reader, writer

from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.robot_library_s3 import RobotLibraryS3Store
from workshop_api.robot_library_upload import VIEWS
from workshop_api.routes.common_config import VerifiedConfigPrincipal
from workshop_api.routes.robot_library_preview import create_robot_library_preview_router
from workshop_api.stage_app import create_stage_app

pytest_plugins = ("test_postgresql_expand",)


def test_published_preview_binds_png_rechecks_status_and_never_reads_model(db_urls):
    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    _, vendor, category, _ = seed(dsn)
    ident, bucket = uuid4(), "private-catalog"
    prefix = f"robotic_workshop/robot_library/other/arm/{ident}"
    model_key, checksum = f"{prefix}/model.glb", hashlib.sha256(b"model").hexdigest()
    preview_keys = {name: f"{prefix}/previews/{name}.png" for name in VIEWS}
    preview = io.BytesIO()
    Image.new("RGBA", (512, 360), (10, 20, 30, 255)).save(preview, format="PNG")
    data = preview.getvalue()
    source_manifest = json.dumps({
        "format": "glb", "model": checksum,
        "render_artifacts": {"render-metadata.json": hashlib.sha256(b"{}").hexdigest()},
        "previews": dict.fromkeys(VIEWS, hashlib.sha256(data).hexdigest()),
    }).encode()
    with psycopg.connect(dsn) as pg:
        stmt = """INSERT INTO robot_library_assets
                  (id,vendor_config_id,category_config_id,model_name,status,uploaded_by,bucket,
                   model_key,format,size_bytes,checksum,preview_keys,created_at,updated_at)
                  VALUES (%s,%s,%s,'Valid','published','private-user',%s,%s,'glb',5,%s,%s::jsonb,now(),now())"""
        pg.execute(stmt, (ident, vendor, category, bucket, model_key, checksum, json.dumps(preview_keys)))

    class RacingSDK(MemorySDK):
        unlist_on_read = False

        def get_object(self, **kwargs):
            result = super().get_object(**kwargs)
            if self.unlist_on_read and kwargs["Key"] == preview_keys["front"]:
                with psycopg.connect(dsn) as pg:
                    pg.execute("UPDATE robot_library_assets SET status='unlisted', updated_at=now() WHERE id=%s",
                               (ident,))
            return result

    client = RacingSDK()
    client.objects[bucket, f"{prefix}/manifest.json"] = (source_manifest, "application/json")
    client.objects[bucket, preview_keys["front"]] = (data, "image/png")
    # Deliberately no model data in this preview-only reader test.
    storage = RobotLibraryS3Store(client, bucket=bucket)
    db = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0), allow_local_plaintext=True)
    identity = None
    router = create_robot_library_preview_router(db, storage, lambda: identity)
    app = create_stage_app(db, origin=ORIGIN, verified_reader=reader, verified_editor=writer,
                           additional_routers=(router,))
    path = "/api/robot-library/v1/preview"
    body = {"assetId": str(ident), "view": "front"}
    try:
        with TestClient(app, headers={"x-workshop": "1", "origin": ORIGIN}) as web:
            assert web.post(path, json=body).status_code == 401
            assert client.reads == []
            identity = VerifiedConfigPrincipal("team-member")
            assert web.post(path, json=body | {"view": "model.glb"}).json()["code"] == 422
            assert web.post(path, json=body | {"bucket": bucket}).json()["code"] == 422
            assert web.post(path, json=body | {"assetId": str(uuid4())}).json()["code"] == 404
            assert client.reads == []
            result = web.post(path, json=body)
            assert result.headers["content-type"] == "image/png" and result.content == data
            assert result.headers["cache-control"] == "private, no-store"
            assert result.headers["x-content-type-options"] == "nosniff"
            assert client.reads == [f"{prefix}/manifest.json", preview_keys["front"]]
            client.objects[bucket, preview_keys["front"]] = (b"z" * len(data), "image/png")
            fail = web.post(path, json=body)
            assert fail.status_code == 502 and fail.json()["data"] is None
            client.reads.clear()
            with psycopg.connect(dsn) as pg:
                pg.execute("UPDATE robot_library_assets SET preview_keys='{}' WHERE id=%s", (ident,))
            assert web.post(path, json=body).json()["code"] == 404
            assert client.reads == []
            with psycopg.connect(dsn) as pg:
                pg.execute("UPDATE robot_library_assets SET preview_keys=%s::jsonb "
                           "WHERE id=%s", (json.dumps(preview_keys), ident))
            client.objects[bucket, preview_keys["front"]] = (data, "image/png")
            client.unlist_on_read = True
            assert web.post(path, json=body).json()["code"] == 404
            client.reads.clear()
            identity = VerifiedConfigPrincipal("global-admin", True)
            assert web.post(path, json=body).json()["code"] == 404
            assert not client.reads
    finally:
        import asyncio

        assert asyncio.run(storage.aclose())
