"""V2.3 boundary and private store tests (no outgoing services unless explicitly configured)."""

import asyncio
import hashlib
import io
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from fastapi import APIRouter, HTTPException, Request
from fastapi.testclient import TestClient

from workshop_api.app import create_v23_app
from workshop_api.object_store import V23ObjectStore


class DB:
    async def check_schema(self):
        pass

    async def dispose(self):
        pass


class Identity:
    def __init__(self):
        self.calls = 0

    async def resolve(self, request):
        self.calls += 1
        if request.headers.get("authorization") != "Bearer valid-test-token":
            raise HTTPException(401, "Invalid token.")
        return SimpleNamespace(nt="tester", workspace_id="test-workspace", can_read=True, can_edit=True)


def test_boundary_envelope_and_auth_before_body():
    router = APIRouter()
    identity = Identity()

    @router.post("/api/workbench/v1/test/echo")
    async def echo(request: Request):
        return {"code": 0, "message": "Success", "data": await request.json()}

    @router.post("/api/workbench/v1/test/conflict")
    async def conflict():
        raise HTTPException(409, "Conflicting revision.")

    @router.post("/api/workbench/v1/job/create")
    async def upload(request: Request):
        return {"code": 0, "message": "Success", "data": len(await request.body())}

    app = create_v23_app(DB(), origin="http://127.0.0.1", identity=identity, routers=[router])
    headers = {"Authorization": "Bearer valid-test-token"}
    with TestClient(app) as client:
        assert client.get("/api/workbench/v1/test/echo").status_code == 405
        assert client.post("/api/workbench/v1/test/echo", json={}).status_code == 401
        assert identity.calls == 0
        result = client.post("/api/workbench/v1/test/echo", json={"x": 1}, headers=headers)
        assert result.json() == {"code": 0, "message": "Success", "data": {"x": 1}}
        assert result.headers["cache-control"] == "private, no-store"
        assert result.headers["x-content-type-options"] == "nosniff"
        bad_json = (
            '{"x":1,"x":2}',
            '{"x":NaN}',
            '{"x":1e999}',
            "[]",
            "null",
            '{"x":',
            r'{"x":"\ud800"}',
            r'{"\udc00":1}',
        )
        for data in bad_json:
            result = client.post(
                "/api/workbench/v1/test/echo",
                content=data,
                headers={
                    **headers,
                    "Content-Type": "application/json",
                },
            )
            expected = 400 if data in ('{"x":', r'{"x":"\ud800"}', r'{"\udc00":1}') else 200
            assert result.status_code == expected
            assert result.json()["code"] == (400 if expected == 400 else 422)
        unicode_result = client.post(
            "/api/workbench/v1/test/echo",
            content=r'{"x":"\ud83d\ude00"}',
            headers={**headers, "Content-Type": "application/json"},
        )
        assert unicode_result.json()["data"]["x"] == "\U0001f600"
        result = client.post("/api/workbench/v1/test/conflict", json={}, headers=headers)
        assert result.status_code == 200
        assert result.json() == {"code": 409, "message": "Conflicting revision.", "data": None}
        assert (
            client.post(
                "/api/workbench/v1/test/echo",
                json={},
                headers={
                    **headers,
                    "Origin": "https://evil.example",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/workbench/v1/test/echo",
                json={},
                headers={
                    **headers,
                    "Content-Encoding": "gzip",
                },
            ).status_code
            == 415
        )
        assert (
            client.post(
                "/api/workbench/v1/job/create",
                content=b"x",
                headers={
                    **headers,
                    "Content-Type": "multipart/form-data; boundary=x",
                    "Content-Length": "250000001",
                },
            ).status_code
            == 413
        )


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.closed = False

    def put_object(self, *, Bucket, Key, Body, ContentLength, ContentType, IfNoneMatch):
        assert IfNoneMatch == "*"
        if Key in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "PreconditionFailed"},
                    "ResponseMetadata": {"HTTPStatusCode": 412},
                },
                "PutObject",
            )
        data = Body.read()
        assert len(data) == ContentLength
        self.objects[Key] = (data, ContentType)
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "GetObject",
            )
        data, content_type = self.objects[Key]
        return {
            "Body": io.BytesIO(data),
            "ContentLength": len(data),
            "ContentType": content_type,
            "ETag": '"opaque-etag"',
        }

    def list_objects_v2(self, *, Bucket, Prefix, MaxKeys):
        keys = [key for key in self.objects if key.startswith(Prefix)]
        return {
            "IsTruncated": len(keys) > MaxKeys,
            "Contents": [
                {"Key": key, "LastModified": datetime.now(timezone.utc)}
                for key in keys[:MaxKeys]
            ],
        }

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)
        return {"ResponseMetadata": {"HTTPStatusCode": 204}}

    def close(self):
        self.closed = True


async def exercise_store(store):
    key = "robotic_workshop/3d_workbench/T001/assets/a/candidate/model.glb"
    bucket = store.bucket
    value = b"test immutable bytes"
    media = "model/gltf-binary"
    digest = hashlib.sha256(value).hexdigest()
    etag = await store.put_file(bucket, key, io.BytesIO(value), media, digest, len(value))
    assert await store.put_bytes(bucket, key, value, media) == etag
    assert await store.verify(bucket, key, digest, len(value), media) == etag
    assert (await store.get(bucket, key, 1024)).data == value
    with pytest.raises(ValueError):
        await store.put_bytes(bucket, key, b"changed", media)
    with pytest.raises(ValueError):
        await store.verify(bucket, key, "0" * 64, len(value), media)
    with pytest.raises(ValueError):
        await store.verify(bucket, key, digest, len(value), "image/png")
    with pytest.raises(ValueError):
        await store.get("wrong-bucket", key, 1024)
    with pytest.raises(ValueError):
        await store.get(bucket, "robotic_workshop/t/../secret", 1024)
    with pytest.raises(ValueError):
        await store.get(bucket, key, 32 * 1024**2 + 1)
    await store.delete(bucket, key)
    with pytest.raises(FileNotFoundError):
        await store.get(bucket, key, 1024)
    candidate = (
        "robotic_workshop/3d_workbench/T001/2026/12/23/assets/"
        "00000000-0000-4000-8000-000000000001/ops/"
        "00000000-0000-4000-8000-000000000002"
    )
    stale = (
        "robotic_workshop/3d_workbench/T001/2026/12/23/jobs/"
        "00000000-0000-4000-8000-000000000003/input"
    )
    edit_key, source_key = candidate + "/model.glb", stale + "/1-test/source.mp4"
    await store.put_bytes(bucket, edit_key, value, media)
    await store.put_bytes(bucket, source_key, b"video", "video/mp4")
    assert await store.list_prefix(bucket, candidate) == [edit_key]
    inputs = await store.list_job_input(bucket, stale)
    assert len(inputs) == 1 and inputs[0]["key"] == source_key
    assert inputs[0]["lastModified"].utcoffset() is not None
    with pytest.raises(ValueError):
        await store.list_prefix(bucket, "robotic_workshop/3d_workbench/T001")
    with pytest.raises(ValueError):
        await store.list_job_input(bucket, "robotic_workshop/3d_workbench/T001")
    creation = (
        "robotic_workshop/3d_workbench/T001/2026/12/23/assets/"
        "00000000-0000-4000-8000-000000000001/create/1"
    )
    stock = (
        "robotic_workshop/robot_library/fanuc/arm/00000000-0000-4000-8000-000000000004/create/2"
    )
    await store.put_bytes(bucket, creation + "/model.glb", value, media)
    await store.put_bytes(bucket, stock + "/model.glb", value, media)
    assert await store.list_creation_prefix(bucket, creation) == [creation + "/model.glb"]
    assert await store.list_creation_prefix(bucket, stock + "/") == [stock + "/model.glb"]
    with pytest.raises(ValueError):
        await store.list_creation_prefix(bucket, stock.rsplit("/", 2)[0])
    await store.delete(bucket, creation + "/model.glb")
    await store.delete(bucket, stock + "/model.glb")
    await store.delete(bucket, edit_key)
    await store.delete(bucket, source_key)
    assert await store.aclose()


def test_store_conditional_integrity():
    asyncio.run(exercise_store(V23ObjectStore(FakeS3(), bucket="test-bucket")))


@pytest.mark.skipif(
    not os.getenv("WORKSHOP_V23_TEST_S3_ENDPOINT"),
    reason="Explicit disposable local S3 test endpoint required.",
)
def test_actual_disposable_store():
    from urllib.parse import urlsplit
    from uuid import uuid4

    from workshop_api.object_store import S3Limits, sdk_client

    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1", "localhost")
    config = dict(
        endpoint=endpoint,
        access_key=os.environ["WORKSHOP_V23_TEST_S3_USER"],
        secret_key=os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        region="us-east-1",
        allow_loopback_http=True,
    )
    bucket = "v23-test-" + uuid4().hex
    client = sdk_client(**config, limits=S3Limits())
    client.create_bucket(Bucket=bucket)
    try:
        asyncio.run(exercise_store(V23ObjectStore.configure(**config, bucket=bucket)))
    finally:
        # This test may remove only the bucket it generated, never a configured existing bucket.
        for item in client.list_objects_v2(Bucket=bucket).get("Contents", []):
            client.delete_object(Bucket=bucket, Key=item["Key"])
        client.delete_bucket(Bucket=bucket)
        client.close()


def test_timed_out_put_owns_stream_until_sdk_drains():
    import tempfile
    from threading import Event

    from workshop_api.object_store import S3Limits

    entered, release, stored = Event(), Event(), Event()

    class SlowS3(FakeS3):
        def put_object(self, **kw):
            # Prove the SDK owns the stream before forcing a timeout; otherwise
            # overloaded CI may expire before the executor even enters the PUT.
            entered.set()
            assert release.wait(5), "Timed out waiting for test release"
            result = super().put_object(**kw)
            stored.set()
            return result

    async def run():
        fake = SlowS3()
        limits = S3Limits(slots=1, operation_seconds=1, queue_seconds=2, shutdown_seconds=3)
        store = V23ObjectStore(fake, bucket="test-bucket", limits=limits)
        key = "robotic_workshop/3d_workbench/T001/assets/test/timed/model.glb"
        value = b"late immutable test"
        caller = None
        try:
            with tempfile.SpooledTemporaryFile(max_size=1) as upload:
                upload.write(value)
                upload.seek(0)
                caller = asyncio.create_task(
                    store.put_file(
                        store.bucket,
                        key,
                        upload,
                        "model/gltf-binary",
                        hashlib.sha256(value).hexdigest(),
                        len(value),
                    )
                )
                assert await asyncio.to_thread(entered.wait, 3)
                with pytest.raises(OSError, match="not confirmed"):
                    await caller
            assert upload.closed
            # SDK has not consumed the original; release only after caller timeout
            # and original closure. Duplicated spool must survive until SDK drains.
            release.set()
            assert await asyncio.to_thread(stored.wait, 5)
            assert fake.objects[key][0] == value
            # Late conditional PUT is not a published asset. Exact readback is safe.
            assert await store.verify(
                store.bucket,
                key,
                hashlib.sha256(value).hexdigest(),
                len(value),
                "model/gltf-binary",
            )
        finally:
            release.set()
            if caller is not None:
                await asyncio.gather(caller, return_exceptions=True)
            assert await store.aclose()

    asyncio.run(run())


def test_composed_canonical_route_inventory_matches_current_contract():
    import json
    from pathlib import Path

    from workshop_api.app import identity_dependency
    from workshop_api.generation_routes import generation_v23_router
    from workshop_api.generation_service import GenerationV23Service
    from workshop_api.platform.editor import create_editor_router
    from workshop_api.platform.identity import OfficialIdentityAdapter
    from workshop_api.platform.metadata import create_metadata_router
    from workshop_api.platform.roles import create_role_router
    from workshop_api.platform.surface_cut import create_surface_cut_router
    from workshop_api.platform.teams import create_team_router
    from workshop_api.v24_callback import create_callback_router

    docs = Path(__file__).resolve().parents[1] / "docs" / "v2.4"

    def paths(name):
        spec = json.loads((docs / name).read_text(encoding="utf-8"))
        return set(spec["paths"])

    expected = {
        p
        for p in (
            paths("Image2CAD_API_v2.4.openapi.json") | paths("Text2CAD_API_v2.4.openapi.json")
        )
        if p.startswith("/api/workbench/v1/job/") or p=="/api/workbench/v1/internal/job-callback"
    }
    expected |= {p for p in paths("Workshop_Platform_API_v2.4.openapi.json") if p.startswith("/api/workbench/v1/")}
    expected |= {
        p
        for p in paths("Render_Service_API_v2.4.openapi.json")
        if p.startswith("/api/workbench/v1/editor/")
    }
    expected |= paths("Surface_Cut_API.openapi.json")
    db = DB()
    identity = OfficialIdentityAdapter(db, None)
    storage = SimpleNamespace(bucket="test-bucket")
    generation = GenerationV23Service(db, storage)
    app = create_v23_app(
        db,
        origin="http://127.0.0.1",
        identity=identity,
        routers=[
            generation_v23_router(generation, identity_dependency(identity)),
            create_metadata_router(db, identity, storage),
            create_editor_router(db, identity, storage, SimpleNamespace()),
            create_surface_cut_router(db, identity, storage, SimpleNamespace()),
            create_role_router(db, identity),
            create_team_router(db, identity),
            create_callback_router(generation),
        ],
    )
    # Schema inventory includes callback; ingress/middleware must keep it private.
    routes = {p: methods for p,methods in app.openapi()["paths"].items() if p.startswith("/api/workbench/v1/")}
    assert len(routes) == len(expected) == 38
    assert set(routes) == expected
    assert all(set(methods) == {"post"} for methods in routes.values())


def test_v23_static_glb_delivery_aligns_with_measured_display_source_budget():
    """Actual indexed mesh bytes, not an advertised count or native Render call."""
    import numpy as np
    import trimesh

    from workshop_api.generated_delivery import _glb
    from workshop_api.generation_worker import InvalidDelivery

    def mesh(n):
        y, x = np.mgrid[0 : n + 1, 0 : n + 1]
        x, y = x / n, y / n
        vertices = np.column_stack(
            [x.ravel(), y.ravel(), (0.12 * np.sin(x * 13) * np.cos(y * 11)).ravel()]
        )
        a = (np.arange(n)[:, None] * (n + 1) + np.arange(n)).ravel()
        b, c = a + 1, a + n + 1
        faces = np.vstack([np.column_stack([a, b, c]), np.column_stack([b, c + 1, c])])
        return trimesh.Trimesh(vertices=vertices, faces=faces, process=False).export(
            file_type="glb"
        )

    data = mesh(800)
    assert len(data) < 32 * 1024**2
    with pytest.raises(InvalidDelivery):
        _glb(data)  # historical exact ceiling remains 1M
    assert _glb(data, max_triangles=1_500_000, max_accessor_count=4_500_000)[0] == 1_280_000
    with pytest.raises(InvalidDelivery):
        _glb(mesh(900), max_triangles=1_500_000, max_accessor_count=4_500_000)


class _IdentityClockDB:
    """Test-only DB clock boundary for verifier failures before role resolution."""

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def scalar(self, stmt):
        from datetime import datetime, timezone

        assert str(stmt) == "SELECT clock_timestamp()"
        return datetime.now(timezone.utc)


def test_official_identity_deadline_and_cancellation_resistant_slot():
    import asyncio

    from fastapi import HTTPException, Request

    from workshop_api.platform.identity import OfficialIdentityAdapter

    async def exercise():
        release = asyncio.Event()
        started = asyncio.Event()
        calls = 0

        async def verifier(_token):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    # Represent a misbehaving upstream SDK; still reserve its slot.
                    await release.wait()
            return None

        adapter = OfficialIdentityAdapter(
            _IdentityClockDB(),
            verifier,
            verify_timeout=0.02,
            queue_timeout=0.02,
            max_inflight=1,
        )

        def request():
            return Request(
                {"type": "http", "headers": [(b"authorization", b"Bearer synthetic")]}
            )

        first = asyncio.create_task(adapter.resolve(request()))
        await started.wait()
        with pytest.raises(HTTPException) as unavailable:
            await first
        assert unavailable.value.status_code == 503
        with pytest.raises(HTTPException) as busy:
            await adapter.resolve(request())
        assert busy.value.status_code == 503 and calls == 1
        release.set()
        # The next request can enter only after the original task really finishes.
        with pytest.raises(HTTPException) as unauthorized:
            await adapter.resolve(request())
        assert unauthorized.value.status_code == 401 and calls == 2

    asyncio.run(exercise())


def test_official_identity_network_failure_is_sanitized():
    import asyncio

    import httpx
    from fastapi import HTTPException, Request

    from workshop_api.platform.identity import OfficialIdentityAdapter

    async def broken(_token):
        raise httpx.ConnectError("private upstream diagnostic")

    request = Request({"type": "http", "headers": [(b"authorization", b"Bearer synthetic")]})
    with pytest.raises(HTTPException) as failure:
        asyncio.run(OfficialIdentityAdapter(_IdentityClockDB(), broken).resolve(request))
    assert failure.value.status_code == 503
    assert "private upstream" not in failure.value.detail


def test_unexpected_failure_envelope_and_sanitized_observability(caplog):
    import logging
    import re

    from fastapi import APIRouter, HTTPException
    from fastapi.testclient import TestClient

    from workshop_api.app import create_v23_app

    class Database:
        async def check_schema(self):
            return None

        async def dispose(self):
            return None

    class Identity:
        async def resolve(self, _request):
            return SimpleNamespace(nt="tester", workspace_id="test-workspace", can_read=True, can_edit=True)

    router = APIRouter()

    @router.post("/api/workbench/v1/test/fail")
    async def fail():
        raise RuntimeError("private diagnostic token=secret")

    @router.post("/api/workbench/v1/test/business")
    async def business():
        raise HTTPException(422, "Invalid model.")

    application = create_v23_app(
        Database(), origin="http://127.0.0.1", identity=Identity(), routers=[router]
    )
    with (
        caplog.at_level(logging.INFO, logger="uvicorn.error"),
        TestClient(application) as client,
    ):
        headers = {"Authorization": "Bearer secret"}
        failed = client.post("/api/workbench/v1/test/fail", json={}, headers=headers)
        assert failed.status_code == 500
        assert failed.json() == {
            "code": 500,
            "message": "The service could not complete the request.",
            "data": None,
        }
        assert re.fullmatch(r"[0-9a-f]{32}", failed.headers["X-Request-Id"])
        rejected = client.post("/api/workbench/v1/test/business", json={}, headers=headers)
        assert rejected.status_code == 200 and rejected.json()["code"] == 422
        unknown = client.post("/api/workbench/v1/secret-unknown", json={}, headers=headers)
        assert unknown.status_code == 404
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name == "uvicorn.error")
    assert "route=/api/workbench/v1/test/business http_status=200 business_code=422" in logged
    assert "route=unmatched" in logged and "duration_ms=" in logged
    assert (
        "private diagnostic" not in logged
        and "secret-unknown" not in logged
        and "Bearer" not in logged
    )
