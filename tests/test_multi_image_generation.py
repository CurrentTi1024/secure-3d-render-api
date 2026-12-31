"""Ordered original-image bundles preserve the existing generation job contract."""

import asyncio
import base64
import hashlib
import io
import json
import shutil
import struct
import subprocess
import zipfile
import zlib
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
    MAX_DURATION_US,
    MAX_IMAGE,
    MAX_MASK,
    MAX_MULTI_BYTES,
    MAX_MULTI_IMAGES,
    MAX_MULTI_PIXELS,
    MAX_VIDEO,
    FFprobeDecoder,
    MultiImageLimits,
    MultipartInput,
    configured_multi_image_limits,
    pack_multi_image,
    validate_image,
)
from workshop_api.generation_routes import generation_router
from workshop_api.generation_service import GenerationService, Scope, row, run
from workshop_api.media_policy import MediaPolicy
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router


def image(fmt, size, rgb, *, exif=None):
    buffer = io.BytesIO()
    image = Image.new("RGB", size, rgb)
    image.save(buffer, format=fmt, **({"exif": exif} if exif else {}))
    return buffer.getvalue()


def mask(size, fill=255):
    buffer = io.BytesIO()
    Image.new("L", size, fill).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


def parts(rid=None, name="Multiple images", *, count=2):
    # Second file uses a different true format, misleading uploaded suffix and
    # EXIF orientation. Server must use authenticated metadata, not filenames.
    exif = Image.Exif()
    exif[274] = 6
    files = [image("PNG", (3, 2), (20, 40, 90)), image("JPEG", (2, 3), (60, 20, 40), exif=exif)]
    files.extend(image("PNG", (3, 2), (n, 41, 91)) for n in range(2, count))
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
        *(("file", (f"{n}.png", raw, "image/png")) for n, raw in enumerate(files[2:], 2)),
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
    # Stale old environment variables do not override DBA-managed limits.
    monkeypatch.setenv("WORKSHOP_MULTI_IMAGE_MAX_IMAGES", "9")
    assert configured_multi_image_limits() == MultiImageLimits()
    monkeypatch.setenv("WORKSHOP_MULTI_IMAGE_ENABLED", "yes")
    with pytest.raises(RuntimeError):
        configured_multi_image_limits()



def padded_png(size, serial):
    """A real, decodable small PNG with a CRC-valid private ancillary chunk."""
    raw = image("PNG", (3, 2), (serial, 41, 91))
    payload = bytes(size-len(raw)-12)
    name = b"paDd"
    chunk = struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name+payload))
    value = raw[:-12] + chunk + raw[-12:]
    assert len(value) == size
    return value


def stream_boundary(files, *, multi, limits=None, image_max_bytes=None):
    views = [{"mediaSha256": hashlib.sha256(raw).hexdigest(), "width": 3, "height": 2,
              "maskBase64": mask((3,2))} for raw in files]
    fields = [("requestId",(None,str(uuid4()))),("name",(None,"Boundary")),
               ("sourceType",(None,"image"))]
    if not multi:
        fields.append(("mediaSha256",(None,views[0]["mediaSha256"])))
    selection = {"views":views} if multi else {k:v for k,v in views[0].items() if k!="mediaSha256"}
    fields.append(("selection",("selection.json",json.dumps(selection),"application/json")))
    fields.extend(("file",(f"{i}.png",raw,"image/png")) for i,raw in enumerate(files))
    request = httpx.Request("POST","http://fixture.invalid",files=fields)
    parser=MultipartInput(request.headers["Content-Type"],multi_image_limits=limits,image_max_bytes=image_max_bytes)
    try:
        for chunk in request.stream:
            for start in range(0,len(chunk),128*1024):
                parser.feed(chunk[start:start+128*1024])
        parser.finish()
        return parser
    except BaseException:
        parser.close()
        raise


def test_real_photo_and_aggregate_byte_limits():
    # The transport ceiling is independent from the business policy. Default
    # DB MB keys are decimal, not 1024-based MiB.
    assert MAX_IMAGE == 20_000_000
    assert MAX_MULTI_BYTES == 100*1024**2
    assert MAX_MULTI_IMAGES == 16
    assert MAX_MULTI_PIXELS == 128*1024**2
    assert (MAX_VIDEO,MAX_DURATION_US,MAX_MASK)==(200_000_000,180_000_000,2*1024**2)
    policy=MediaPolicy(10_000_000,200_000_000,16,180)
    cap=policy.image_max_bytes
    limits=policy.multi_limits(True)
    assert limits.max_images==16 and limits.max_bytes==104_857_600
    photo=padded_png(cap,1)
    single=stream_boundary([photo],multi=False,image_max_bytes=cap)
    try:
        assert single.size==cap
        assert validate_image(single.file,single.meta.selection)==("png","image/png")
    finally:
        single.close()
    overflow=padded_png(cap+1,2)
    with pytest.raises(HTTPException) as err:
        stream_boundary([overflow],multi=False,image_max_bytes=cap)
    assert err.value.status_code==413
    with pytest.raises(HTTPException) as err:
        stream_boundary([photo,overflow],multi=True,limits=limits,image_max_bytes=cap)
    assert err.value.status_code==413
    other=padded_png(cap,2)
    with pytest.raises(HTTPException) as err:
        stream_boundary([photo,other],multi=True,limits=MultiImageLimits(max_bytes=2*cap-1),image_max_bytes=cap)
    assert err.value.status_code==413
    # 16 real photos at exactly the independent 100 MiB aggregate limit.
    chunk=limits.max_bytes//16
    files=[padded_png(chunk,i) for i in range(16)]
    multi=stream_boundary(files,multi=True,limits=limits,image_max_bytes=cap)
    try:
        assert multi.size==limits.max_bytes
        packed,size,meta=pack_multi_image(multi.meta,multi.files,limits)
        try:
            assert limits.max_bytes<size<=limits.max_bytes+8192
            assert len(meta.selection["views"])==16
            with zipfile.ZipFile(packed) as archive:
                assert all(info.file_size==chunk for info in archive.infolist())
        finally:
            packed.close()
    finally:
        multi.close()
    files[-1]=padded_png(chunk+1,15)
    with pytest.raises(HTTPException) as err:
        stream_boundary(files,multi=True,limits=limits,image_max_bytes=cap)
    assert err.value.status_code==413


def test_actual_video_duration_cap(tmp_path):
    ffmpeg,ffprobe=shutil.which("ffmpeg"),shutil.which("ffprobe")
    assert ffmpeg and ffprobe, "FFmpeg/ffprobe release dependency"
    target=tmp_path/"source.mp4"
    subprocess.run([ffmpeg,"-v","error","-f","lavfi","-i","testsrc2=size=64x64:rate=16",
                    "-t","2","-threads","1","-c:v","libx264","-pix_fmt","yuv420p","-bf","0",str(target)],check=True)
    metadata=json.loads(subprocess.check_output([ffprobe,"-v","error","-select_streams","v:0","-show_frames",
        "-show_entries","frame=best_effort_timestamp_time","-of","json",str(target)]))
    pts=[round(float(x["best_effort_timestamp_time"])*1_000_000) for x in metadata["frames"]]
    sel={"width":64,"height":64,"frameCount":len(pts),"masks":[
        {"frameIndex":i,"ptsUs":pts[i]-pts[0],"maskBase64":mask((64,64))} for i in range(16)]}
    decoder=FFprobeDecoder(ffprobe)
    with target.open("rb") as file:
        assert decoder(file,sel,max_duration_us=2_000_000,return_duration=True)==("mp4","video/mp4",2_000_000)
        with pytest.raises(HTTPException) as err:
            decoder(file,sel,max_duration_us=1_000_000)
        assert err.value.status_code==422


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
        fields = parts(count=17)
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
            routers=[generation_router(svc, identity_dependency(identity)),create_metadata_router(db,identity,multi_image_limits=MultiImageLimits())])
        try:
            async with db.transaction() as c:
                await run(c, """INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES(:t,:t,'[{"nt":"test_nt","username":"Test"}]'::jsonb,:actor)""", t=team, actor=actor)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url="https://workbench.invalid", headers={"Authorization": "Bearer fixture-token"}) as client:
                endpoint = "/api/workbench/v1/job/create"
                context = "/api/workbench/v1/access/context"
                assert (await client.post(context,json={})).json()["data"]["mediaLimits"] == {
                    "imageMaxBytes":10_000_000,"videoMaxBytes":200_000_000,"videoMaxSeconds":180,
                    "imageFileTypes":[{"mimeType":"image/jpeg","extensions":[".jpg",".jpeg"]},{"mimeType":"image/png","extensions":[".png"]}],
                    "videoFileTypes":[{"mimeType":"video/mp4","extensions":[".mp4"]},{"mimeType":"video/webm","extensions":[".webm"]}],
                    "interactiveRetryBaseSeconds":10}
                capabilities=(await client.post(context,json={})).json()["data"]["features"]
                assert capabilities["multiImageMaxImages"]==16
                assert capabilities["multiImageMaxBytes"]==104_857_600
                good = parts(count=16)
                invalid_count=await client.post(endpoint,files=parts(name="Too many",count=17))
                assert invalid_count.json()["code"]==422,invalid_count.text
                created = await client.post(endpoint, files=good)
                assert created.status_code == 200, created.text
                receipt = created.json()["data"]
                assert receipt["attemptNo"] == 1 and receipt["phase"] == "queued"
                jid = UUID(receipt["jobId"])
                assert (await client.post(endpoint, files=good)).json()["data"] == receipt
                conflict = list(good)
                update_selection(conflict, lambda s: s["views"].reverse())
                conflict[4:] = reversed(conflict[4:])
                assert (await client.post(endpoint, files=conflict)).json()["code"] == 409
                failed = parts(name="Wrong mask")
                update_selection(failed, lambda s: s["views"][1].update(maskBase64=mask((3, 2), 0)))
                assert (await client.post(endpoint, files=failed)).json()["code"] == 422
                # Change DB live without restarting the service; actual ASGI
                # parser enforces the new image cap and count.
                async with db.transaction() as c:
                    await run(c,"UPDATE workbench.common_configs SET config_value='1'::jsonb WHERE config_key='image_max_mb'")
                    await run(c,"UPDATE workbench.common_configs SET config_value='2'::jsonb WHERE config_key='multi_image_max_count'")
                    await run(c,"UPDATE workbench.common_configs SET config_value='10'::jsonb WHERE config_key='video_max_seconds'")
                updated=(await client.post(context,json={})).json()["data"]
                assert updated["mediaLimits"]["imageMaxBytes"]==1_000_000
                assert updated["mediaLimits"]["videoMaxSeconds"]==10
                assert updated["features"]["multiImageMaxImages"]==2
                assert updated["features"]["multiImageMaxBytes"]==2_000_000
                async with db.transaction() as c:
                    await run(c,"UPDATE workbench.common_configs SET config_value='false' WHERE config_key='multi_image_enabled'")
                    await run(c,"UPDATE workbench.common_configs SET config_value='25' WHERE config_key='interactive_retry_base_seconds'")
                disabled=(await client.post(context,json={})).json()["data"]
                assert not disabled["features"]["multiImageGeneration"]
                assert disabled["mediaLimits"]["interactiveRetryBaseSeconds"]==25
                assert (await client.post(endpoint,files=parts(name="DB disabled"))).json()["code"]==422
                assert (await svc.detail(scope,jid))["paused"] is True
                async with db.transaction() as c:
                    await run(c,"UPDATE workbench.common_configs SET config_value='true' WHERE config_key='multi_image_enabled'")
                assert (await client.post(context,json={})).json()["data"]["features"]["multiImageGeneration"]
                assert (await client.post(endpoint,files=parts(name="Overridden count",count=3))).json()["code"]==422
                over=parts(name="Oversized")
                raw=padded_png(1_000_001,8)
                over[4]=("file",("photo.png",raw,"image/png"))
                update_selection(over,lambda sel: sel["views"][0].update(mediaSha256=hashlib.sha256(raw).hexdigest()))
                assert (await client.post(endpoint,files=over)).json()["code"]==413
                single=[("requestId",(None,str(uuid4()))),("name",(None,"Oversized single")),("sourceType",(None,"image")),
                        ("mediaSha256",(None,hashlib.sha256(raw).hexdigest())),
                        ("selection",("selection.json",json.dumps({"width":3,"height":2,"maskBase64":mask((3,2))}),"application/json")),
                        ("file",("photo.png",raw,"image/png"))]
                assert (await client.post(endpoint,files=single)).json()["code"]==413
            async with db.transaction() as c:
                persisted = await row(c, "SELECT * FROM workbench.generation_jobs WHERE id=:id", id=jid)
                payload = persisted["input_payload"]
                assert persisted["input_state"] == "ready" and persisted["source_type"] == "image"
                assert payload["mediaKey"].endswith("/source.zip") and payload["mediaContentType"] == "application/zip"
                first = await row(c, "SELECT count(*) n FROM workbench.job_execute_log WHERE job_id=:id", id=jid)
                assert first["n"] == 1
                assert await row(c,"SELECT id FROM workbench.generation_jobs WHERE team_id=:t AND name='SINGLE-Too many'",t=team) is None
                invalid = await row(c, "SELECT id,input_state FROM workbench.generation_jobs WHERE team_id=:t AND name='SINGLE-Wrong mask'", t=team)
                assert invalid["input_state"] == "pending"
                assert (await row(c, "SELECT count(*) n FROM workbench.job_execute_log WHERE job_id=:id", id=invalid["id"]))["n"] == 0
            zipbytes = store.objects[payload["mediaKey"]].data
            manifest = json.loads(store.objects[payload["selectionKey"]].data)
            assert hashlib.sha256(zipbytes).hexdigest() == payload["mediaSha256"]
            with zipfile.ZipFile(io.BytesIO(zipbytes)) as z:
                assert len(manifest["views"])==16
                assert z.namelist() == [item["fileName"] for item in manifest["views"]]
            disabled = GenerationService(db, store, callback_enabled=True)
            assert (await disabled.detail(scope, jid))["paused"] is True
            assert (await svc.detail(scope, jid))["paused"] is False
            assert len(store.objects) == 2
        finally:
            await db.dispose()
    asyncio.run(scenario())


def test_policy_change_during_upload_blocks_enqueue_and_missing_policy_fails_closed(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)

        class ChangingStore(MemoryStore):
            async def put_file(self,bucket,key,file,content_type,sha256,size):
                result=await super().put_file(bucket,key,file,content_type,sha256,size)
                if key.endswith("/source.zip"):
                    async with db.transaction() as tx:
                        await run(tx,"UPDATE workbench.common_configs SET config_value='1'::jsonb WHERE config_key='image_max_mb'")
                return result

        store=ChangingStore()
        svc=GenerationService(db,store,callback_enabled=True,multi_image_limits=MultiImageLimits())
        async def verifier(token):
            return OfficialClaims("test_nt","fixture-user") if token=="fixture" else None
        identity=OfficialIdentityAdapter(db,verifier)
        app=create_workbench_app(db,origin="https://workbench.invalid",identity=identity,
            routers=[generation_router(svc,identity_dependency(identity)),create_metadata_router(db,identity,multi_image_limits=MultiImageLimits())])
        try:
            async with db.transaction() as tx:
                await run(tx,"""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES('TEAM','Team','[{"nt":"test_nt","username":"Test"}]','seed')""")
            from sqlalchemy.exc import IntegrityError
            for key,value in (("image_max_mb","21"),("video_max_mb","0"),("video_max_seconds","180.5"),
                              ("multi_image_max_count","true"),("multi_image_max_count","17")):
                with pytest.raises(IntegrityError):
                    async with db.transaction() as tx:
                        await run(tx,"UPDATE workbench.common_configs SET config_value=CAST(:v AS jsonb) WHERE config_key=:key",v=value,key=key)
            fields=parts(name="Policy race")
            raw=padded_png(1_000_001,8)
            fields[4]=("file",("angle.png",raw,"image/png"))
            update_selection(fields,lambda sel:sel["views"][0].update(mediaSha256=hashlib.sha256(raw).hexdigest()))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url="https://workbench.invalid",headers={"Authorization":"Bearer fixture"}) as client:
                response=await client.post("/api/workbench/v1/job/create",files=fields)
                assert response.json()["code"]==413,response.text
                async with db.transaction() as tx:
                    job=await row(tx,"SELECT id,input_state FROM workbench.generation_jobs WHERE name='SINGLE-Policy race'")
                    assert job["input_state"]=="pending"
                    assert (await row(tx,"SELECT count(*) n FROM workbench.job_execute_log WHERE job_id=:id",id=job["id"]))["n"]==0
                    op=await row(tx,"SELECT state,cleanup_keys FROM workbench.file_ops WHERE target_type='job_input' AND target_id=:id",id=job["id"])
                    assert op["state"]=="failed" and len(op["cleanup_keys"])==2
                    await run(tx,"DELETE FROM workbench.common_configs WHERE config_key='video_max_seconds'")
                assert (await client.post("/api/workbench/v1/access/context",json={})).json()["code"]==503
                assert (await client.post("/api/workbench/v1/job/create",files=parts(name="Missing policy"))).json()["code"]==503
        finally:
            await db.dispose()
    asyncio.run(scenario())


@pytest.mark.parametrize("previous,expected", [(8,16),(4,4)])
def test_count_migration_preserves_dba_override_and_expands_source_constraint(dsn, previous, expected):
    import psycopg

    alembic(dsn, "upgrade", "0017_asset_source_material")
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE workbench.common_configs SET config_value=%s::jsonb "
                     "WHERE config_group='workbench_policy' AND config_key='multi_image_max_count'",
                     (json.dumps(previous),))
    alembic(dsn, "upgrade", "head")
    aid, candidate = uuid4(), uuid4()
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute("SELECT config_value FROM workbench.common_configs "
                            "WHERE config_group='workbench_policy' AND config_key='multi_image_max_count'"
                            ).fetchone()[0] == expected
        for n in (16,2,7):
            conn.execute("UPDATE workbench.common_configs SET config_value=%s::jsonb "
                         "WHERE config_group='workbench_policy' AND config_key='multi_image_max_count'",
                         (json.dumps(n),))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE workbench.common_configs SET config_value='17'::jsonb "
                         "WHERE config_group='workbench_policy' AND config_key='multi_image_max_count'")
        files = [{"key":f"robotic_workshop/3d_workbench/TEAM/assets/{aid}/candidate/{candidate}/source/{n:03d}.png",
                  "bytes":1,"sha256":"a"*64,"contentType":"image/png","etag":"valid"}
                 for n in range(17)]
        for count, accepted in [(1,True),(8,True),(16,True),(17,False)]:
            assert conn.execute("SELECT workbench.valid_source_material(%s::jsonb,%s)",
                                (json.dumps({"type":"image","files":files[:count]}),aid)).fetchone()[0] is accepted
        assert conn.execute("SELECT col_description('workbench.assets'::regclass,attnum) "
                            "FROM pg_attribute WHERE attrelid='workbench.assets'::regclass "
                            "AND attname='source_material'").fetchone()[0].find("1..16")>=0

def test_live_media_type_configuration_and_browser_transport_policy(dsn):
    alembic(dsn, "upgrade", "head")
    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        team, actor = "types_" + uuid4().hex, "test_nt"
        store = MemoryStore()
        svc = GenerationService(db, store, callback_enabled=True, multi_image_limits=MultiImageLimits())

        async def verifier(token):
            return OfficialClaims(actor, "fixture-user-id") if token == "fixture-token" else None
        identity = OfficialIdentityAdapter(db, verifier)
        app = create_workbench_app(db, origin="https://workbench.invalid", identity=identity,
            routers=[generation_router(svc, identity_dependency(identity)),
                     create_metadata_router(db,identity,multi_image_limits=MultiImageLimits())])
        try:
            async with db.transaction() as c:
                await run(c, """INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES(:t,:t,'[{"nt":"test_nt","username":"Test"}]'::jsonb,:actor)""", t=team, actor=actor)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url="https://workbench.invalid", headers={"Authorization":"Bearer fixture-token"}) as client:
                context="/api/workbench/v1/access/context"
                endpoint="/api/workbench/v1/job/create"
                before=(await client.post(context,json={})).json()["data"]
                assert before["runtimeLimits"] == {"promptCheckTimeoutMs":390000,"editorFrameTimeoutMs":75000,"editorSaveTimeoutMs":240000}
                async with db.transaction() as c:
                    await run(c,"UPDATE workbench.common_configs SET config_value=CAST(:v AS jsonb) WHERE config_key='image_file_types'",v='["image/png"]')
                    await run(c,"UPDATE workbench.common_configs SET config_value=CAST(:v AS jsonb) WHERE config_key='video_file_types'",v='["video/webm"]')
                    await run(c,"UPDATE workbench.common_configs SET config_value='900'::jsonb WHERE config_key='prompt_check_timeout_seconds'")
                    await run(c,"UPDATE workbench.common_configs SET config_value='300'::jsonb WHERE config_key IN ('editor_frame_timeout_seconds','editor_save_timeout_seconds')")
                after=(await client.post(context,json={})).json()["data"]
                assert after["mediaLimits"]["imageFileTypes"]==[{"mimeType":"image/png","extensions":[".png"]}]
                assert after["mediaLimits"]["videoFileTypes"]==[{"mimeType":"video/webm","extensions":[".webm"]}]
                assert after["runtimeLimits"] == {"promptCheckTimeoutMs":990000,"editorFrameTimeoutMs":315000,"editorSaveTimeoutMs":450000}
                blocked=await client.post(endpoint,files=parts(name="Mixed rejected"))
                assert blocked.json()["code"]==422, blocked.text
                assert "file type is not enabled" in blocked.json()["message"]
                assert not store.objects
                async with db.transaction() as c:
                    await run(c,"UPDATE workbench.common_configs SET config_value=CAST(:v AS jsonb) WHERE config_key='image_file_types'",v='["image/jpeg","image/png"]')
                accepted=await client.post(endpoint,files=parts(name="Mixed accepted"))
                assert accepted.json()["data"]["phase"]=="queued", accepted.text
            import psycopg
            with psycopg.connect(dsn, autocommit=True) as c:
                for val in ('[]','["image/png","image/png"]','["video/webm"]','"image/png"','{}'):
                    with pytest.raises(psycopg.errors.CheckViolation):
                        c.execute("UPDATE workbench.common_configs SET config_value=%s::jsonb WHERE config_key='image_file_types'",(val,))
        finally:
            await db.dispose()
    asyncio.run(scenario())

def test_operator_policy_seed_does_not_overwrite_existing_dba_values(dsn):
    import psycopg
    alembic(dsn, "upgrade", "0020_runtime_policies")
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("UPDATE workbench.common_configs SET config_value='12'::jsonb,updated_by='dba' WHERE config_key='image_max_mb'")
        c.execute("UPDATE workbench.job_runtime_config SET max_active=5,updated_by='dba' WHERE scope='global'")
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT config_value,updated_by FROM workbench.common_configs WHERE config_key='image_max_mb'").fetchone()==(12,"dba")
        assert c.execute("SELECT max_active,updated_by FROM workbench.job_runtime_config WHERE scope='global'").fetchone()==(5,"dba")
        assert c.execute("SELECT config_value,is_active FROM workbench.common_configs WHERE config_key='image_video_max_dispatch_retries'").fetchone()==(3,True)
        for key,value in (("text_max_dispatch_retries",1),("text_dispatch_retry_base_seconds",60),("text_dispatch_retry_max_seconds",60),("text_generation_timeout_seconds",1800)):
            assert c.execute("SELECT config_value,is_active FROM workbench.common_configs WHERE config_key=%s",(key,)).fetchone()==(value,True)
        assert c.execute("SELECT count(*) FROM workbench.common_configs WHERE config_key IN ('reconcile_after_seconds','reconcile_interval_seconds','busy_base_seconds','busy_max_seconds') AND NOT is_active").fetchone()[0]==4
        assert c.execute("SELECT count(*) FROM workbench.common_configs WHERE is_active AND config_group IN ('workbench_policy','job_policy','maintenance')").fetchone()[0]==30
        assert c.execute("SELECT count(*) FROM workbench.common_configs WHERE is_active AND config_group IN ('workbench_policy','job_policy','maintenance') AND (remark IS NULL OR btrim(remark)='')").fetchone()[0]==0
