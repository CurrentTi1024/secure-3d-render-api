"""Asset provenance through real PG generation, callback, retention and exact-key GC."""

import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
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
from workshop_api.generation_input import FFprobeDecoder, MultiImageLimits, digest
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


def media_parts(kind, tmp_path, name):
    if kind == "multi":
        fields = parts(name=name)
        return fields, [
            (field[1][1], mime) for field, mime in zip(fields[-2:], ("image/png", "image/jpeg"))
        ]
    if kind == "single":
        raw = image("PNG", (3, 2), (20, 40, 90))
        selection = {"width": 3, "height": 2, "maskBase64": mask((3, 2))}
        original = [(raw, "image/png")]
        mime, suffix = "image/png", "png"
    else:
        assert kind == "video"
        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        assert ffmpeg and ffprobe, "FFmpeg/ffprobe runtime required."
        target = tmp_path / "source.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x64:rate=16",
                "-t",
                "2",
                "-threads",
                "1",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-bf",
                "0",
                str(target),
            ],
            check=True,
        )
        frames = json.loads(
            subprocess.check_output(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_frames",
                    "-show_entries",
                    "frame=best_effort_timestamp_time",
                    "-of",
                    "json",
                    str(target),
                ]
            )
        )["frames"]
        pts = [round(float(f["best_effort_timestamp_time"]) * 1_000_000) for f in frames]
        selection = {
            "propagationId": str(uuid4()),
            "width": 64,
            "height": 64,
            "frameCount": len(pts),
            "masks": [
                {"frameIndex": i, "ptsUs": pts[i] - pts[0], "maskBase64": mask((64, 64))}
                for i in range(16)
            ],
        }
        raw = target.read_bytes()
        original = []
        mime, suffix = "video/mp4", "mp4"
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
@pytest.mark.parametrize("kind", ["text", "single", "multi", "video", "multi-discard"])
def test_asset_source_snapshot_pg(dsn, tmp_path, backend, kind):
    alembic(dsn, "upgrade", "head")
    discard = kind == "multi-discard"
    kind = "multi" if discard else kind

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        async with storage(backend) as store:
            actor, team = "member", "TEAM"
            scope = Scope(actor, team, True, member_verified=True)
            source = "text" if kind == "text" else "image_video"
            svc = GenerationService(
                db,
                store,
                video_decoder=FFprobeDecoder(shutil.which("ffprobe")),
                callback_enabled=True,
                text_enabled=True,
                text_callback_enabled=True,
                multi_image_limits=MultiImageLimits(),
            )
            worker = GenerationV24Worker(svc, object(), scope=source)
            if discard:
                # A provider success can be accepted before a photo copy faults.
                # Interrupt the second image PUT once; the first must not become visible or leak.
                class FaultOnce:
                    def __init__(self, inner):
                        self.inner = inner
                        self.failed = False

                    def __getattr__(self, name):
                        return getattr(self.inner, name)

                    async def put_file(self, bucket, key, file, content_type, sha256, size):
                        if not self.failed and key.endswith("/source/001.jpg"):
                            self.failed = True
                            raise OSError("Fixture interrupted second photo copy.")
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
                        fields, originals = media_parts(kind, tmp_path, "Provenance")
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
                            assert len(abandoned) == 2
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
                    elif kind == "video":
                        assert snapshot is None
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
                            }
                            assert f"/assets/{saved['id']}/candidate/" in desc["key"]
                            assert "/source/" in desc["key"]
                            assert "mask" not in desc["key"] and desc["contentType"] == mime
                            assert desc["bytes"] == len(original)
                            assert desc["sha256"] == hashlib.sha256(original).hexdigest()
                            assert (
                                await store.get(store.bucket, desc["key"], len(original))
                            ).data == original
                    assert await apply_callback(db, terminal, source_scope=source) == ack
                    assert (await asset_record(db, current.id))["source_material"] == snapshot
                    await svc.decide(scope, jid, 2, uuid4(), "discard" if discard else "save")
                    async with db.transaction() as c:
                        job = await row(
                            c,
                            "SELECT input_payload FROM workbench.generation_jobs WHERE id=:id",
                            id=jid,
                        )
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
                            assert desc["key"] not in abandoned
                            with pytest.raises(FileNotFoundError):
                                await store.get(store.bucket, desc["key"], desc["bytes"])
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
                    if kind in {"single", "multi"}:
                        for desc, (raw, _) in zip(snapshot["files"], originals):
                            assert (
                                await store.get(store.bucket, desc["key"], len(raw))
                            ).data == raw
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
        malformed = [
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
