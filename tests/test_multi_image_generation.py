"""Ordered original-image bundles preserve the existing generation job contract."""

import asyncio
import base64
import hashlib
import io
import json
import zipfile
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image
from test_generation_schema122_pg import MemoryStore
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app, identity_dependency
from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_input import (
    MAX_IMAGE,
    MultiImageLimits,
    MultipartInput,
    configured_multi_image_limits,
    pack_multi_image,
)
from workshop_api.generation_routes import generation_router
from workshop_api.generation_service import GenerationService, Scope, row, run
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter


def image(fmt, size, rgb, *, exif=None):
    buffer = io.BytesIO()
    image = Image.new("RGB", size, rgb)
    image.save(buffer, format=fmt, **({"exif": exif} if exif else {}))
    return buffer.getvalue()


def mask(size, fill=255):
    buffer = io.BytesIO()
    Image.new("L", size, fill).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


def parts(rid=None, name="Multiple images"):
    # Second file uses a different true format, misleading uploaded suffix and
    # EXIF orientation. Server must use authenticated metadata, not filenames.
    exif = Image.Exif()
    exif[274] = 6
    files = [image("PNG", (3, 2), (20, 40, 90)), image("JPEG", (2, 3), (60, 20, 40), exif=exif)]
    views = [
        {"mediaSha256": hashlib.sha256(raw).hexdigest(), "width": 3, "height": 2, "maskBase64": mask((3, 2))}
        for raw in files
    ]
    return [
        ("requestId", (None, str(rid or uuid4()))),
        ("name", (None, name)),
        ("sourceType", (None, "image")),
        ("selection", ("metadata.json", json.dumps({"views": views}), "application/json")),
        ("file", ("x/../../unsafe.jpg", files[0], "image/jpeg")),
        ("file", ("misleading.png", files[1], "image/png")),
    ]


def parse(fields, limits=MultiImageLimits()):
    req = httpx.Request("POST", "http://test", files=fields)
    parser = MultipartInput(req.headers["Content-Type"], multi_image_limits=limits)
    try:
        body = req.read()
        for start in range(0, len(body), 37):
            parser.feed(body[start:start + 37])
        parser.finish()
        return parser
    except BaseException:
        parser.close()
        raise


def update_selection(fields, update):
    value = json.loads(fields[3][1][1])
    update(value)
    fields[3] = ("selection", ("metadata.json", json.dumps(value), "application/json"))


def test_config_defaults_and_strict_bounds(monkeypatch):
    monkeypatch.delenv("WORKSHOP_MULTI_IMAGE_ENABLED", raising=False)
    assert configured_multi_image_limits() is None
    monkeypatch.setenv("WORKSHOP_MULTI_IMAGE_ENABLED", "1")
    assert configured_multi_image_limits() == MultiImageLimits()
    monkeypatch.setenv("WORKSHOP_MULTI_IMAGE_MAX_IMAGES", "9")
    with pytest.raises(RuntimeError):
        configured_multi_image_limits()
    monkeypatch.setenv("WORKSHOP_MULTI_IMAGE_ENABLED", "yes")
    with pytest.raises(RuntimeError):
        configured_multi_image_limits()


def test_actual_ordered_png_jpeg_bundle_is_deterministic():
    fields = parts()
    results = []
    for _ in range(2):
        parser = parse(fields)
        try:
            assert parser.meta.multi_image and parser.meta.media_sha is None
            packed, size, meta = pack_multi_image(parser.meta, parser.files, MultiImageLimits())
            try:
                raw = packed.read()
                assert size == len(raw) and meta.media_sha == hashlib.sha256(raw).hexdigest()
                assert meta.fingerprint == parser.meta.fingerprint
                assert meta.selection_sha == hashlib.sha256(meta.selection_raw).hexdigest()
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    assert z.namelist() == ["000.png", "001.jpg"]
                    for i, (item, info) in enumerate(zip(meta.selection["views"], z.infolist(), strict=True)):
                        assert info.compress_type == zipfile.ZIP_STORED
                        assert info.date_time == (1980, 1, 1, 0, 0, 0)
                        assert z.read(info) == fields[4+i][1][1]
                        assert item["fileName"] == info.filename
                        assert item["mediaSha256"] == hashlib.sha256(z.read(info)).hexdigest()
                results.append((raw, meta.selection_raw, meta.media_sha))
            finally:
                packed.close()
        finally:
            parser.close()
    assert results[0] == results[1]


@pytest.mark.parametrize("case", ["disabled", "top-digest", "missing", "extra", "reordered", "duplicate", "after-file", "wrong-digest", "too-many", "too-many-pixels", "empty-file", "wrong-type"])
def test_invalid_multi_image_never_produces_a_complete_input(case):
    fields = parts()
    limits = MultiImageLimits()
    if case == "disabled":
        limits = None
    elif case == "top-digest":
        fields.insert(3, ("mediaSha256", (None, "a" * 64)))
    elif case == "missing":
        fields.pop()
    elif case == "extra":
        fields.append(fields[-1])
    elif case == "reordered":
        fields[-1], fields[-2] = fields[-2], fields[-1]
    elif case == "duplicate":
        update_selection(fields, lambda s: s["views"].__setitem__(1, s["views"][0]))
    elif case == "after-file":
        fields.insert(-1, ("name", (None, "bad")))
    elif case == "wrong-digest":
        update_selection(fields, lambda s: s["views"][1].__setitem__("mediaSha256", "a" * 64))
    elif case == "too-many":
        update_selection(fields, lambda s: s["views"].extend([s["views"][0]] * 7))
    elif case == "too-many-pixels":
        limits = MultiImageLimits(max_pixels=16_777_216)
        update_selection(fields, lambda s: [v.update(width=4096, height=4096) for v in s["views"]])
    elif case == "empty-file":
        fields[-1] = ("file", ("empty.jpg", b"", "image/jpeg"))
    elif case == "wrong-type":
        fields[2] = ("sourceType", (None, "video"))
    with pytest.raises(HTTPException) as e:
        parse(fields, limits)
    assert e.value.status_code == 422


@pytest.mark.parametrize("case", ["bad-dimensions", "empty-mask", "nonbinary-mask", "fake-media"])
def test_packing_rechecks_decoded_images_and_masks(case):
    fields = parts()
    if case == "bad-dimensions":
        update_selection(fields, lambda s: s["views"][1].update(width=2, height=3))
    elif case == "empty-mask":
        update_selection(fields, lambda s: s["views"][1].update(maskBase64=mask((3, 2), 0)))
    elif case == "nonbinary-mask":
        update_selection(fields, lambda s: s["views"][1].update(maskBase64=mask((3, 2), 123)))
    else:
        bad = b"not a photo/zip"
        fields[-1] = ("file", ("fake.png", bad, "image/png"))
        update_selection(fields, lambda s: s["views"][1].update(mediaSha256=hashlib.sha256(bad).hexdigest()))
    parser = parse(fields)
    try:
        with pytest.raises(HTTPException) as e:
            pack_multi_image(parser.meta, parser.files, MultiImageLimits())
        assert e.value.status_code == 422
    finally:
        parser.close()


def test_media_byte_caps_before_decode(monkeypatch):
    # Lower the per-image bound only for this test to avoid large allocations.
    limits = MultiImageLimits(max_bytes=MAX_IMAGE)
    monkeypatch.setattr("workshop_api.generation_input.MAX_IMAGE", 32)
    with pytest.raises(HTTPException) as e:
        parse(parts(), limits)
    assert e.value.status_code == 413
    tiny = MultiImageLimits(max_bytes=80)
    monkeypatch.setattr("workshop_api.generation_input.MAX_IMAGE", 1024*1024)
    with pytest.raises(HTTPException) as e:
        parse(parts(), tiny)
    assert e.value.status_code == 413


def test_reject_trailing_data_after_closed_multipart():
    req = httpx.Request("POST", "http://test", files=parts())
    parser = MultipartInput(req.headers["Content-Type"], multi_image_limits=MultiImageLimits())
    try:
        parser.feed(req.read())
        with pytest.raises(HTTPException) as e:
            parser.feed(b"unexpected payload")
        assert e.value.status_code == 422
    finally:
        parser.close()


def test_http_multi_image_pg_job_manifest_and_idempotency(dsn):
    alembic(dsn, "upgrade", "head")
    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        team, actor = "multi_" + uuid4().hex, "test_nt"
        scope = Scope(actor, team, True, member_verified=True)
        store = MemoryStore()
        svc = GenerationService(db, store, callback_enabled=True, multi_image_limits=MultiImageLimits())

        async def verifier(token):
            return OfficialClaims(actor, "fixture-user-id") if token == "fixture-token" else None
        identity = OfficialIdentityAdapter(db, verifier)
        app = create_workbench_app(db, origin="https://workbench.invalid", identity=identity,
            routers=[generation_router(svc, identity_dependency(identity))])
        try:
            async with db.transaction() as c:
                await run(c, """INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES(:t,:t,'[{"nt":"test_nt","username":"Test"}]'::jsonb,:actor)""", t=team, actor=actor)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url="https://workbench.invalid", headers={"Authorization": "Bearer fixture-token"}) as client:
                endpoint = "/api/workbench/v1/job/create"
                good = parts()
                created = await client.post(endpoint, files=good)
                assert created.status_code == 200, created.text
                receipt = created.json()["data"]
                assert receipt["attemptNo"] == 1 and receipt["phase"] == "queued"
                jid = UUID(receipt["jobId"])
                assert (await client.post(endpoint, files=good)).json()["data"] == receipt
                conflict = list(good)
                update_selection(conflict, lambda s: s["views"].reverse())
                conflict[-1], conflict[-2] = conflict[-2], conflict[-1]
                assert (await client.post(endpoint, files=conflict)).json()["code"] == 409
                failed = parts(name="Wrong mask")
                update_selection(failed, lambda s: s["views"][1].update(maskBase64=mask((3, 2), 0)))
                assert (await client.post(endpoint, files=failed)).json()["code"] == 422
            async with db.transaction() as c:
                persisted = await row(c, "SELECT * FROM workbench.generation_jobs WHERE id=:id", id=jid)
                payload = persisted["input_payload"]
                assert persisted["input_state"] == "ready" and persisted["source_type"] == "image"
                assert payload["mediaKey"].endswith("/source.zip") and payload["mediaContentType"] == "application/zip"
                first = await row(c, "SELECT count(*) n FROM workbench.job_execute_log WHERE job_id=:id", id=jid)
                assert first["n"] == 1
                invalid = await row(c, "SELECT id,input_state FROM workbench.generation_jobs WHERE team_id=:t AND name='SINGLE-Wrong mask'", t=team)
                assert invalid["input_state"] == "pending"
                assert (await row(c, "SELECT count(*) n FROM workbench.job_execute_log WHERE job_id=:id", id=invalid["id"]))["n"] == 0
            zipbytes = store.objects[payload["mediaKey"]].data
            manifest = json.loads(store.objects[payload["selectionKey"]].data)
            assert hashlib.sha256(zipbytes).hexdigest() == payload["mediaSha256"]
            with zipfile.ZipFile(io.BytesIO(zipbytes)) as z:
                assert z.namelist() == [item["fileName"] for item in manifest["views"]]
            disabled = GenerationService(db, store, callback_enabled=True)
            assert (await disabled.detail(scope, jid))["paused"] is True
            assert (await svc.detail(scope, jid))["paused"] is False
            assert len(store.objects) == 2
        finally:
            await db.dispose()
    asyncio.run(scenario())
