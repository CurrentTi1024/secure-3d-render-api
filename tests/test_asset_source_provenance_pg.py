"""Asset provenance through real PG generation, callback, retention and exact-key GC."""

import asyncio
import base64
import hashlib
import io
import json
import os
import zipfile
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from minio import Minio
from test_generation_schema122_pg import MemoryStore, glb, png
from test_multi_image_generation import image, mask, parts
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app, identity_dependency
from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_input import MultiImageLimits, digest
from workshop_api.generation_routes import generation_router
from workshop_api.generation_service import (
    GenerationService,
    Scope,
    row,
    run,
    schedule_generation_gc,
)
from workshop_api.object_store import WorkbenchObjectStore
from workshop_api.platform.file_ops import commit, register_key, reserve
from workshop_api.platform.garbage import _collect
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.v24_callback import apply_callback
from workshop_api.v24_generation_worker import GenerationV24Worker


class FixtureStore(MemoryStore):
    async def put_bytes(self, bucket, key, data, content_type):
        return await self.put_file(
            bucket,
            key,
            io.BytesIO(data),
            content_type,
            hashlib.sha256(data).hexdigest(),
            len(data),
        )

    async def open_verified_file(self, bucket, key, sha256, size, content_type):
        await self.verify(bucket, key, sha256, size, content_type)
        return io.BytesIO((await self.get(bucket, key, size)).data)

    async def aclose(self):
        pass


@asynccontextmanager
async def storage(kind):
    if kind == "memory":
        yield FixtureStore()
        return
    endpoint = os.getenv("WORKSHOP_V23_TEST_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("Set WORKSHOP_V23_TEST_S3_ENDPOINT for isolated S3/MinIO tests.")
    uri = urlsplit(endpoint)
    assert (
        uri.hostname in {"127.0.0.1", "::1"}
        and uri.scheme == "http"
        and not uri.path.strip("/")
    )
    user = os.environ["WORKSHOP_V23_TEST_S3_USER"]
    password = os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"]
    bucket = "source-provenance-" + uuid4().hex
    client = Minio(uri.netloc, access_key=user, secret_key=password, secure=False)
    client.make_bucket(bucket)
    store = WorkbenchObjectStore.configure(
        endpoint=endpoint,
        bucket=bucket,
        access_key=user,
        secret_key=password,
        region="us-east-1",
        allow_loopback_http=True,
    )
    try:
        yield store
    finally:
        await store.aclose()
        for obj in client.list_objects(bucket, recursive=True):
            client.remove_object(bucket, obj.object_name)
        client.remove_bucket(bucket)


def media_parts(kind, tmp_path, name, *, count=2):
    if kind == "multi":
        fields = parts(name=name, count=count)
        mimes = ["image/png", "image/jpeg"] + ["image/png"] * (count-2)
        return fields, [(field[1][1], mime) for field, mime in zip(fields[-count:], mimes, strict=True)]
    if kind == "single":
        raw = image("PNG", (3, 2), (20, 40, 90))
        selection = {"width": 3, "height": 2, "maskBase64": mask((3, 2))}
        original = [(raw, "image/png")]
        mime, suffix = "image/png", "png"
    else:
        assert kind == "video"
        originals=[(image("PNG",(3,2),(i,41,91)),"image/png") for i in range(16)]
        selection={"propagationId":str(uuid4()),"width":3,"height":2,"frameCount":40,
                   "views":[{"frameIndex":i*2,"ptsUs":i*40_000,"mediaSha256":hashlib.sha256(raw).hexdigest(),
                             "maskBase64":mask((3,2))} for i,(raw,_) in enumerate(originals)]}
        fields=[("requestId",(None,str(uuid4()))),("name",(None,name)),("sourceType",(None,"video")),
                ("selection",(None,json.dumps(selection),"application/json"))]
        fields.extend(("file",(f"{i:03d}.png",raw,mime)) for i,(raw,mime) in enumerate(originals))
        return fields,originals
    return [
        ("requestId", (None, str(uuid4()))),
        ("name", (None, name)),
        ("sourceType", (None, "video" if kind == "video" else "image")),
        ("mediaSha256", (None, hashlib.sha256(raw).hexdigest())),
        ("selection", (None, json.dumps(selection), "application/json")),
        ("file", ("source." + suffix, raw, mime)),
    ], original


async def grant(db, worker, jid, source):
    claim = await worker.claim()
    assert claim.values["job_id"] == jid
    payload = worker.payload(claim)
    assert await worker.mark_sent(claim, payload)
    ids = {
        "requestId": payload["requestId"],
        "dispatchId": payload["dispatchId"],
        "executionId": str(uuid4()),
    }
    event = {
        **ids,
        "event": "claim",
        "requestSha256": digest({k: v for k, v in payload.items() if k != "dispatchId"}),
    }
    ack = await apply_callback(db, event, source_scope=source)
    assert ack["granted"] and await apply_callback(db, event, source_scope=source) == ack
    return claim, payload, ids


async def deliver(store, payload, ids):
    files = []
    for key, mime, data in [
        (payload["output"]["modelKey"], "model/gltf-binary", glb()),
        *(
            (key, "image/png", png((512, 360), "RGB"))
            for key in payload["output"]["views"].values()
        ),
    ]:
        await store.put_bytes(store.bucket, key, data, mime)
        files.append(
            {
                "key": key,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "contentType": mime,
            }
        )
    return {**ids, "event": "succeeded", "files": files}


async def asset_record(db, attempt):
    async with db.transaction() as c:
        return await row(
            c,
            "SELECT id,state,revision,is_deleted,file_manifest,source_material FROM workbench.assets WHERE attempt_id=:id",
            id=attempt,
        )


async def collect_now(db, store, *, discard=False):
    await schedule_generation_gc(
        db, retry_hours=24, receipt_days=30, discarded_days=0 if discard else 90
    )
    async with db.transaction() as c:
        await run(
            c,
            "UPDATE workbench.file_ops SET created_at=clock_timestamp()-interval '3 days', updated_at=clock_timestamp()-interval '2 days' WHERE state IN ('committed','failed')",
        )
    _, errors = await _collect(db, store, 1)
    assert errors == 0


@pytest.mark.parametrize("backend", ["memory", "s3"])
@pytest.mark.parametrize("kind", ["text", "single", "multi", "multi-16", "video", "multi-discard"])
def test_asset_source_snapshot_pg(dsn, tmp_path, backend, kind):
    alembic(dsn, "upgrade", "head")
    discard = kind == "multi-discard"
    count = 16 if kind == "multi-16" else 2
    kind = "multi" if discard or kind == "multi-16" else kind

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        async with storage(backend) as store:
            actor, team = "member", "TEAM"
            scope = Scope(actor, team, True, member_verified=True)
            source = "text" if kind == "text" else "image_video"
            svc = GenerationService(
                db,
                store,
                callback_enabled=True,
                text_enabled=True,
                text_callback_enabled=True,
                multi_image_limits=MultiImageLimits(),
            )
            worker = GenerationV24Worker(svc, object(), scope=source)
            if discard:
                # A provider success can be accepted before a photo copy faults.
                # Interrupt the second mask PUT once; the first must not become visible or leak.
                class FaultOnce:
                    def __init__(self, inner):
                        self.inner = inner
                        self.failed = False

                    def __getattr__(self, name):
                        return getattr(self.inner, name)

                    async def put_file(self, bucket, key, file, content_type, sha256, size):
                        if not self.failed and key.endswith("/source/001.mask.png"):
                            self.failed = True
                            raise OSError("Fixture interrupted second paired mask copy.")
                        return await self.inner.put_file(
                            bucket, key, file, content_type, sha256, size
                        )

                worker.storage = FaultOnce(store)

            async def verify(token):
                return OfficialClaims(actor, "test-user") if token == "token" else None

            identity = OfficialIdentityAdapter(db, verify)
            app = create_workbench_app(
                db,
                origin="https://workbench.invalid",
                identity=identity,
                routers=[
                    generation_router(svc, identity_dependency(identity)),
                    create_metadata_router(db, identity, store),
                ],
            )
            try:
                async with db.transaction() as c:
                    await run(
                        c,
                        """INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                        VALUES(:t,:t,'[{"nt":"member","username":"Member"}]'::jsonb,:actor)""",
                        t=team,
                        actor=actor,
                    )
                    await run(
                        c,
                        "UPDATE workbench.job_runtime_config SET max_active=4,admission_open=true",
                    )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://workbench.invalid",
                    headers={"Authorization": "Bearer token"},
                ) as client:
                    prompt = "Final confirmed robot fixture — 100 mm.\nNo interview history."
                    if kind == "text":
                        created = await svc.create_text(
                            scope, uuid4(), "Provenance", prompt, {"format": "glb"}
                        )
                        originals = []
                    else:
                        fields, originals = media_parts(kind, tmp_path, "Provenance", count=count)
                        response = await client.post(
                            "/api/workbench/v1/job/create", files=fields
                        )
                        assert response.json()["code"] == 0, response.text
                        created = response.json()["data"]
                    jid = UUID(created["jobId"])
                    # Failed first attempt; a retry must use the same stored logical input.
                    old, old_payload, old_ids = await grant(db, worker, jid, source)
                    failed = {
                        **old_ids,
                        "event": "failed",
                        "errorCode": "GENERATION_FAILED",
                        "errorMessage": "Fixture failure.",
                    }
                    ack = await apply_callback(db, failed, source_scope=source)
                    assert await apply_callback(db, failed, source_scope=source) == ack
                    assert (await asset_record(db, old.id))["source_material"] is None
                    retry = await svc.retry(scope, jid, uuid4(), 1)
                    assert retry["attemptNo"] == 2
                    current, payload, ids = await grant(db, worker, jid, source)
                    assert current.id != old.id
                    with pytest.raises(HTTPException) as err:
                        await apply_callback(
                            db,
                            {
                                **old_ids,
                                "event": "succeeded",
                                "files": (await deliver(store, old_payload, old_ids))["files"],
                            },
                            source_scope=source,
                        )
                    assert err.value.status_code == 409
                    terminal = await deliver(store, payload, ids)
                    ack = await apply_callback(db, terminal, source_scope=source)
                    assert await apply_callback(db, terminal, source_scope=source) == ack
                    assert await worker.tick()
                    if discard:
                        partial = await asset_record(db, current.id)
                        assert (
                            partial["state"] == "staging" and partial["source_material"] is None
                        )
                        async with db.transaction() as c:
                            failed_copy = await row(
                                c,
                                "SELECT cleanup_keys FROM workbench.file_ops WHERE target_type='asset' AND target_id=:id AND state='failed'",
                                id=partial["id"],
                            )
                            abandoned = set(failed_copy["cleanup_keys"])
                            assert len(abandoned) == 4
                            await run(
                                c,
                                "UPDATE workbench.job_execute_log SET due_at=clock_timestamp() WHERE id=:id",
                                id=current.id,
                            )
                        assert await worker.tick()
                    saved = await asset_record(db, current.id)
                    assert saved["state"] == "pending_review"
                    snapshot = saved["source_material"]
                    if kind == "text":
                        assert snapshot == {"type": "text", "prompt": prompt}
                    else:
                        assert (
                            set(snapshot) == {"type", "files"} and snapshot["type"] == "image"
                        )
                        assert len(snapshot["files"]) == len(originals)
                        for desc, (original, mime) in zip(snapshot["files"], originals):
                            assert set(desc) == {
                                "key",
                                "bytes",
                                "sha256",
                                "contentType",
                                "etag",
                                "mask",
                            }
                            assert f"/assets/{saved['id']}/candidate/" in desc["key"]
                            assert "/source/" in desc["key"]
                            assert "mask" not in desc["key"] and desc["contentType"] == mime
                            assert desc["bytes"] == len(original)
                            assert desc["sha256"] == hashlib.sha256(original).hexdigest()
                            assert (
                                await store.get(store.bucket, desc["key"], len(original))
                            ).data == original
                            nested=desc["mask"]
                            mask_bytes=base64.b64decode(mask((3,2)))
                            assert set(nested)=={"key","bytes","sha256","contentType","etag"}
                            assert nested["key"]==desc["key"].rsplit(".",1)[0]+".mask.png"
                            assert nested["contentType"]=="image/png" and nested["sha256"]==hashlib.sha256(mask_bytes).hexdigest()
                            assert nested["bytes"]==len(mask_bytes)
                            assert (await store.get(store.bucket,nested["key"],nested["bytes"])).data==mask_bytes
                    assert await apply_callback(db, terminal, source_scope=source) == ack
                    assert (await asset_record(db, current.id))["source_material"] == snapshot
                    await svc.decide(scope, jid, 2, uuid4(), "discard" if discard else "save")
                    async with db.transaction() as c:
                        job = await row(
                            c,
                            "SELECT input_payload FROM workbench.generation_jobs WHERE id=:id",
                            id=jid,
                        )
                    if kind == "video":
                        payload=job["input_payload"]
                        assert payload["mediaContentType"]=="application/zip" and payload["mediaKey"].endswith("/source.zip")
                        assert payload["selectionKey"].endswith("/selection.json")
                        with zipfile.ZipFile(io.BytesIO((await store.get(store.bucket,payload["mediaKey"],1024**2)).data)) as z:
                            assert z.namelist()==[f"{i:03d}.png" for i in range(16)]
                            assert [z.read(n) for n in z.namelist()]==[raw for raw,_ in originals]
                        data=json.loads((await store.get(store.bucket,payload["selectionKey"],1024**2)).data)
                        assert len(data["views"])==16 and "masks" not in data
                    await collect_now(db, store, discard=discard)
                    if kind != "text":
                        for field in ("mediaKey", "selectionKey"):
                            with pytest.raises(FileNotFoundError):
                                await store.get(
                                    store.bucket, job["input_payload"][field], 1024**2
                                )
                        async with db.transaction() as c:
                            assert (
                                await row(
                                    c,
                                    "SELECT input_state FROM workbench.generation_jobs WHERE id=:id",
                                    id=jid,
                                )
                            )["input_state"] == "deleted"
                    if discard:
                        for desc in snapshot["files"]:
                            for item in (desc,desc["mask"]):
                                assert item["key"] not in abandoned
                                with pytest.raises(FileNotFoundError):
                                    await store.get(store.bucket,item["key"],item["bytes"])
                        for key in abandoned:
                            with pytest.raises(FileNotFoundError):
                                await store.get(store.bucket, key, 1024**2)
                        discarded = await asset_record(db, current.id)
                        assert (
                            discarded["state"] == "discarded"
                            and discarded["source_material"] is None
                        )
                        return
                    # Real file-op transaction replaces model manifest only; source
                    # provenance must remain outside retired model keys.
                    aid = saved["id"]
                    root = f"robotic_workshop/3d_workbench/{team}/assets/{aid}"
                    async with db.transaction() as c:
                        op = await reserve(
                            c,
                            target_type="asset",
                            target_id=aid,
                            actor=actor,
                            request_id=uuid4(),
                            fingerprint="f" * 64,
                            expected_revision=0,
                            bucket=store.bucket,
                            root=root,
                        )
                    manifest = json.loads(json.dumps(saved["file_manifest"]))
                    old_manifest = saved["file_manifest"]
                    for item in [manifest["model"], *manifest["views"].values()]:
                        previous_key = item["key"]
                        key = op.prefix + "/" + previous_key.rsplit("/", 1)[1]
                        original = (
                            await store.get(store.bucket, previous_key, item["bytes"])
                        ).data
                        await register_key(db, op, key)
                        item["key"] = key
                        item["etag"] = await store.put_bytes(
                            store.bucket, key, original, item["contentType"]
                        )
                    async with db.transaction() as c:
                        await run(
                            c,
                            """UPDATE workbench.assets SET file_manifest=CAST(:m AS jsonb), revision=revision+1 WHERE id=:id""",
                            m=json.dumps(manifest),
                            id=aid,
                        )
                        await commit(c, op, previous=old_manifest, current=manifest)
                    await collect_now(db, store)
                    assert (await asset_record(db, current.id))["source_material"] == snapshot
                    deleted = await client.post(
                        "/api/workbench/v1/asset/delete",
                        json={
                            "assetId": str(aid),
                            "requestId": str(uuid4()),
                            "expectedRevision": 1,
                        },
                    )
                    assert deleted.json()["code"] == 0, deleted.text
                    await collect_now(db, store, discard=True)
                    after = await asset_record(db, current.id)
                    assert after["is_deleted"] and after["source_material"] == snapshot
                    if kind in {"single", "multi", "video"}:
                        for desc, (raw, _) in zip(snapshot["files"], originals):
                            assert (
                                await store.get(store.bucket, desc["key"], len(raw))
                            ).data == raw
                            nested=desc["mask"]
                            assert (await store.get(store.bucket,nested["key"],nested["bytes"])).data==base64.b64decode(mask((3,2)))
            finally:
                await db.dispose()

    asyncio.run(scenario())


def test_source_material_migration_backfill_and_constraints(dsn):
    """Migrate existing Text assets without claiming unavailable historical photos."""
    import psycopg

    alembic(dsn, "upgrade", "0016_media_limits")
    aid, jid, eid, other = (uuid4() for _ in range(4))
    prompt = "Existing final prompt — not a chat transcript."

    def descriptor(key, mime):
        return {"key": key, "bytes": 1, "sha256": "a" * 64, "contentType": mime, "etag": "etag"}

    root = f"robotic_workshop/3d_workbench/TEAM/assets/{aid}"
    manifest = {
        "model": descriptor(root + "/model.glb", "model/gltf-binary"),
        "views": {
            view: descriptor(root + "/" + view + ".png", "image/png")
            for view in ("front", "back", "left", "right", "top", "bottom", "iso")
        },
        "extras": [],
        "dependencies": [],
    }
    with psycopg.connect(dsn) as conn:
        conn.execute("""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
            VALUES('TEAM','Team','[{"nt":"member","username":"Member"}]','member')""")
        conn.execute(
            """INSERT INTO workbench.generation_jobs(id,team_id,request_id,request_fingerprint,source_type,
            name,input_payload,input_state,created_by,updated_by)
            VALUES(%s,'TEAM',%s,%s,'text','SINGLE-Historical',%s::jsonb,'ready','member','member')""",
            (
                jid,
                uuid4(),
                "f" * 64,
                json.dumps({"prompt": prompt, "options": {"format": "glb"}}),
            ),
        )
        conn.execute(
            """INSERT INTO workbench.job_execute_log(id,job_id,attempt_no,created_by,state,updated_by)
            VALUES(%s,%s,1,'member','succeeded','member')""",
            (eid, jid),
        )
        conn.execute(
            """INSERT INTO workbench.assets(id,attempt_id,name,source,kind,format,bucket,state,file_manifest,created_by,updated_by)
            VALUES(%s,%s,'SINGLE-Historical','ai','single','glb','workshop-private','saved',%s::jsonb,'member','member')""",
            (aid, eid, json.dumps(manifest)),
        )
        conn.execute(
            """INSERT INTO workbench.assets(id,name,source,kind,format,bucket,state,created_by,updated_by)
            VALUES(%s,'SINGLE-Manual','upload','single','glb','workshop-private','staging','member','member')""",
            (other,),
        )
        for asset_id in (aid, other):
            conn.execute(
                "INSERT INTO workbench.team_assets(team_id,asset_id,updated_by) VALUES('TEAM',%s,'member')",
                (asset_id,),
            )
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute(
            "SELECT source_material FROM workbench.assets WHERE id=%s", (aid,)
        ).fetchone()[0] == {"type": "text", "prompt": prompt}
        assert (
            conn.execute(
                "SELECT source_material FROM workbench.assets WHERE id=%s", (other,)
            ).fetchone()[0]
            is None
        )
        descriptor_bad = descriptor(
            f"/another/assets/{uuid4()}/candidate/{uuid4()}/source/000.png", "image/png"
        )
        candidate=root+f"/candidate/{uuid4()}/source/"
        paired=descriptor(candidate+"000.png","image/png")
        paired["mask"]=descriptor(candidate+"000.mask.png","image/png")
        assert conn.execute("SELECT workbench.valid_source_material(%s::jsonb,%s)",
                            (json.dumps({"type":"image","files":[paired]}),aid)).fetchone()[0]
        wrong_pair={**paired,"mask":{**paired["mask"],"key":candidate+"001.mask.png"}}
        second=descriptor(candidate+"001.png","image/png")
        malformed = [
            {"type":"image","files":[wrong_pair]},
            {"type":"image","files":[paired,second]},
            {"type":"image","files":[{**paired,"mask":{**paired["mask"],"bytes":2097153}}]},
            {"type": "text", "prompt": ""},
            {"type": "text", "prompt": "ok", "messages": []},
            {"type": "text", "prompt": None},
            {"type": "video", "files": []},
            {"type": "image", "files": []},
            {"type": "image", "files": [descriptor_bad]},
            {
                "type": "image",
                "files": [
                    {
                        **descriptor_bad,
                        "key": root + f"/candidate/{uuid4()}/source/000.png",
                        "bytes": -1,
                    }
                ],
            },
        ]
        for invalid in malformed:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "UPDATE workbench.assets SET source_material=%s::jsonb WHERE id=%s",
                    (json.dumps(invalid), aid),
                )
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "UPDATE workbench.assets SET source_material=%s::jsonb WHERE id=%s",
                (json.dumps({"type": "text", "prompt": "manual"}), other),
            )


def test_video_pair_formal_job_independent_of_multi_photo_flag_and_rejects_legacy(dsn,tmp_path):
    alembic(dsn,"upgrade","head")

    async def scenario():
        db=WorkbenchDatabase(dsn,allow_local_plaintext=True)
        store=FixtureStore()
        svc=GenerationService(db,store,callback_enabled=True)
        scope=Scope("member","TEAM",True,member_verified=True)
        async def verify(token):
            return OfficialClaims("member","fixture-user") if token=="token" else None
        identity=OfficialIdentityAdapter(db,verify)
        app=create_workbench_app(db,origin="https://workbench.invalid",identity=identity,
            routers=[generation_router(svc,identity_dependency(identity))])
        try:
            async with db.transaction() as c:
                await run(c,"INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by) "
                           "VALUES('TEAM','Team','[{\"nt\":\"member\",\"username\":\"Member\"}]','member')")
                await run(c,"UPDATE workbench.job_runtime_config SET max_active=4,admission_open=true")
            def request(name):
                return media_parts("video",tmp_path,name)[0]
            def modify(fields,change):
                data=json.loads(fields[3][1][1])
                change(data)
                fields[3]=("selection",(None,json.dumps(data),"application/json"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://workbench.invalid",
                    headers={"Authorization":"Bearer token"}) as client:
                endpoint="/api/workbench/v1/job/create"
                for name,change in [
                    ("15 frames",lambda v:v["views"].pop()),
                    ("17 frames",lambda v:v["views"].append(v["views"][-1])),
                    ("Bad PTS",lambda v:v["views"][1].update(ptsUs=0)),
                    ("Out of range",lambda v:v["views"][-1].update(frameIndex=40)),
                    ("Bad mask",lambda v:v["views"][0].update(maskBase64=mask((3,2),0))),
                    ("Bad dimensions",lambda v:v.update(width=4)),
                    ("Wrong SHA",lambda v:v["views"][0].update(mediaSha256="a"*64)),
                ]:
                    fields=request(name)
                    modify(fields,change)
                    response=await client.post(endpoint,files=fields)
                    assert response.json()["code"]==422,response.text
                fields=request("Legacy MP4")
                fields=[*fields[:3],("mediaSha256",(None,"a"*64)),("selection",(None,json.dumps({"masks":[]}))),("file",("old.mp4",b"movie","video/mp4"))]
                assert (await client.post(endpoint,files=fields)).json()["code"]==422
                fields=request("Large frame")
                huge=b"a"*(2097152+1)
                fields[4]=("file",("large.png",huge,"image/png"))
                modify(fields,lambda v:v["views"][0].update(mediaSha256=hashlib.sha256(huge).hexdigest()))
                assert (await client.post(endpoint,files=fields)).json()["code"]==413
                async with db.transaction() as c:
                    await run(c,"UPDATE workbench.common_configs SET config_value='2'::jsonb WHERE config_key='multi_image_max_count'")
                    await run(c,"UPDATE workbench.common_configs SET config_value='1'::jsonb WHERE config_key='video_max_seconds'")
                fields=request("Duration limit")
                modify(fields,lambda v:v["views"][-1].update(ptsUs=1000001))
                assert (await client.post(endpoint,files=fields)).json()["code"]==422
                # Even when photo feature is disabled and the DBA count is 2,
                # video uses the independent exactly-16 selected frame contract.
                good=(await client.post(endpoint,files=request("Valid video"))).json()
                assert good["code"]==0,good
                jid=UUID(good["data"]["jobId"])
            async with db.transaction() as c:
                job=await row(c,"SELECT * FROM workbench.generation_jobs WHERE id=:id",id=jid)
                assert job["source_type"]=="video" and job["input_payload"]["mediaContentType"]=="application/zip"
                assert (await row(c,"SELECT count(*) n FROM workbench.job_execute_log"))["n"]==1
                # Simulate historical persisted MP4 after rollout. Runtime must
                # never dispatch it, nor allow a user retry.
                await run(c,"UPDATE workbench.generation_jobs SET input_payload=jsonb_set(input_payload,'{mediaContentType}','\"video/mp4\"') WHERE id=:id",id=jid)
            class NoProvider:
                async def execute(self,*_):
                    raise AssertionError("Legacy movie was dispatched.")
            worker=GenerationV24Worker(svc,NoProvider())
            assert await worker.tick()
            async with db.transaction() as c:
                latest=await row(c,"SELECT state,released_at FROM workbench.job_execute_log WHERE job_id=:id",id=jid)
                assert latest["state"]=="failed" and latest["released_at"] is not None
            detail=await svc.detail(scope,jid)
            assert detail["phase"]=="failed" and not detail["canRetry"]
            with pytest.raises(HTTPException) as error:
                await svc.retry(scope,jid,uuid4(),1)
            assert error.value.status_code==410
        finally:
            await db.dispose()
    asyncio.run(scenario())


@pytest.mark.parametrize("source,payload", [("image",{"mediaContentType":"image/png"}),
    ("video",{"mediaContentType":"application/zip"})])
def test_source_publication_requires_current_fence(monkeypatch,source,payload):
    from types import SimpleNamespace

    async def lost(*_):
        return None,None

    monkeypatch.setattr("workshop_api.receipt_worker.prepare_source",lost)
    worker=GenerationV24Worker(GenerationService(object(),FixtureStore(),callback_enabled=True),object())
    # No database methods available: an expired source-op fence must return
    # immediately instead of attempting an asset/attempt success transaction.
    claim=SimpleNamespace(values={"source_type":source,"input_payload":payload})
    assert asyncio.run(worker.finish(claim,{})) is False
