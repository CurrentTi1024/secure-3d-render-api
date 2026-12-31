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
            # Reservation does not grant permission after a workspace freeze,
            # global freeze or roster change; Admin remains exempt.
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.team_workspaces SET read_only=true WHERE team_id=:team",team=team)
            with pytest.raises(HTTPException) as frozen:
                await apply_callback(db,data,source_scope="text")
            assert frozen.value.status_code == 409
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.team_workspaces SET read_only=false WHERE team_id=:team",team=team)
                await run(c,"UPDATE workbench.common_configs SET config_value='true'::jsonb WHERE config_group='workbench_policy' AND config_key='global_read_only'")
            with pytest.raises(HTTPException) as frozen:
                await apply_callback(db,data,source_scope="text")
            assert frozen.value.status_code == 409
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value='false'::jsonb WHERE config_group='workbench_policy' AND config_key='global_read_only'")
                await run(c,"UPDATE workbench.team_workspaces SET members='[]'::jsonb WHERE team_id=:team",team=team)
            with pytest.raises(HTTPException) as removed:
                await apply_callback(db,data,source_scope="text")
            assert removed.value.status_code == 409
            async with db.transaction() as c:
                await run(c,"INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES(:actor,'admin',1,:actor)",actor=actor)
                await run(c,"UPDATE workbench.team_workspaces SET read_only=true WHERE team_id=:team",team=team)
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
            # A current grant remains authorized after admin revocation and
            # freeze; even a bad mutable backoff setting cannot reject terminal.
            async with db.transaction() as c:
                await run(c,"DELETE FROM workbench.user_roles WHERE nt=:actor",actor=actor)
                await run(c,"UPDATE workbench.common_configs SET config_value='0'::jsonb WHERE config_group='job_policy' AND config_key='text_dispatch_retry_base_seconds'")
            ack = await apply_callback(db, event, source_scope="text")
            assert ack == await apply_callback(db, event, source_scope="text")
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value='60'::jsonb WHERE config_group='job_policy' AND config_key='text_dispatch_retry_base_seconds'")
                await run(c,"""UPDATE workbench.team_workspaces SET read_only=false,
                    members='[{"nt":"test_nt","username":"Test"}]'::jsonb WHERE team_id=:team""",team=team)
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
                # Simulate first expiry without sleeping; absence is not
                # terminal until the persisted confirmation grace closes.
                await run(c, """UPDATE workbench.job_execute_log SET due_at=clock_timestamp(),
                    callback_receipt=jsonb_set(callback_receipt,'{timing,deadlineAt}',
                    to_jsonb(clock_timestamp()-interval '1 second')) WHERE id=:id""", id=second.id)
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
            # Provider completed all writes but callback was lost. Recover the
            # same terminal event from the assigned receipt at the final check.
            receipt = json.dumps({**ids,"event":"succeeded","files":files}).encode()
            await store.put_file(store.bucket,payload["output"]["receiptKey"],io.BytesIO(receipt),
                                 "application/json",hashlib.sha256(receipt).hexdigest(),len(receipt))
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.job_execute_log SET due_at=clock_timestamp() WHERE id=:id",id=second.id)
            assert await worker.tick()
            assert (await svc.detail(scope,jid))["executionState"]=="verifying"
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


@pytest.mark.skipif(
    not os.getenv("WORKBENCH_122_TEST_DSN"), reason="isolated migrated PostgreSQL required"
)
@pytest.mark.parametrize("source_scope", ["text", "image_video"])
@pytest.mark.parametrize("failure", ["busy", "ungranted_timeout", "busy_longer"])
def test_dispatch_budget_exhaustion_fairness_and_restart(source_scope, failure):
    from types import SimpleNamespace

    from workshop_api.generation_service import job_policy
    from workshop_api.receipt_worker import ProviderRejected, ProviderUnavailable

    async def scenario():
        db = WorkbenchDatabase(os.environ["WORKBENCH_122_TEST_DSN"], allow_local_plaintext=True)
        team = "budget_" + uuid4().hex
        actor = "test_nt"
        scope = Scope(actor, team, True, member_verified=True)
        svc = GenerationService(db, MemoryStore(), text_enabled=True,
                                text_callback_enabled=True, callback_enabled=True)
        calls = []

        class FakeProvider:
            async def execute(self, payload, _source_type):
                calls.append(payload.copy())
                if failure == "ungranted_timeout":
                    raise ProviderUnavailable("Timed out before claim.")
                return {"requestId": payload["requestId"], "dispatchId": payload["dispatchId"],
                        "state": "busy", "retryAfterSeconds": 60 if failure == "busy_longer" else 1}

        async def principal(_):
            return SimpleNamespace(team_id=team, nt=actor, can_read=True, can_edit=True,
                                   is_admin=False, explicit_workspace=False, owns_active_team=True,
                                   admin_role_create_time=None, actor_user_id="1")

        async def create(name, source=source_scope):
            if source == "text":
                data = await svc.create_text(scope, uuid4(), name, "A small fixture", {"format":"urdf"})
            else:
                app = FastAPI()
                app.include_router(generation_router(svc, principal))
                raw = png((2, 2), "RGB")
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    response = await client.post("/api/workbench/v1/job/create", files=[
                        ("requestId", (None,str(uuid4()))), ("name", (None,name)), ("sourceType", (None,"image")),
                        ("mediaSha256", (None,hashlib.sha256(raw).hexdigest())),
                        ("selection", (None,json.dumps({"width":2,"height":2,"maskBase64":base64.b64encode(png((2,2),"L")).decode()}),"application/json")),
                        ("file", ("source.png",raw,"image/png")),
                    ])
                assert response.status_code == 200, response.text
                data = response.json()["data"]
            return UUID(data["jobId"])

        async def get_attempt(jid):
            async with db.transaction() as c:
                return await row(c, "SELECT * FROM workbench.job_execute_log WHERE job_id=:j ORDER BY attempt_no DESC LIMIT 1", j=jid)

        async def due_now(eid, *, expired=False):
            async with db.transaction() as c:
                # Accelerate real persisted deadlines, not the production code.
                await run(c, """UPDATE workbench.job_execute_log SET due_at=clock_timestamp()-interval '2 days'
                  WHERE id=:id""", id=eid)
                if expired:
                    await run(c, "UPDATE workbench.job_execute_log SET dispatch_deadline=clock_timestamp()-interval '1 second' WHERE id=:id", id=eid)

        try:
            async with db.transaction() as c:
                await run(c, """INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                  VALUES(:t,:t,'[{"nt":"test_nt","username":"Test"}]'::jsonb,:actor)""",t=team,actor=actor)
                await run(c, "UPDATE workbench.job_runtime_config SET max_active=4,admission_open=true,cooldown_until=NULL")
                retry_count = 1 if source_scope == "text" else 3
                base = 60 if source_scope == "text" else 30
                cap = 60 if source_scope == "text" else 90
                policy = await job_policy(c, source_scope)
                assert policy["max_dispatch_retries"] == retry_count
                assert policy["busy_base_seconds"] == base
                assert policy["busy_max_seconds"] == cap
                other_policy = await job_policy(c, "image_video" if source_scope == "text" else "text")
                assert other_policy["max_dispatch_retries"] != retry_count
            first = await create("busy-first")
            second = await create("next-user")
            attempt = await get_attempt(first)
            await due_now(attempt["id"])
            provider = FakeProvider()
            worker = GenerationV24Worker(svc, provider, scope=source_scope)
            assert await worker.tick()
            assert len(calls) == 1
            assert calls[0]["requestId"] == str(attempt["id"])
            if failure == "ungranted_timeout":
                assert (await get_attempt(first))["state"] == "dispatching"
                await due_now(attempt["id"],expired=True)
                # No repeated HTTP on expiry; just atomically revoke.
                assert await worker.tick()
                assert len(calls) == 1
            first_row = await get_attempt(first)
            assert first_row["state"] == "queued"
            assert first_row["dispatch_retry_count"] == 1
            assert first_row["admitted_at"] is None
            expected = [60] if source_scope == "text" else [60 if failure == "busy_longer" else 30, 60, 90]
            assert (first_row["due_at"] - first_row["updated_at"]).total_seconds() == pytest.approx(expected[0], abs=0.1)
            # Fresh work can be dispatched while the first is backing off.
            second_row = await get_attempt(second)
            await due_now(second_row["id"])
            assert await worker.tick()
            assert calls[-1]["requestId"] == str(second_row["id"])
            if failure == "ungranted_timeout":
                await due_now(second_row["id"],expired=True)
                assert await worker.tick()
            # Simulate different Worker instances/restarts at every retry.
            for index in range(retry_count):
                await due_now(attempt["id"])
                worker = GenerationV24Worker(svc, provider, scope=source_scope)
                assert await worker.tick()
                if failure == "ungranted_timeout":
                    await due_now(attempt["id"],expired=True)
                    assert await worker.tick()
                current = await get_attempt(first)
                assert current["state"] == ("failed" if index == retry_count - 1 else "queued")
                if index < retry_count - 1:
                    assert (current["due_at"] - current["updated_at"]).total_seconds() == pytest.approx(expected[index + 1], abs=0.1)
            sent = [p for p in calls if p["requestId"] == str(attempt["id"])]
            assert len(sent) == retry_count + 1
            assert len({p["dispatchId"] for p in sent}) == retry_count + 1
            end = await get_attempt(first)
            assert end["error_code"] == "DISPATCH_RETRY_EXHAUSTED"
            assert end["dispatch_retry_count"] == retry_count
            assert end["due_at"] is None and end["released_at"] is not None
            assert end["execution_id"] is None
            detail = await svc.detail(scope, first)
            assert detail["phase"] == "failed" and detail["canRetry"] is True
            async with db.transaction() as c:
                asset = await row(c, "SELECT state FROM workbench.assets WHERE attempt_id=:id", id=attempt["id"])
                assert asset["state"] == "discarded"
            # The final, delayed claim must never revive the failed attempt.
            from workshop_api.generation_input import digest
            late = {"requestId":sent[-1]["requestId"],"dispatchId":sent[-1]["dispatchId"],
                    "executionId":str(uuid4()),"event":"claim",
                    "requestSha256":digest({k:v for k,v in sent[-1].items() if k!="dispatchId"})}
            with pytest.raises(HTTPException) as exc:
                await apply_callback(db,late,source_scope=source_scope)
            assert exc.value.status_code == 409
            retry_id = uuid4()
            result = await svc.retry(scope,first,retry_id,1)
            assert result["attemptNo"] == 2
            assert (await get_attempt(first))["dispatch_retry_count"] == 0
            # Simulate pre-fix persisted high count; unsafe re-dispatch is blocked.
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.job_execute_log SET dispatch_retry_count=100 WHERE id=:id",id=retry_id)
            await due_now(retry_id)
            before = len(calls)
            assert await worker.tick()
            assert len(calls) == before
            assert (await get_attempt(first))["state"] == "failed"
            # Non-transient HTTP/business rejection is terminal on first
            # ungranted request, not an automatic retry.
            class RejectingProvider:
                async def execute(self, payload, _source_type):
                    calls.append(payload.copy())
                    raise ProviderRejected("422")

            rejected = await create("bad-contract")
            reject_attempt = await get_attempt(rejected)
            await due_now(reject_attempt["id"])
            assert await GenerationV24Worker(svc,RejectingProvider(),scope=source_scope).tick()
            result = await get_attempt(rejected)
            assert result["state"] == "failed" and result["error_code"] == "DISPATCH_REJECTED"
            assert result["dispatch_retry_count"] == 0 and result["released_at"] is not None
            # The configurable limit is read from the existing table, even 0.
            zero = await create("no-retry")
            zero_attempt = await get_attempt(zero)
            async with db.transaction() as c:
                await run(c, """INSERT INTO workbench.common_configs(id,config_group,config_key,config_value,updated_by)
                    VALUES(gen_random_uuid(),'job_policy',:key,'0'::jsonb,'test')
                    ON CONFLICT(config_group,config_key) DO UPDATE SET config_value='0'::jsonb,is_active=true,updated_at=clock_timestamp()""",key=source_scope+"_max_dispatch_retries")
                assert (await job_policy(c,source_scope))["max_dispatch_retries"] == 0
            await due_now(zero_attempt["id"])
            assert await worker.tick()
            if failure == "ungranted_timeout":
                await due_now(zero_attempt["id"],expired=True)
                assert await worker.tick()
            assert (await get_attempt(zero))["state"] == "failed"
            assert (await get_attempt(zero))["dispatch_retry_count"] == 0
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value=to_jsonb(CAST(:count AS integer)) WHERE config_group='job_policy' AND config_key=:key",count=retry_count,key=source_scope+"_max_dispatch_retries")
            # Competing Image and Text Workers share one global permit.
            other_scope = "image_video" if source_scope == "text" else "text"
            other = await create("other-source", other_scope)
            opposite = await get_attempt(other)
            await due_now(second_row["id"])
            await due_now(opposite["id"])
            async with db.transaction() as c:
                await run(c, "UPDATE workbench.job_runtime_config SET max_active=1")
            candidates = [
                GenerationV24Worker(svc, provider, scope=source_scope),
                GenerationV24Worker(svc, provider, scope=other_scope),
            ]
            claims = await asyncio.gather(*(candidate.claim() for candidate in candidates))
            assert sum(c is not None for c in claims) == 1
            winner_index = next(i for i, c in enumerate(claims) if c is not None)
            winner, waiting = candidates[winner_index], candidates[1-winner_index]
            won = claims[winner_index]
            body = winner.payload(won)
            assert await winner.mark_sent(won,body)
            ids = {"requestId":body["requestId"],"dispatchId":body["dispatchId"],"executionId":str(uuid4())}
            await apply_callback(db,{**ids,"event":"claim","requestSha256":digest({k:v for k,v in body.items() if k!="dispatchId"})},source_scope=winner.scope)
            # After claim, an absent terminal receipt and restart must not execute
            # again or release an uncertain permit.
            before = len(calls)
            await due_now(won.id)
            assert await GenerationV24Worker(svc,provider,scope=winner.scope).tick()
            assert len(calls) == before
            assert await waiting.claim() is None
            await apply_callback(db,{**ids,"event":"failed","errorCode":"GENERATION_FAILED","errorMessage":"Provider stopped."},source_scope=winner.scope)
            next_claim = await waiting.claim()
            assert next_claim is not None
            # Complete the never-granted remaining work without leaving permits.
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.job_execute_log SET dispatch_retry_count=100 WHERE id=:id",id=next_claim.id)
            await waiting.defer_or_revoke(next_claim)
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.job_runtime_config SET max_active=4")
            # Platform fallback from a missing receipt, with or without a
            # delivering event. No provider stop or callback is required.
            timeout_job = await create("timeout-fallback")
            timed = await get_attempt(timeout_job)
            await due_now(timed["id"])
            worker = GenerationV24Worker(svc,provider,scope=source_scope)
            taken = await worker.claim()
            assert taken.id == timed["id"]
            body = worker.payload(taken)
            assert await worker.mark_sent(taken,body)
            tids = {"requestId":body["requestId"],"dispatchId":body["dispatchId"],"executionId":str(uuid4())}
            await apply_callback(db,{**tids,"event":"claim","requestSha256":digest({k:v for k,v in body.items() if k!="dispatchId"})},source_scope=source_scope)
            initial = await get_attempt(timeout_job)
            assert (initial["due_at"]-initial["claimed_at"]).total_seconds() == (600 if source_scope=="image_video" else 1800)
            await apply_callback(db,{**tids,"event":"running"},source_scope=source_scope)
            assert (await get_attempt(timeout_job))["due_at"] == initial["due_at"]
            delivered = failure == "busy"
            if delivered:
                await apply_callback(db,{**tids,"event":"delivering"},source_scope=source_scope)
                released = await get_attempt(timeout_job)
                assert released["released_at"] is not None
                assert 0 < (released["due_at"]-released["released_at"]).total_seconds() <= 120
            # Move the persisted cutoff to just before now, preserving 60s grace.
            async def expire_budget(seconds):
                async with db.transaction() as c:
                    await run(c,"""UPDATE workbench.job_execute_log SET due_at=clock_timestamp(),
                    callback_receipt=jsonb_set(callback_receipt,'{timing,deadlineAt}',
                    to_jsonb(clock_timestamp()-make_interval(secs=>:seconds))) WHERE id=:id""",
                    id=taken.id,seconds=seconds)
            before = len(calls)
            if delivered:
                # A pre-upgrade delivering record has no deadline snapshot and
                # an obsolete 15min due time. A new worker must recover it now.
                async with db.transaction() as c:
                    await run(c,"""UPDATE workbench.job_execute_log SET
                        admitted_at=clock_timestamp()-interval '122 seconds',
                        claimed_at=clock_timestamp()-interval '122 seconds',
                        released_at=clock_timestamp()-interval '121 seconds',
                        due_at=clock_timestamp()+interval '15 minutes',
                        callback_receipt=callback_receipt-'timing' WHERE id=:id""",id=taken.id)
            else:
                await expire_budget(1)
            assert await worker.tick()
            unknown = await get_attempt(timeout_job)
            assert unknown["state"] == "running"
            assert unknown["callback_receipt"]["timing"]["reconcileChecked"]
            # Replacement worker resumes from PG; no repeated execute.
            await expire_budget(61)
            worker = GenerationV24Worker(svc,provider,scope=source_scope)
            # Invalid mutable backoff must not strand already-granted timeout
            # recovery or logical capacity. Restore config before new dispatch.
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value='0'::jsonb WHERE config_group='job_policy' AND config_key=:key",key=source_scope+"_dispatch_retry_base_seconds")
            assert await worker.tick()
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value=to_jsonb(CAST(:base AS integer)) WHERE config_group='job_policy' AND config_key=:key",base=base,key=source_scope+"_dispatch_retry_base_seconds")
            assert len(calls) == before
            stopped = await get_attempt(timeout_job)
            assert stopped["state"]=="failed" and stopped["released_at"] is not None
            assert stopped["error_code"]==("DELIVERY_TIMEOUT" if delivered else "GENERATION_TIMEOUT")
            assert stopped["due_at"] is None
            assert (await svc.detail(scope,timeout_job))["canRetry"] is True
            with pytest.raises(HTTPException) as late_before_retry:
                await apply_callback(db,{**tids,"event":"failed","errorCode":"GENERATION_TIMEOUT","errorMessage":"Late."},source_scope=source_scope)
            assert late_before_retry.value.status_code==409
            # The old provider may still write, but those keys differ from
            # the next manual attempt. Late callback cannot publish.
            new_id = uuid4()
            assert (await svc.retry(scope,timeout_job,new_id,1))["attemptNo"]==2
            latest = await get_attempt(timeout_job)
            old_key=body["output"]["modelKey"]
            new_key=latest["reserved_output_keys"]["modelKey"]
            assert old_key != new_key
            from workshop_api.v24_callback import create_callback_router
            raw = b"late-fixture"
            for key in (old_key,new_key):
                await svc.storage.put_file(svc.storage.bucket,key,io.BytesIO(raw),"application/octet-stream",hashlib.sha256(raw).hexdigest(),len(raw))
            def result_files(out):
                sha = hashlib.sha256(raw).hexdigest()
                return [{"key":out["modelKey"],"bytes":len(raw),"sha256":sha,
                         "contentType":"application/zip" if source_scope=="text" else "model/gltf-binary"}]+[
                        {"key":k,"bytes":len(raw),"sha256":sha,"contentType":"image/png"} for k in out["views"].values()]
            event = {**tids,"event":"succeeded","files":result_files(body["output"])} if delivered else {**tids,"event":"failed","errorCode":"GENERATION_TIMEOUT","errorMessage":"Late terminal."}
            app = FastAPI()
            @app.middleware("http")
            async def source_header(request,call_next):
                request.state.v24_callback_source=source_scope
                return await call_next(request)
            app.include_router(create_callback_router(svc))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
                result = await client.post("/api/workbench/v1/internal/job-callback",json=event)
                assert result.status_code==409,result.text
            assert old_key not in svc.storage.objects and new_key in svc.storage.objects
            # A late write without a callback is removed at a later daily GC,
            # even after an earlier collection emptied the same operation.
            await svc.storage.put_file(svc.storage.bucket,old_key,io.BytesIO(raw),"application/octet-stream",hashlib.sha256(raw).hexdigest(),len(raw))
            await schedule_generation_gc(db,retry_hours=24,receipt_days=30,discarded_days=90)
            from workshop_api.platform.garbage import _collect
            await _collect(db,svc.storage,0)
            assert old_key not in svc.storage.objects and new_key in svc.storage.objects
            # A provider success that never completes Workbench verification
            # also settles to terminal delivery failure without publishing.
            await due_now(new_id)
            verifying = await worker.claim()
            assert verifying.id == new_id
            nv=worker.payload(verifying)
            assert await worker.mark_sent(verifying,nv)
            vids={"requestId":nv["requestId"],"dispatchId":nv["dispatchId"],"executionId":str(uuid4())}
            await apply_callback(db,{**vids,"event":"claim","requestSha256":digest({k:v for k,v in nv.items() if k!="dispatchId"})},source_scope=source_scope)
            await apply_callback(db,{**vids,"event":"succeeded","files":result_files(nv["output"])},source_scope=source_scope)
            async with db.transaction() as c:
                await run(c,"""UPDATE workbench.job_execute_log SET due_at=clock_timestamp(),
                callback_receipt=jsonb_set(callback_receipt,'{timing,verifyDeadlineAt}',to_jsonb(clock_timestamp()-interval '1 second'))
                WHERE id=:id""",id=new_id)
            assert await worker.tick()
            assert (await get_attempt(timeout_job))["error_code"]=="DELIVERY_TIMEOUT"
            assert (await svc.detail(scope,timeout_job))["phase"]=="failed"
            # Race an expired first grant against the Workbench revoke. A
            # claim past the PG 45s grant window must lose in either ordering.
            expired_job = await create("expired-claim-race")
            expired_row = await get_attempt(expired_job)
            await due_now(expired_row["id"])
            expired_claim = await worker.claim()
            eb = worker.payload(expired_claim)
            assert expired_claim.id == expired_row["id"] and await worker.mark_sent(expired_claim,eb)
            old_ids = {"requestId":eb["requestId"],"dispatchId":eb["dispatchId"],"executionId":str(uuid4())}
            await due_now(expired_claim.id,expired=True)
            claim_event={**old_ids,"event":"claim","requestSha256":digest({k:v for k,v in eb.items() if k!="dispatchId"})}
            expired_results=await asyncio.gather(apply_callback(db,claim_event,source_scope=source_scope),
                worker.defer_or_revoke(expired_claim),return_exceptions=True)
            assert isinstance(expired_results[0],HTTPException) and expired_results[0].status_code==409
            assert expired_results[1] is None
            revoked=await get_attempt(expired_job)
            assert revoked["state"]=="queued" and revoked["execution_id"] is None and revoked["admitted_at"] is None
            assert revoked["dispatch_retry_count"]==1 and revoked["dispatch_id"] is None
            # Leave this queued job in its new future retry window.
            # Race final timeout settlement against a valid provider callback.
            # The PG job/attempt lock is the single linearization point: either
            # provider fails first, or platform revokes first (409); never revive.
            race_job = await create("race-terminal")
            race_row = await get_attempt(race_job)
            await due_now(race_row["id"])
            race_claim = await worker.claim()
            rb = worker.payload(race_claim)
            assert race_claim.id == race_row["id"] and await worker.mark_sent(race_claim,rb)
            rids = {"requestId":rb["requestId"],"dispatchId":rb["dispatchId"],"executionId":str(uuid4())}
            await apply_callback(db,{**rids,"event":"claim","requestSha256":digest({k:v for k,v in rb.items() if k!="dispatchId"})},source_scope=source_scope)
            async with db.transaction() as c:
                await run(c,"""UPDATE workbench.job_execute_log SET due_at=clock_timestamp(),
                  callback_receipt=jsonb_set(callback_receipt,'{timing,deadlineAt}',to_jsonb(clock_timestamp()-interval '61 seconds')) WHERE id=:id""",id=race_claim.id)
            recovery = await worker.claim()
            assert recovery.id == race_claim.id
            terminal_event = {**rids,"event":"failed","errorCode":"GENERATION_FAILED","errorMessage":"Provider stopped."}
            outcomes = await asyncio.gather(worker.defer_or_revoke(recovery),
                apply_callback(db,terminal_event,source_scope=source_scope),return_exceptions=True)
            state = await get_attempt(race_job)
            assert state["state"]=="failed" and state["released_at"] is not None and state["due_at"] is None
            assert outcomes[0] is None
            if isinstance(outcomes[1],HTTPException):
                assert outcomes[1].status_code==409 and state["callback_receipt"]["platformTimeout"]
            else:
                assert outcomes[1]["applied"] and state["error_code"]=="GENERATION_FAILED"
                assert not state["callback_receipt"].get("platformTimeout")
            # An invalid hot policy pauses admission rather than killing the
            # worker; a reserved but unsent epoch settles without calling AI.
            bad_job = await create("invalid-runtime-policy")
            bad_row = await get_attempt(bad_job)
            await due_now(bad_row["id"])
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value='0'::jsonb WHERE config_group='job_policy' AND config_key=:key",key=source_scope+"_dispatch_retry_base_seconds")
            assert await worker.claim() is None
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value=to_jsonb(CAST(:base AS integer)) WHERE config_group='job_policy' AND config_key=:key",base=base,key=source_scope+"_dispatch_retry_base_seconds")
            reserved = await worker.claim()
            assert reserved.id == bad_row["id"]
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value='0'::jsonb WHERE config_group='job_policy' AND config_key=:key",key=source_scope+"_dispatch_retry_base_seconds")
                # Force takeover of the unsent reservation after worker crash.
                await run(c,"UPDATE workbench.job_execute_log SET lease_until=clock_timestamp()-interval '1 second' WHERE id=:id",id=reserved.id)
            before = len(calls)
            assert await GenerationV24Worker(svc,provider,scope=source_scope).tick()
            assert len(calls) == before
            assert (await get_attempt(bad_job))["error_code"] == "DISPATCH_POLICY_INVALID"
            async with db.transaction() as c:
                await run(c,"UPDATE workbench.common_configs SET config_value=to_jsonb(CAST(:base AS integer)) WHERE config_group='job_policy' AND config_key=:key",base=base,key=source_scope+"_dispatch_retry_base_seconds")
        finally:
            # Isolate shared release-test database without erasing other test data.
            async with db.transaction() as c:
                await run(c,"""UPDATE workbench.job_execute_log SET due_at=clock_timestamp()+interval '1 day'
                  WHERE state='queued' AND job_id IN (SELECT id FROM workbench.generation_jobs WHERE team_id=:team)""",team=team)
            await db.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("http,code", [(422,None),(200,422),(403,None),(200,503),(429,None)])
def test_dispatch_http_error_classification(http,code):
    from workshop_api.receipt_worker import (
        CallbackHTTPProvider,
        ProviderRejected,
        ProviderUnavailable,
    )

    async def scenario():
        def response(request):
            return httpx.Response(http,json={"code":code,"message":"Error","data":None})
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            provider = CallbackHTTPProvider("https://provider.invalid", api_key="test-internal",client=client)
            expected = ProviderRejected if (http in {422,403} or code==422) else ProviderUnavailable
            with pytest.raises(expected) as exc:
                await provider.execute({}, "image")
            assert type(exc.value) is expected

    asyncio.run(scenario())
