"""Isolated PostgreSQL V2.4 job lifecycle; fake provider, no external API call."""

import asyncio
import base64
import hashlib
import io
import json
import os
import struct
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from PIL import Image

from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_input import digest, validate_metadata
from workshop_api.generation_routes import generation_router
from workshop_api.generation_service import (
    GenerationService,
    ObjectData,
    Scope,
    row,
    run,
    schedule_generation_gc,
)
from workshop_api.platform.garbage import _eligible
from workshop_api.v24_callback import apply_callback
from workshop_api.v24_generation_worker import GenerationV24Worker


@pytest.mark.skipif(
    not os.getenv("WORKBENCH_122_TEST_DSN"), reason="isolated migrated PostgreSQL required"
)
def test_dispatch_callback_retry_schema122():
    async def scenario():
        db = WorkbenchDatabase(os.environ["WORKBENCH_122_TEST_DSN"], allow_local_plaintext=True)
        team = "test_" + uuid4().hex
        actor = "test_nt"
        scope = Scope(actor, team, True, member_verified=True)
        service = GenerationService(
            db,
            type("Store", (), {"bucket": "workbench-test"})(),
            text_enabled=True,
            text_callback_enabled=True,
        )
        worker = GenerationV24Worker(service, object(), scope="text")
        try:
            async with db.transaction() as c:
                await run(
                    c,
                    """INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                   VALUES(:t,:t,'[{"nt":"test_nt","username":"Test"}]'::jsonb,:actor)""",
                    t=team,
                    actor=actor,
                )
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET max_active=4,admission_open=true",
                )
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET admission_open=false WHERE scope='text'",
                )
            rid = uuid4()
            job = await service.create_text(
                scope, rid, "fixture", "A small fixture", {"format": "urdf"}
            )
            jid = UUID(job["jobId"])
            assert (
                await service.create_text(
                    scope, rid, "fixture", "A small fixture", {"format": "urdf"}
                )
                == job
            )
            paused = await service.detail(scope, jid)
            assert paused["phase"] == "queued" and paused["paused"] is True
            assert await worker.claim() is None
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET admission_open=true WHERE scope='text'",
                )
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET admission_open=false WHERE scope='global'",
                )
            assert (await service.detail(scope, jid))["paused"] is True
            assert await worker.claim() is None
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET admission_open=true WHERE scope='global'",
                )
            assert (await service.detail(scope, jid))["paused"] is False
            claim = await worker.claim()
            assert claim.values["job_id"] == jid
            payload = worker.payload(claim)
            assert await worker.mark_sent(claim, payload)
            ids = {
                "requestId": payload["requestId"],
                "dispatchId": payload["dispatchId"],
                "executionId": str(uuid4()),
            }
            data = {
                **ids,
                "event": "claim",
                "requestSha256": digest(
                    {k: v for k, v in payload.items() if k != "dispatchId"}
                ),
            }
            # Race two distinct execution IDs for the same dispatch. Exactly one
            # may hold the grant, and a same-instance retransmission returns the
            # original grant without consuming another permit.
            alternate = {**data, "executionId": str(uuid4())}
            results = await asyncio.gather(
                apply_callback(db, data, source_scope="text"),
                apply_callback(db, alternate, source_scope="text"),
                return_exceptions=True,
            )
            winners = [i for i, result in enumerate(results) if isinstance(result, dict)]
            assert len(winners) == 1 and results[winners[0]]["granted"]
            loser = results[1 - winners[0]]
            assert isinstance(loser, HTTPException) and loser.status_code == 409
            data = [data, alternate][winners[0]]
            ids["executionId"] = data["executionId"]
            assert await apply_callback(db, data, source_scope="text") == results[winners[0]]
            # A delayed Busy response cannot revoke an already granted execution.
            await worker.defer_or_revoke(claim, busy=1)
            async with db.transaction() as c:
                permit = await row(
                    c,
                    "SELECT execution_id,released_at,state FROM workbench.job_execute_log WHERE id=:id",
                    id=claim.id,
                )
                assert (
                    str(permit["execution_id"]) == ids["executionId"]
                    and permit["released_at"] is None
                )
                assert permit["state"] == "running"
            event = {
                **ids,
                "event": "failed",
                "errorCode": "GENERATION_FAILED",
                "errorMessage": "Failed.",
            }
            ack = await apply_callback(db, event, source_scope="text")
            assert ack == await apply_callback(db, event, source_scope="text")
            assert (await service.detail(scope, jid))["phase"] == "failed"
            retry = uuid4()
            second = await service.retry(scope, jid, retry, 1)
            assert second["attemptNo"] == 2
            assert second == await service.retry(scope, jid, retry, 1)
            async with db.transaction() as c:
                assert await row(
                    c, "SELECT id FROM workbench.job_execute_log WHERE id=:eid", eid=retry
                )
                # An older migrated terminal execution can have reserved output keys,
                # but no asset row. Schedule only the original immutable reservations.
                await run(
                    c,
                    "DELETE FROM workbench.team_assets WHERE asset_id IN (SELECT id FROM workbench.assets WHERE attempt_id=:id)",
                    id=claim.id,
                )
                await run(c, "DELETE FROM workbench.assets WHERE attempt_id=:id", id=claim.id)
            await schedule_generation_gc(db, retry_hours=24, receipt_days=0, discarded_days=90)
            async with db.transaction() as c:
                op = await row(
                    c,
                    "SELECT callback_receipt FROM workbench.job_execute_log WHERE id=:id",
                    id=claim.id,
                )
                assert op["callback_receipt"]["receiptRetired"]
                assert op["callback_receipt"]["outputRetired"]
                untouched = await row(
                    c,
                    "SELECT callback_receipt FROM workbench.job_execute_log WHERE id=:id",
                    id=retry,
                )
                assert not untouched["callback_receipt"].get("outputRetired")
        finally:
            await db.dispose()

    asyncio.run(scenario())


class MemoryStore:
    bucket = "workshop-private"

    def __init__(self):
        self.objects = {}

    async def put_file(self, bucket, key, file, content_type, sha256, size):
        assert bucket == self.bucket
        raw = file.read()
        assert len(raw) == size and hashlib.sha256(raw).hexdigest() == sha256
        current = self.objects.get(key)
        if current and current.data != raw:
            raise OSError("immutable conflict")
        self.objects[key] = ObjectData(raw, content_type, sha256)
        return sha256

    async def verify(self, bucket, key, sha256, size, content_type):
        value = await self.get(bucket, key, size)
        if (
            len(value.data) != size
            or value.etag != sha256
            or value.content_type != content_type
        ):
            raise OSError("integrity")
        return value.etag

    async def get(self, bucket, key, max_bytes):
        assert bucket == self.bucket
        if key not in self.objects:
            raise FileNotFoundError()
        value = self.objects[key]
        if len(value.data) > max_bytes:
            raise OSError("limit")
        return value

    async def delete(self, bucket, key):
        self.objects.pop(key, None)


def png(size, mode):
    img = Image.new(mode, size, 255 if mode == "L" else (30, 50, 80))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def glb():
    blob = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "buffers": [{"byteLength": len(blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(blob), "target": 34962}
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 3,
                "type": "VEC3",
                "min": [0, 0, 0],
                "max": [1, 1, 0],
            }
        ],
    }
    raw = json.dumps(doc, separators=(",", ":")).encode()
    raw += b" " * ((-len(raw)) % 4)
    chunks = (
        struct.pack("<I4s", len(raw), b"JSON")
        + raw
        + struct.pack("<I4s", len(blob), b"BIN\0")
        + blob
    )
    return struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks


@pytest.mark.skipif(
    not os.getenv("WORKBENCH_122_TEST_DSN"), reason="isolated migrated PostgreSQL required"
)
def test_image_multipart_busy_success_gc_schema122():
    from types import SimpleNamespace

    async def scenario():
        db = WorkbenchDatabase(os.environ["WORKBENCH_122_TEST_DSN"], allow_local_plaintext=True)
        team = "image_" + uuid4().hex
        actor = "test_nt"
        scope = Scope(actor, team, True, member_verified=True)
        store = MemoryStore()
        svc = GenerationService(db, store, callback_enabled=True)
        worker = GenerationV24Worker(svc, object(), scope="image_video")

        async def principal(_):
            return SimpleNamespace(
                team_id=team,
                nt=actor,
                can_read=True,
                can_edit=True,
                is_admin=False,
                explicit_workspace=False,
                owns_active_team=True,
                admin_role_create_time=None,
                actor_user_id="1",
            )

        app = FastAPI()
        app.include_router(generation_router(svc, principal))
        try:
            async with db.transaction() as c:
                await run(
                    c,
                    """INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by) VALUES(:t,:t,'[{"nt":"test_nt","username":"Test"}]'::jsonb,:actor)""",
                    t=team,
                    actor=actor,
                )
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET max_active=4,admission_open=true",
                )
            raw = png((2, 2), "RGB")
            select = {
                "width": 2,
                "height": 2,
                "maskBase64": base64.b64encode(png((2, 2), "L")).decode(),
            }
            fields = [
                ("requestId", (None, str(uuid4()))),
                ("name", (None, "Image")),
                ("sourceType", (None, "image")),
                ("mediaSha256", (None, hashlib.sha256(raw).hexdigest())),
                ("selection", (None, json.dumps(select), "application/json")),
                ("file", ("source.png", raw, "image/png")),
            ]
            # Simulate an upload interrupted after the media write was registered,
            # before a complete input manifest can be published.
            meta = validate_metadata({k: v[1].encode() for k, v in fields[:-1]})
            interrupted = await svc.reserve_upload(scope, meta)
            async with db.transaction() as c:
                op = await row(
                    c, "SELECT * FROM workbench.file_ops WHERE id=:id", id=interrupted.owner
                )
                stale_key = op["candidate_prefix"] + "/source.png"
                await run(
                    c,
                    "UPDATE workbench.file_ops SET cleanup_keys=CAST(:keys AS jsonb) WHERE id=:id",
                    keys=json.dumps([stale_key]),
                    id=interrupted.owner,
                )
            await svc.upload_fail(interrupted, "UPLOAD_INTERRUPTED", "Upload interrupted.")
            async with db.transaction() as c:
                op = await row(
                    c, "SELECT * FROM workbench.file_ops WHERE id=:id", id=interrupted.owner
                )
            assert await _eligible(db, op, stale_key)  # pending has no committed bucket
            assert not await _eligible(
                db, op, stale_key.replace(str(interrupted.owner), str(uuid4()))
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                result = await client.post("/api/workbench/v1/job/create", files=fields)
                assert result.status_code == 200, result.text
                jid = UUID(result.json()["data"]["jobId"])
            assert jid == interrupted.job_id
            async with db.transaction() as c:
                ready = await row(
                    c,
                    "SELECT input_payload,input_state FROM workbench.generation_jobs WHERE id=:id",
                    id=jid,
                )
                assert ready["input_state"] == "ready"
            assert await _eligible(db, op, stale_key)
            assert not await _eligible(db, op, ready["input_payload"]["mediaKey"])
            first = await worker.claim()
            assert first.values["job_id"] == jid
            body = worker.payload(first)
            assert await worker.mark_sent(first, body)
            await worker.defer_or_revoke(first, busy=1)
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_execute_log SET due_at=clock_timestamp() WHERE id=:id",
                    id=first.id,
                )
            second = await worker.claim()
            assert (
                second.id == first.id
                and second.values["dispatch_id"] != first.values["dispatch_id"]
            )
            payload = worker.payload(second)
            assert await worker.mark_sent(second, payload)
            ids = {
                "requestId": payload["requestId"],
                "dispatchId": payload["dispatchId"],
                "executionId": str(uuid4()),
            }
            assert (
                await apply_callback(
                    db,
                    {
                        **ids,
                        "event": "claim",
                        "requestSha256": digest(
                            {k: v for k, v in payload.items() if k != "dispatchId"}
                        ),
                    },
                    source_scope="image_video",
                )
            )["granted"]
            # A queued job has no execution clock. The first claim starts the
            # 600s budget; a later running callback cannot restart that clock.
            async with db.transaction() as c:
                timing = await row(c, "SELECT claimed_at,due_at FROM workbench.job_execute_log WHERE id=:id", id=second.id)
            assert 0 < (timing["due_at"] - timing["claimed_at"]).total_seconds() <= 600.1
            await apply_callback(db, {**ids, "event": "running"}, source_scope="image_video")
            async with db.transaction() as c:
                running = await row(c, "SELECT claimed_at,due_at FROM workbench.job_execute_log WHERE id=:id", id=second.id)
                assert running["claimed_at"] == timing["claimed_at"]
                assert running["due_at"] <= timing["due_at"]
                # Simulate expiry without sleeping; no receipt proves no stop.
                await run(c, "UPDATE workbench.job_execute_log SET claimed_at=clock_timestamp()-interval '601 seconds',due_at=clock_timestamp() WHERE id=:id", id=second.id)
            assert await worker.tick()
            async with db.transaction() as c:
                unresolved = await row(c, "SELECT state,released_at,execution_id FROM workbench.job_execute_log WHERE id=:id", id=second.id)
                assert unresolved["state"] == "running" and unresolved["released_at"] is None
                assert str(unresolved["execution_id"]) == ids["executionId"]
            # A valid delayed delivery still settles the same execution.
            files = []
            for key, mime, value in [
                (payload["output"]["modelKey"], "model/gltf-binary", glb())
            ] + [
                (key, "image/png", png((512, 360), "RGB"))
                for key in payload["output"]["views"].values()
            ]:
                sha = hashlib.sha256(value).hexdigest()
                await store.put_file(
                    store.bucket, key, io.BytesIO(value), mime, sha, len(value)
                )
                files.append(
                    {"key": key, "bytes": len(value), "sha256": sha, "contentType": mime}
                )
            await apply_callback(
                db, {**ids, "event": "succeeded", "files": files}, source_scope="image_video"
            )
            assert await worker.tick()
            detail = await svc.detail(scope, jid)
            assert (
                detail["phase"] == "pending_review" and detail["executionState"] == "succeeded"
            )
            assert len(detail["availableViews"]) == 7
            assert await svc.preview(scope, jid, 1, "iso") == png((512, 360), "RGB")
            await svc.decide(scope, jid, 1, uuid4(), "save")
            await schedule_generation_gc(db, retry_hours=24, receipt_days=30, discarded_days=90)
            async with db.transaction() as c:
                job = await row(
                    c, "SELECT input_state FROM workbench.generation_jobs WHERE id=:id", id=jid
                )
                assert job["input_state"] == "deleting"
                saved = await row(
                    c,
                    "SELECT state,file_manifest FROM workbench.assets WHERE attempt_id=:id",
                    id=first.id,
                )
                assert saved["state"] == "saved" and saved["file_manifest"]
        finally:
            await db.dispose()

    asyncio.run(scenario())
