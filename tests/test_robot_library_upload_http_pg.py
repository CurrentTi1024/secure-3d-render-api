from io import BytesIO
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from PIL import Image
from test_postgresql_expand import alembic
from test_robot_library_read_http_pg import seed
from test_stage_app_pg import ORIGIN, reader, writer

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
from workshop_api.stage_app import create_stage_app
from workshop_api.stage_multipart import MAX_MULTIPART_BYTES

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


def test_draft_partial_storage_retry_publish_unlist(db_urls):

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

    router = create_robot_library_upload_router(service, verified)
    app = create_stage_app(db, origin=ORIGIN, verified_reader=reader, verified_editor=writer,
                           additional_routers=(router,), enable_robot_upload=True)
    url = "/api/robot-library-admin/v1/"
    with TestClient(app, headers={"x-workshop": "1", "origin": ORIGIN}) as client:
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
        upload(503, 503)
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


def test_stage_multipart_boundary_is_path_local_and_actually_counts_wire_bytes(db_urls):
    import pytest

    _, url = db_urls
    alembic(url, "upgrade", "head")
    db = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0), allow_local_plaintext=True)
    validation = ControlledValidator()
    service = RobotLibraryUploader(db, bucket="private-catalog", storage=ControlledStorage(),
                                   validator=validation)
    router = create_robot_library_upload_router(
        service, lambda: VerifiedConfigPrincipal("ops", True))
    opts = {"origin": ORIGIN, "verified_reader": reader, "verified_editor": writer}
    with pytest.raises(ValueError, match="must be mounted"):
        create_stage_app(db, **opts, enable_robot_upload=True)
    path = "/api/robot-library-admin/v1/upload"
    headers = {"x-workshop": "1", "origin": ORIGIN}
    disabled = create_stage_app(db, **opts, additional_routers=(router,))
    with TestClient(disabled, headers=headers) as client:
        response = client.post(path, files={"model": ("x.glb", b"abc")})
        assert response.status_code == 415
    app = create_stage_app(db, **opts, additional_routers=(router,), enable_robot_upload=True)
    with TestClient(app, headers=headers) as client:
        assert client.post(path, json={}).status_code == 415
        assert client.post(path, content=b"file", headers={
            "content-type": "multipart/form-data"
        }).status_code == 415
        assert client.post(path, content=b"not multipart", headers={
            "content-type": "multipart/form-data; boundary=valid"
        }).status_code == 400
        assert client.post(path, content=b"--x\r\nContent-Disposition: form-data; name=foo\r\n\r\n",
                           headers={"content-type": "multipart/form-data; boundary=x"}).status_code == 400
        assert client.post(path + "2", files={"model": ("x", b"x")}).status_code == 415
        assert client.post("/api/system/v1/ready", files={"model": ("x", b"x")}).status_code == 415
        assert client.post("/api/system/v1/ready", json={}).status_code == 200
        assert client.post(path, files={"model": ("x", b"x")},
                           headers={"origin": "https://forged.invalid"}).status_code == 401
        assert client.post(path, files={"model": ("x", b"x")},
                           headers={"x-workshop": "0"}).status_code == 401
        assert client.post(path, files={"model": ("x", b"x")},
                           headers={"content-encoding": "gzip"}).status_code == 415
        assert client.post(path, data={"model_name": "a" * 2049},
                           files={"model": ("x", b"x")}).status_code == 413
        assert client.post(path, files=[("model", ("x", b"x")), ("model", ("y", b"y"))]).status_code == 400
        assert client.post(path, files={"model": ("x" * 4097, b"x")}).status_code == 413
        assert client.post(path, files={"model": ("x", b"x")},
                           headers={"content-length": "1"}).status_code == 400
        assert client.post(path, content=b"", headers={
            "content-type": "multipart/form-data; boundary=b",
            "content-length": str(MAX_MULTIPART_BYTES + 1),
        }).status_code == 413

        def large_payload():
            yield b'--b\r\nContent-Disposition: form-data; name="model"; filename="x"\r\n\r\n'
            chunk = b"A" * (1024 * 1024)
            for _ in range(33):
                yield chunk
            yield b"\r\n--b--\r\n"

        assert client.post(path, content=large_payload(), headers={
            "content-type": "multipart/form-data; boundary=b", "content-length": "1",
        }).status_code == 413
        assert validation.calls == 0
