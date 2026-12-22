from contextlib import asynccontextmanager
from io import BytesIO
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from PIL import Image
from test_postgresql_expand import alembic
from test_robot_library_read_http_pg import seed

from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.robot_library_upload import (
    VIEWS,
    InvalidRobotUpload,
    RobotLibraryUploader,
    RobotStorageConflict,
    RobotStorageUnavailable,
    ValidatedRobot,
)
from workshop_api.routes.common_config import VerifiedConfigPrincipal
from workshop_api.routes.robot_library_upload import create_robot_library_upload_router

pytest_plugins = ("test_postgresql_expand",)


class ControlledValidator:
    def __init__(self):
        self.calls = 0
        self.color = 1

    async def validate(self, upload):
        self.calls += 1
        if upload != b"controlled-geometry":
            raise InvalidRobotUpload("Invalid model in test.")
        previews = {}
        for n, view in enumerate(VIEWS):
            out = BytesIO()
            Image.new("RGB", (8, 8), (n, self.color, 0)).save(out, format="PNG")
            previews[view] = out.getvalue()
        return ValidatedRobot("glb", previews)


class ControlledStorage:
    def __init__(self):
        self.files = {}
        self.interrupt = True

    async def create_or_same(self, *, bucket, key, data, content_type):
        assert bucket == "private-catalog"
        if self.interrupt and key.endswith("/back.png"):
            raise RobotStorageUnavailable()
        existing = self.files.setdefault(key, (data, content_type))
        if existing != (data, content_type):
            raise RobotStorageConflict()


def test_draft_partial_storage_retry_publish_unlist(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("WORKER_TOKEN", "unused-config-test-token")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    retired_vendor, vendor, category, _ = seed(dsn)
    db = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0), allow_local_plaintext=True)
    validation = ControlledValidator()
    storage = ControlledStorage()
    service = RobotLibraryUploader(db, bucket="private-catalog", storage=storage, validator=validation)
    identity = None

    def verified():
        return identity

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            await db.dispose()

    app = create_app()
    app.router.lifespan_context = lifespan
    app.include_router(create_robot_library_upload_router(service, verified))
    url = "/api/robot-library-admin/v1/"
    with TestClient(app) as client:
        request_id = str(uuid4())
        fields = {"request_id": request_id, "vendor_id": vendor, "category_id": category,
                  "model_name": "包裝整合", "reference_url": "https://example.test/model"}

        def upload(code=0, status=200, content=b"controlled-geometry", **edits):
            response = client.post(url + "upload", data={**fields, **edits},
                                   files={"model": ("中文名.glb", content)})
            assert response.status_code == status
            assert response.json()["code"] == code, response.json()
            return response.json()["data"]

        def mutate(action, code=0):
            response = client.post(url + action, json={"id": request_id})
            assert response.status_code == 200 and response.json()["code"] == code, response.json()
            return response.json()["data"]

        upload(401, 401)
        identity = VerifiedConfigPrincipal("contestant")
        upload(403)
        identity = VerifiedConfigPrincipal("ops", True)
        upload(422, vendor_id=retired_vendor)
        upload(422, vendor_id=category)
        upload(422, reference_url="https://user:password@example.test/model")
        upload(422, content=b"invalid")
        assert not storage.files
        upload(503)
        assert len(storage.files) == 3
        mutate("publish", 409)
        validation.color = 2
        storage.interrupt = False
        upload(409)
        assert len(storage.files) == 3
        validation.color = 1
        draft = upload()
        assert draft == {"id": request_id, "status": "draft", "ready": True}
        assert len(storage.files) == 8
        assert all(key.startswith(f"robotic_workshop/robot_library/other/arm/{request_id}/")
                   and key.isascii() for key in storage.files)
        previous_count = validation.calls
        assert upload() == draft and validation.calls == previous_count
        upload(409, model_name="same ID, different name")
        identity = VerifiedConfigPrincipal("another-admin", True)
        upload(409)
        assert mutate("publish")["status"] == "published"
        assert mutate("unlist")["status"] == "unlisted"
        assert len(storage.files) == 8
        with psycopg.connect(dsn) as pg:
            pg.execute("UPDATE common_configs SET is_active=false WHERE id=%s", (vendor,))
        mutate("publish", 422)
