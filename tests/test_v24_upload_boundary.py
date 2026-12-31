"""Strict model multipart wire tests, separate from Image/Video contracts."""

import asyncio
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient

from workshop_api import v24_upload_boundary as boundary
from workshop_api.app import create_workbench_app


class DB:
    async def check_schema(self):
        pass

    async def dispose(self):
        pass


class Identity:
    async def resolve(self, _request):
        return SimpleNamespace(nt="tester", team_id="test-workspace", can_read=True, can_edit=True)


PATHS = list(boundary.FIELDS)
HEADERS = {"Authorization": "Bearer valid-test-token"}


def app_and_calls():
    router = APIRouter()
    calls = []

    async def upload(request: Request):
        async with request.form() as form:
            file = form["file"]
            raw = await file.read()
            calls.append(raw)
            return {
                "code": 0,
                "message": "Success",
                "data": {"name": form["name"], "sha": hashlib.sha256(raw).hexdigest()},
            }

    for path in PATHS:
        router.add_api_route(path, upload, methods=["POST"])
    return create_workbench_app(
        DB(), origin="http://127.0.0.1", identity=Identity(), routers=[router]
    ), calls


def fields(path, raw=b"glTF"):
    parts = [
        (b"name", "測試模型".encode(), None),
        (b"requestId", str(uuid4()).encode(), None),
        (b"mediaSha256", hashlib.sha256(raw).hexdigest().encode(), None),
        (b"file", raw, b"model.glb"),
    ]
    if path.endswith("/import"):
        parts += [(b"kind", b"single", None)]
    else:
        parts += [
            (b"vendorId", str(uuid4()).encode(), None),
            (b"categoryId", str(uuid4()).encode(), None),
        ]
    return parts


def encode(parts):
    body = bytearray()
    for name, value, filename in parts:
        body += b'--test-boundary\r\nContent-Disposition: form-data; name="' + name + b'"'
        if filename is not None:
            body += b'; filename="' + filename + b'"\r\nContent-Type: application/octet-stream'
        body += b"\r\n\r\n" + value + b"\r\n"
    return bytes(body + b"--test-boundary--\r\n")


def headers():
    return {**HEADERS, "Content-Type": "multipart/form-data; boundary=test-boundary"}


@pytest.mark.parametrize("path", PATHS)
def test_valid_and_invalid_parts(path):
    app, calls = app_and_calls()
    with TestClient(app) as client:
        valid = fields(path)
        result = client.post(path, content=encode(valid), headers=headers())
        assert result.status_code == 200
        assert result.json()["data"]["name"] == "測試模型"
        assert calls == [b"glTF"]
        invalid = [valid + [valid[i]] for i in (0, 2, 3)]
        invalid += [
            valid + [(b"unknown", b"value", None)],
            valid[:-1],
            [(b"name", b"\xff", None)] + valid[1:],
            [(b"name", b"bad\x00", None)] + valid[1:],
        ]
        for parts in invalid:
            response = client.post(path, content=encode(parts), headers=headers())
            assert response.status_code == 400, response.text
        body = encode(valid)
        for tampered in [
            b"junk" + body,
            body + b"junk",
            body[:-1],
            body.replace(b'name="name"', b'name="name"; name="name"', 1),
            body.replace(
                b"Content-Type: application/octet-stream",
                b"Content-Type: application/octet-stream\r\nContent-Type: application/octet-stream",
            ),
            body.replace(
                b'Content-Disposition: form-data; name="name"',
                b'Content-Disposition: form-data; name="name"\r\nContent-Disposition: form-data; name="name"',
            ),
        ]:
            response = client.post(path, content=tampered, headers=headers())
            assert response.status_code == 400, response.text
        assert calls == [b"glTF"]
        assert (
            client.post(
                path, content=body, headers={**headers(), "Content-Length": "1"}
            ).status_code
            == 400
        )


def test_asset_type_is_optional_only_for_library_and_cannot_be_duplicated():
    app, calls = app_and_calls()
    library, asset_import = PATHS[1], PATHS[0]
    with TestClient(app) as client:
        for asset_type in (b"robot", b"fab_static"):
            selected = (b"assetType", asset_type, None)
            valid = fields(library) + [selected]
            assert client.post(library, content=encode(valid), headers=headers()).status_code == 200
            assert client.post(library, content=encode(valid + [selected]), headers=headers()).status_code == 400
            assert client.post(asset_import, content=encode(fields(asset_import) + [selected]), headers=headers()).status_code == 400
        assert calls == [b"glTF", b"glTF"]


@pytest.mark.parametrize("path", PATHS)
def test_slow_body_disconnect_and_slot_release(path, monkeypatch):
    asyncio.run(check_slow_body_disconnect_and_slot_release(path, monkeypatch))


async def check_slow_body_disconnect_and_slot_release(path, monkeypatch):
    app, calls = app_and_calls()
    # A scripted disconnect is immediate; do not race it against Windows scheduler jitter.
    monkeypatch.setattr(boundary, "RECEIVE_TIMEOUT_SECONDS", 10)
    body = encode(fields(path))

    sent = []
    received = iter(
        [
            {"type": "http.request", "body": body[:16], "more_body": True},
            {"type": "http.disconnect"},
        ]
    )

    async def receive():
        return next(received)

    async def send(message):
        sent.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "http",
            "method": "POST",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers().items()],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 80),
        },
        receive,
        send,
    )
    assert not sent
    assert not calls

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Test the actual timeout separately with a deadline shorter than the full stream.
        monkeypatch.setattr(boundary, "RECEIVE_TIMEOUT_SECONDS", 0.025)

        # Feed a valid prefix, then stall (not an invalid preamble).
        async def stalled():
            for i in range(0, len(body), 3):
                yield body[i : i + 3]
                await asyncio.sleep(0.01)

        for _ in range(3):
            response = await client.post(path, content=stalled(), headers=headers())
            assert response.status_code == 504, response.text
        # Wait until the body iterator is entered before cancelling. A fixed short sleep
        # can race the timeout or cancel before the actual permit is acquired.
        monkeypatch.setattr(boundary, "RECEIVE_TIMEOUT_SECONDS", 10)
        entered = asyncio.Event()

        async def blocked():
            entered.set()
            await asyncio.Event().wait()
            yield b""  # pragma: no cover

        task = asyncio.create_task(client.post(path, content=blocked(), headers=headers()))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        async def split():
            for i in range(0, len(body), 3):
                yield body[i : i + 3]

        response = await client.post(path, content=split(), headers=headers())
        assert response.status_code == 200, response.text
        assert len(calls) == 1
