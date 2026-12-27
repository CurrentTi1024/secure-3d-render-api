"""Cross-contract protected preview and bounded public JSON ingress regressions."""

import asyncio
import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import APIRouter, HTTPException, Request
from PIL import Image

from workshop_api import app as app_module
from workshop_api.generation_worker import InvalidDelivery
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


def test_generated_and_legacy_gallery_reject_trailing_bytes_and_corrupt_crc():
    raw = make_png()
    bad = bytearray(raw)
    bad[-1] ^= 1
    for mutated in (raw + b"TRAILING_NON_PNG", bytes(bad), raw[:-12]):
        with pytest.raises(InvalidDelivery):
            check_preview(mutated, require_visible=True)
        with pytest.raises(HTTPException) as caught:
            gallery_png(mutated, False)
        assert caught.value.status_code == 502


def test_generated_preview_rejects_wrong_dimensions_color_and_invisible_alpha():
    for raw in (
        make_png(size=(511, 360)),
        make_png("L", color=128),
        make_png("RGBA", color=(0, 0, 0, 0)),
    ):
        with pytest.raises(InvalidDelivery):
            check_preview(raw, require_visible=True)
    # Six-view legacy provider allowed transparent RGBA; do not fake visible geometry.
    check_preview(make_png("RGBA", color=(0, 0, 0, 0)), require_visible=False)


class DB:
    async def check_schema(self):
        pass

    async def dispose(self):
        pass


class Identity:
    async def resolve(self, _request):
        return SimpleNamespace(nt="tester", workspace_id="test-workspace", can_read=True, can_edit=True)


def test_json_body_timeout_disconnect_and_release_without_limiting_handler(monkeypatch):
    monkeypatch.setattr(app_module, "JSON_RECEIVE_TIMEOUT_SECONDS", 0.025)
    calls = []
    router = APIRouter()

    @router.post("/api/workbench/v1/job/detail")
    async def route(request: Request):
        calls.append(await request.json())
        # Body deadline must not bound a legitimate long-running handler.
        if calls[-1].get("slow"):
            await asyncio.sleep(.05)
        return {"code": 0, "message": "Success", "data": {}}

    app = app_module.create_v23_app(
        DB(), origin="http://127.0.0.1", identity=Identity(), routers=[router]
    )
    headers = {"Authorization": "Bearer valid-test-token", "Content-Type": "application/json"}

    async def scenario():
        # A client sending a little data every interval must not reset the wall deadline.
        async def drip():
            for part in (b'{', b' ', b' ', b' ', b'}'):
                yield part
                await asyncio.sleep(.014)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            stalled = await client.post("/api/workbench/v1/job/detail", content=drip(), headers=headers)
            assert stalled.status_code == 408 and stalled.json()["code"] == 408
            assert not calls
            success = await client.post("/api/workbench/v1/job/detail", json={"slow": True}, headers=headers)
            assert success.status_code == 200 and calls == [{"slow": True}]

        scope = {
            "type": "http", "path": "/api/workbench/v1/job/detail", "method": "POST",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "state": {}, "query_string": b"",
        }
        parts = iter((
            {"type": "http.request", "body": b"{", "more_body": True},
            {"type": "http.disconnect"},
        ))
        received = []

        async def receive():
            return next(parts)

        async def send(item):
            received.append(item)

        # Repeat more times than the public body lane, proving disconnect releases each slot.
        for _ in range(20):
            parts = iter((
                {"type": "http.request", "body": b"{", "more_body": True},
                {"type": "http.disconnect"},
            ))
            await app(dict(scope, state={}), receive, send)
        assert not received
        assert calls == [{"slow": True}]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.post("/api/workbench/v1/job/detail", json={}, headers=headers)).status_code == 200

    asyncio.run(scenario())


def test_public_body_lane_cannot_starve_callback_lane(monkeypatch):
    monkeypatch.setattr(app_module, "JSON_RECEIVE_QUEUE_SECONDS", 0.01)

    async def scenario():
        calls = []
        async def downstream(scope, receive, send):
            message = await receive()
            calls.append((scope["path"], json.loads(message["body"])))
            await send({"type":"http.response.start","status":200,"headers":[]})
            await send({"type":"http.response.body","body":b""})

        network = SimpleNamespace(resolve=lambda *_: "text")
        callback = "/api/workbench/v1/internal/job-callback"
        path = "/api/workbench/v1/job/detail"
        boundary = app_module.V23Boundary(
            downstream, origin="http://127.0.0.1", identity=Identity(),
            routes=[callback,path], callback_keys=network
        )

        for _ in range(16):
            await boundary.json_slots.acquire()

        async def call(route):
            sent = []
            async def receive():
                return {"type":"http.request","body":b"{}", "more_body":False}
            async def send(item):
                sent.append(item)
            headers = [(b"content-type",b"application/json")]
            if route == path:
                headers.append((b"authorization",b"Bearer valid-test-token"))
            await boundary({"type":"http","method":"POST","path":route,"headers":headers,
                            "state":{},"query_string":b""},receive,send)
            return sent[0]["status"]

        assert await call(path) == 429
        assert await call(callback) == 200
        assert calls == [(callback,{})]
        for _ in range(16):
            boundary.json_slots.release()
        assert await call(path) == 200

    asyncio.run(scenario())
