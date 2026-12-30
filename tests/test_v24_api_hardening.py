"""Cross-contract protected preview and bounded public JSON ingress regressions."""

import asyncio
import base64
import io
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import APIRouter, HTTPException, Request
from fastapi.testclient import TestClient
from PIL import Image
from workbench_fixtures import DB as BoundaryDatabase
from workbench_fixtures import Identity as BoundaryIdentity

from workshop_api import app as app_module
from workshop_api.app import create_workbench_app
from workshop_api.generated_delivery import InvalidDelivery
from workshop_api.platform.metadata import _png as gallery_png
from workshop_api.protected_png import validate_provider_preview
from workshop_api.receipt_worker import check_preview
from workshop_api.render_response import _png as strict_render_png


def make_png(mode="RGB", size=(512, 360), color=None):
    if color is None:
        color = (40, 70, 120, 255) if mode == "RGBA" else (40, 70, 120)
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format="PNG")
    return out.getvalue()


@pytest.mark.parametrize("mode", ("RGB", "RGBA"))
def test_generated_png_accepts_documented_modes_and_gallery_can_read(mode):
    raw = make_png(mode)
    check_preview(raw, require_visible=True)
    validate_provider_preview(raw, require_visible=True)
    assert gallery_png(raw, False) == raw
    with Image.open(io.BytesIO(gallery_png(raw, True))) as im:
        assert im.width <= 320 and im.height <= 224
    encoded = base64.b64encode(raw).decode("ascii")
    if mode == "RGB":
        with pytest.raises(HTTPException) as caught:
            strict_render_png(encoded, (512, 360))
        assert caught.value.status_code == 502
    else:
        strict_render_png(encoded, (512, 360))


def test_generated_and_gallery_reject_trailing_bytes_and_corrupt_crc():
    raw = make_png()
    bad = bytearray(raw)
    bad[-1] ^= 1
    for mutated in (raw + b"TRAILING_NON_PNG", bytes(bad), raw[:-12]):
        with pytest.raises(InvalidDelivery):
            check_preview(mutated, require_visible=True)
        with pytest.raises(HTTPException) as caught:
            gallery_png(mutated, False)
        assert caught.value.status_code == 502


@pytest.mark.parametrize("mode,size,color", [
    ("RGB", (511, 360), (40, 70, 120)),
    ("RGBA", (1024, 768), (40, 70, 120, 255)),
    ("L", (987, 654), 128),
    ("P", (900, 900), 7),
    ("I;16", (50, 70), 2048),
])
def test_generated_preview_presentation_accepts_ordinary_png(mode, size, color):
    raw = make_png(mode, size, color)
    check_preview(raw, require_visible=True)
    assert gallery_png(raw, False) == raw


def test_generated_preview_rejects_invisible_alpha_and_existing_decode_budget():
    with pytest.raises(InvalidDelivery):
        check_preview(make_png("RGBA", color=(0, 0, 0, 0)), require_visible=True)
    # Very compressible PNG can still exceed the existing protected gallery
    # pixel envelope; encoded byte length alone is not a safe memory bound.
    raw = make_png("L", (4097, 4096), 128)
    with pytest.raises(InvalidDelivery):
        check_preview(raw, require_visible=True)
    # Palette transparency must not bypass the visible-preview check.
    palette = Image.new("P", (32, 32), 0)
    blob = io.BytesIO()
    palette.save(blob, format="PNG", transparency=0)
    with pytest.raises(InvalidDelivery):
        check_preview(blob.getvalue(), require_visible=True)


class DB:
    async def check_schema(self):
        pass

    async def dispose(self):
        pass


class Identity:
    async def resolve(self, _request):
        return SimpleNamespace(
            nt="tester", team_id="test-workspace", can_read=True, can_edit=True
        )


def test_json_body_timeout_disconnect_and_release_without_limiting_handler(monkeypatch):
    monkeypatch.setattr(app_module, "JSON_RECEIVE_TIMEOUT_SECONDS", 0.025)
    calls = []
    router = APIRouter()

    @router.post("/api/workbench/v1/job/detail")
    async def route(request: Request):
        calls.append(await request.json())
        # Body deadline must not bound a legitimate long-running handler.
        if calls[-1].get("slow"):
            await asyncio.sleep(0.05)
        return {"code": 0, "message": "Success", "data": {}}

    app = app_module.create_workbench_app(
        DB(), origin="http://127.0.0.1", identity=Identity(), routers=[router]
    )
    headers = {"Authorization": "Bearer valid-test-token", "Content-Type": "application/json"}

    async def scenario():
        # A client sending a little data every interval must not reset the wall deadline.
        async def drip():
            for part in (b"{", b" ", b" ", b" ", b"}"):
                yield part
                await asyncio.sleep(0.014)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            stalled = await client.post(
                "/api/workbench/v1/job/detail", content=drip(), headers=headers
            )
            assert stalled.status_code == 408 and stalled.json()["code"] == 408
            assert not calls
            success = await client.post(
                "/api/workbench/v1/job/detail", json={"slow": True}, headers=headers
            )
            assert success.status_code == 200 and calls == [{"slow": True}]

        scope = {
            "type": "http",
            "path": "/api/workbench/v1/job/detail",
            "method": "POST",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "state": {},
            "query_string": b"",
        }
        parts = iter(
            (
                {"type": "http.request", "body": b"{", "more_body": True},
                {"type": "http.disconnect"},
            )
        )
        received = []

        async def receive():
            return next(parts)

        async def send(item):
            received.append(item)

        # Repeat more times than the public body lane, proving disconnect releases each slot.
        for _ in range(20):
            parts = iter(
                (
                    {"type": "http.request", "body": b"{", "more_body": True},
                    {"type": "http.disconnect"},
                )
            )
            await app(dict(scope, state={}), receive, send)
        assert not received
        assert calls == [{"slow": True}]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (
                await client.post("/api/workbench/v1/job/detail", json={}, headers=headers)
            ).status_code == 200

    asyncio.run(scenario())


def test_public_body_lane_cannot_starve_callback_lane(monkeypatch):
    monkeypatch.setattr(app_module, "JSON_RECEIVE_QUEUE_SECONDS", 0.01)

    async def scenario():
        calls = []

        async def downstream(scope, receive, send):
            message = await receive()
            calls.append((scope["path"], json.loads(message["body"])))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        network = SimpleNamespace(resolve=lambda *_: "text")
        callback = "/api/workbench/v1/internal/job-callback"
        path = "/api/workbench/v1/job/detail"
        boundary = app_module.WorkbenchBoundary(
            downstream,
            origin="http://127.0.0.1",
            identity=Identity(),
            routes=[callback, path],
            callback_keys=network,
        )

        for _ in range(16):
            await boundary.json_slots.acquire()

        async def call(route):
            sent = []

            async def receive():
                return {"type": "http.request", "body": b"{}", "more_body": False}

            async def send(item):
                sent.append(item)

            headers = [(b"content-type", b"application/json")]
            if route == path:
                headers.append((b"authorization", b"Bearer valid-test-token"))
            await boundary(
                {
                    "type": "http",
                    "method": "POST",
                    "path": route,
                    "headers": headers,
                    "state": {},
                    "query_string": b"",
                },
                receive,
                send,
            )
            return sent[0]["status"]

        assert await call(path) == 429
        assert await call(callback) == 200
        assert calls == [(callback, {})]
        for _ in range(16):
            boundary.json_slots.release()
        assert await call(path) == 200

    asyncio.run(scenario())


def test_boundary_envelope_and_auth_before_body():
    router = APIRouter()
    identity = BoundaryIdentity()

    @router.post("/api/workbench/v1/test/echo")
    async def echo(request: Request):
        return {"code": 0, "message": "Success", "data": await request.json()}

    @router.post("/api/workbench/v1/test/conflict")
    async def conflict():
        raise HTTPException(409, "Conflicting revision.")

    @router.post("/api/workbench/v1/job/create")
    async def upload(request: Request):
        return {"code": 0, "message": "Success", "data": len(await request.body())}

    app = create_workbench_app(
        BoundaryDatabase(), origin="http://127.0.0.1", identity=identity, routers=[router]
    )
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


def test_composed_canonical_route_inventory_matches_current_contract():
    import json
    from pathlib import Path

    from workshop_api.app import identity_dependency
    from workshop_api.generation_routes import generation_router
    from workshop_api.generation_service import GenerationService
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
        for p in paths("Workshop_Platform_API_v2.4.openapi.json")
        if p.startswith("/api/workbench/v1/")
    }
    db = BoundaryDatabase()
    identity = OfficialIdentityAdapter(db, None)
    storage = SimpleNamespace(bucket="test-bucket")
    generation = GenerationService(db, storage)
    app = create_workbench_app(
        db,
        origin="http://127.0.0.1",
        identity=identity,
        routers=[
            generation_router(generation, identity_dependency(identity)),
            create_metadata_router(db, identity, storage),
            create_editor_router(db, identity, storage, SimpleNamespace()),
            create_surface_cut_router(db, identity, storage, SimpleNamespace()),
            create_role_router(db, identity),
            create_team_router(db, identity),
            create_callback_router(generation),
        ],
    )
    # Schema inventory includes callback; ingress/middleware must keep it private.
    routes = {
        p: methods
        for p, methods in app.openapi()["paths"].items()
        if p.startswith("/api/workbench/v1/")
    }
    assert len(routes) == len(expected) == 38
    assert set(routes) == expected
    assert all(set(methods) == {"post"} for methods in routes.values())


class _IdentityClockDB:
    """Test-only DB clock boundary for verifier failures before role resolution."""

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def scalar(self, stmt):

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

    from workshop_api.app import create_workbench_app

    class Database:
        async def check_schema(self):
            return None

        async def dispose(self):
            return None

    class Identity:
        async def resolve(self, _request):
            return SimpleNamespace(
                nt="tester", team_id="test-workspace", can_read=True, can_edit=True
            )

    router = APIRouter()

    @router.post("/api/workbench/v1/test/fail")
    async def fail():
        raise RuntimeError("private diagnostic token=secret")

    @router.post("/api/workbench/v1/test/business")
    async def business():
        raise HTTPException(422, "Invalid model.")

    application = create_workbench_app(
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


@pytest.mark.parametrize(
    "receipt_key,views",
    [
        (None, {v: v for v in ("front", "back", "left", "right", "top", "bottom", "iso")}),
        ("receipt.json", {v: v for v in ("front", "back", "left", "right", "top", "bottom")}),
    ],
)
def test_worker_requires_callback_receipt_and_seven_allocated_views(receipt_key, views):
    from workshop_api.receipt_worker import CallbackWorkerBase

    service = SimpleNamespace(db=None, storage=None)
    worker = CallbackWorkerBase(service, object())
    claim = SimpleNamespace(
        values={"receipt_key": receipt_key, "preview_keys": views, "model_key": "model.glb"}
    )
    with pytest.raises(InvalidDelivery, match="requires a receipt and seven"):
        asyncio.run(worker.verify_manifest(claim, {"files": []}))
