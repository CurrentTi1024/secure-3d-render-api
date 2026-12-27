"""Real disposable PostgreSQL checks with explicit fake upstream + in-memory storage."""

import asyncio
import base64
import hashlib
import io
import json
import os
import struct
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from PIL import Image
from sqlalchemy import text

from workshop_api.db import V23Database
from workshop_api.generation_routes import generation_v23_router
from workshop_api.generation_service import GenerationV23Service, ObjectData, Scope, row, run
from workshop_api.receipt_worker import GenerationV23Worker, ProviderUnavailable

DSN = os.environ.get("WORKSHOP_V23_GENERATION_TEST_DSN")
pytestmark = pytest.mark.skipif(
    not DSN, reason="Requires explicitly isolated V2.3 PostgreSQL test database"
)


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


class FakeProvider:
    durable_exact_replay = False
    replay_seconds = 0

    def __init__(self, store):
        self.store = store
        self.payloads = {}
        self.next = "delivering"
        self.execute_count = 0
        self.fail_execute = False

    async def execute(self, payload, source_type):
        self.execute_count += 1
        self.payloads[payload["requestId"]] = payload
        if self.fail_execute:
            raise ProviderUnavailable()
        return {"requestId": payload["requestId"], "state": "accepted"}

    async def receipt(self, request_id, source_type):
        if self.next == "succeeded":
            p = self.payloads[request_id]
            files = []
            for key, mime, raw in [(p["output"]["modelKey"], "model/gltf-binary", glb())] + [
                (key, "image/png", png((512, 360), "RGB"))
                for key in p["output"]["views"].values()
            ]:
                sha = hashlib.sha256(raw).hexdigest()
                await self.store.put_file(
                    p["output"]["bucket"], key, io.BytesIO(raw), mime, sha, len(raw)
                )
                files.append(
                    {"key": key, "bytes": len(raw), "sha256": sha, "contentType": mime}
                )
            return {"requestId": request_id, "state": "succeeded", "files": files}
        if self.next == "failed":
            return {
                "requestId": request_id,
                "state": "failed",
                "errorCode": "GENERATION_FAILED",
                "errorMessage": "Model returned a confirmed failure.",
            }
        return {"requestId": request_id, "state": self.next}


async def seed(db, team, actor):
    async with db.transaction() as c:
        await run(
            c,
            """INSERT INTO workbench.team_workspaces(update_nt,id,official_team_id,team_name,members)
          VALUES('fixture',:id,:team,:team,jsonb_build_array(jsonb_build_object('nt',CAST(:nt AS text),'username',NULL)))""",
            id=team,
            team="TEST-" + str(team),
            nt=actor,
        )
        await run(
            c,
            "UPDATE workbench.job_runtime_config SET max_active=10,max_starts=100,worker_max_active=10,rate_paused_until=NULL,admission_timestamps='[]'::jsonb",
        )
    return Scope(team, actor, "TEST-" + str(team), True, member_verified=True)


async def due_now(db, jid):
    async with db.transaction() as c:
        await run(
            c,
            "UPDATE workbench.job_execute_log SET due_at=clock_timestamp() WHERE job_id=:id",
            id=jid,
        )


async def attempt(db, jid):
    async with db.transaction() as c:
        return await row(
            c,
            "SELECT * FROM workbench.job_execute_log WHERE job_id=:id ORDER BY attempt_no DESC LIMIT 1",
            id=jid,
        )


async def cleanup(db, teams):
    async with db.transaction() as c:
        for team in teams:
            await run(c, "DELETE FROM workbench.assets WHERE workspace_id=:w", w=team)
            await run(c, "DELETE FROM workbench.job_execute_log WHERE workspace_id=:w", w=team)
            await run(c, "DELETE FROM workbench.generation_jobs WHERE workspace_id=:w", w=team)
            await run(c, "DELETE FROM workbench.team_workspaces WHERE id=:w", w=team)
        await run(
            c,
            "UPDATE workbench.job_runtime_config SET max_active=CASE WHEN scope='global' THEN 4 ELSE 2 END,max_starts=2,worker_max_active=2,rate_paused_until=NULL,admission_timestamps='[]'::jsonb",
        )


def test_real_pg_http_generation_lifecycle():
    async def scenario():
        from uuid import UUID

        db = V23Database(DSN, allow_local_plaintext=True)
        teams = [uuid4(), uuid4()]
        s = await seed(db, teams[0], "NT1")
        other = await seed(db, teams[1], "NT2")
        storage = MemoryStore()
        service = GenerationV23Service(db, storage, text_enabled=True)
        provider = FakeProvider(storage)
        worker = GenerationV23Worker(service, provider, scope="image_video")

        async def resolve(req):
            m = s if req.headers.get("x-test-scope") != "other" else other
            return SimpleNamespace(
                workspace_id=m.workspace_id,
                nt=m.actor,
                team_id=m.team_id,
                can_read=True,
                can_edit=True,
                is_admin=False,
                explicit_workspace=False,
                owns_active_team=True,
                admin_role_create_time=None,
                actor_user_id="fixture:"+m.actor,
            )

        app = FastAPI()
        app.include_router(generation_v23_router(service, resolve))

        @app.exception_handler(HTTPException)
        async def handler(req, e):
            return JSONResponse(
                {"code": e.status_code, "message": e.detail, "data": None},
                status_code=200 if e.status_code < 500 else e.status_code,
            )

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                raw = png((2, 2), "RGB")
                mask = base64.b64encode(png((2, 2), "L")).decode()
                rid = str(uuid4())
                selection = {"width": 2, "height": 2, "maskBase64": mask}

                def files(media_sha=None):
                    return [
                        ("requestId", (None, rid)),
                        ("name", (None, "LoadPort")),
                        ("sourceType", (None, "image")),
                        ("mediaSha256", (None, media_sha or hashlib.sha256(raw).hexdigest())),
                        ("selection", ("blob", json.dumps(selection), "application/json")),
                        ("file", ("source.png", raw, "image/png")),
                    ]

                async def call(path, data, other_scope=False):
                    x = await client.post(
                        "/api/workbench/v1/job/" + path,
                        json=data,
                        headers={"x-test-scope": "other"} if other_scope else {},
                    )
                    return x.json()

                response = await client.post("/api/workbench/v1/job/create", files=files())
                assert response.json()["code"] == 0, response.text
                created = response.json()["data"]
                jid = UUID(created["jobId"])
                assert created["attemptNo"] == 1 and created["phase"] == "queued"
                duplicate = await client.post("/api/workbench/v1/job/create", files=files())
                assert duplicate.json()["data"]["jobId"] == str(jid)
                # New request ID cannot reuse the name reserved by the queued job.
                old_rid = rid
                rid = str(uuid4())
                clash = await client.post("/api/workbench/v1/job/create", files=files())
                assert clash.json()["code"] == 409
                assert "model name" in clash.json()["message"].lower()
                rid = old_rid
                # Text and image share the same name namespace.
                clash_text = await call("text-create", {
                    "requestId": str(uuid4()), "name": "loadport", "prompt": "A clamp",
                })
                assert clash_text["code"] == 409
                assert (await call("detail", {"jobId": str(jid)}, True))["code"] == 404
                assert (
                    await call("list", {"page": 1, "pageSize": 9, "sourceType": "image_video"})
                )["data"]["summary"]["queued"] == 1
                assert await worker.tick()
                a = await attempt(db, jid)
                assert a["state"] == "running" and a["released_at"] is None
                await due_now(db, jid)
                assert await worker.tick()
                a = await attempt(db, jid)
                released = a["released_at"]
                assert released is not None and a["provider_state"] == "delivering"
                provider.next = "succeeded"
                await due_now(db, jid)
                assert await worker.tick()
                a = await attempt(db, jid)
                assert a["state"] == "succeeded" and a["released_at"] == released, a
                detail = (await call("detail", {"jobId": str(jid)}))["data"]
                assert detail["phase"] == "pending_review", detail
                preview = await client.post(
                    "/api/workbench/v1/job/preview",
                    json={"jobId": str(jid), "attemptNo": 1, "view": "front"},
                )
                assert preview.headers[
                    "content-type"
                ] == "image/png" and preview.content.startswith(b"\x89PNG")
                did = str(uuid4())
                decision = {
                    "jobId": str(jid),
                    "attemptNo": 1,
                    "requestId": did,
                    "action": "save",
                    "name": "Checked",
                }
                first = (await call("decide", decision))["data"]
                assert first["name"] == "SINGLE-Checked"
                second = await call("decide", decision)
                assert second["data"] == first
                assert (await call("decide", {**decision, "requestId": str(uuid4())}))[
                    "code"
                ] == 409
                assert (await call("detail", {"jobId": str(jid)}))["data"]["phase"] == "saved"
                saved_clash = await call("text-create", {
                    "requestId": str(uuid4()), "name": "Ｃｈｅｃｋｅｄ", "prompt": "A clamp",
                })
                assert saved_clash["code"] == 409

                async def revoked():
                    return Scope(s.workspace_id, "NT-admin", s.team_id, False, False)

                async with db.transaction() as c:
                    grant_id = await c.scalar(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('NT-admin',1,'fixture') ON CONFLICT(nt) DO UPDATE SET update_nt=EXCLUDED.update_nt RETURNING create_time"))
                admin = Scope(s.workspace_id, "NT-admin", s.team_id, True, True, True, False, grant_id)
                with pytest.raises(HTTPException) as deny:
                    await service.preview(admin, jid, 1, "front", reauthorize=revoked)
                assert deny.value.status_code == 403
                assert await service.cleanup_input()
                async with db.transaction() as c:
                    old = await row(
                        c,
                        "SELECT input_state,input_payload FROM workbench.generation_jobs WHERE id=:id",
                        id=jid,
                    )
                assert (
                    old["input_state"] == "deleted"
                    and old["input_payload"]["mediaKey"] not in storage.objects
                )
                assert (
                    await client.post(
                        "/api/workbench/v1/job/preview",
                        json={"jobId": str(jid), "attemptNo": 1, "view": "front"},
                    )
                ).status_code == 200
                # A failed upload is attempt 0 and does not enter the worker queue.
                rid = str(uuid4())
                failed = await client.post("/api/workbench/v1/job/create", files=files("0" * 64))
                assert failed.json()["code"] == 422
                status = (
                    await call("list", {"page": 1, "pageSize": 9, "phase": "upload_failed"})
                )["data"]
                assert status["items"][0]["attemptNo"] == 0
                # Text create is internal platform contract; fake provider, explicitly not official.
                text_rid = str(uuid4())
                tx = await call(
                    "text-create",
                    {
                        "requestId": text_rid,
                        "name": "Gripper",
                        "prompt": "A small clamp",
                        "options": {"format": "glb"},
                    },
                )
                tjid = UUID(tx["data"]["jobId"])
                tw = GenerationV23Worker(service, provider, scope="text")
                provider.fail_execute = True
                provider.next = "unknown"
                assert await tw.tick()
                a = await attempt(db, tjid)
                assert (
                    a["state"] == "reconciling"
                    and a["released_at"] is None
                    and a["observed_state"] == "transport_error"
                )
                await due_now(db, tjid)
                assert await tw.tick()
                a = await attempt(db, tjid)
                assert a["released_at"] is None and a["provider_state"] is None
                provider.next = "failed"
                await due_now(db, tjid)
                assert await tw.tick()
                a = await attempt(db, tjid)
                assert a["state"] == "failed" and a["released_at"] is not None
                retry = {"jobId": str(tjid), "requestId": str(uuid4()), "expectedAttemptNo": 1}
                assert (await call("retry", {**retry, "requestId": text_rid}))["code"] == 409
                new = (await call("retry", retry))["data"]
                assert new["attemptNo"] == 2
                assert (await call("retry", retry))["data"] == new
                assert (await call("retry", {**retry, "requestId": str(uuid4())}))[
                    "code"
                ] == 409
                assert provider.execute_count == 2
        finally:
            await cleanup(db, teams)
            await db.dispose()

    asyncio.run(scenario())


def test_real_pg_admin_generation_delegation():
    """Real PG + in-memory storage + synthetic provider; no external authority."""

    async def scenario():
        from uuid import UUID

        from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter

        db = V23Database(DSN, allow_local_plaintext=True)
        teams = [uuid4(), uuid4()]
        owner = await seed(db, teams[0], "owner")
        await seed(db, teams[1], "other")
        actor = "admin-" + uuid4().hex[:10]
        async with db.transaction() as c:
            await c.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(:nt,1,'fixture')"),{"nt":actor})
        claims = {
            "admin": OfficialClaims(actor, "fixture:" + actor),
            "owner": OfficialClaims('owner', "fixture:" + 'owner'),
            "other": OfficialClaims('other', "fixture:" + 'other'),
            "judge": OfficialClaims('judge', "fixture:" + 'judge'),
        }

        async def verify(token):
            return claims.get(token)

        identity = OfficialIdentityAdapter(db, verify)
        store = MemoryStore()
        svc = GenerationV23Service(db, store, text_enabled=True)
        app = FastAPI()
        app.include_router(generation_v23_router(svc, identity.resolve))
        provider = FakeProvider(store)
        image = GenerationV23Worker(svc, provider, scope="image_video")
        text_worker = GenerationV23Worker(svc, provider, scope="text")
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:

                async def call(
                    path, payload=None, *, token="admin", target=teams[0], code=200, files=None
                ):
                    headers = {"Authorization": f"Bearer {token}"}
                    if target is not None:
                        headers["X-Workspace-Id"] = str(target)
                    resp = await client.post(
                        "/api/workbench/v1/job/" + path, json=payload, files=files, headers=headers
                    )
                    assert resp.status_code == code, (path, resp.text)
                    return resp

                payload = {"requestId": str(uuid4()), "name": "AdminText", "prompt": "A clamp"}
                # A default foreign team is read-only until explicitly selected;
                # a valid request without write authorization is a 403, not 422 validation.
                await call("text-create", payload, target=None, code=403)
                await call("text-create", payload, token="other", code=403)
                await call("text-create", payload, token="judge", code=403)
                created = (await call("text-create", payload)).json()["data"]
                tjid = UUID(created["jobId"])
                assert (await call("text-create", payload)).json()["data"] == created
                await call("detail", {"jobId": created["jobId"]}, target=teams[1], code=404)
                await call("detail", {"jobId": created["jobId"]}, token="owner")
                provider.next = "failed"
                assert await text_worker.tick()
                await due_now(db, tjid)
                assert await text_worker.tick()
                assert (await attempt(db, tjid))["state"] == "failed"
                retry = {"jobId": str(tjid), "requestId": str(uuid4()), "expectedAttemptNo": 1}
                retried = (await call("retry", retry)).json()["data"]
                assert retried["attemptNo"] == 2
                assert (await call("retry", retry)).json()["data"] == retried
                raw = png((2, 2), "RGB")
                mask = base64.b64encode(png((2, 2), "L")).decode()
                files = [
                    ("requestId", (None, str(uuid4()))),
                    ("name", (None, "AdminImage")),
                    ("sourceType", (None, "image")),
                    ("mediaSha256", (None, hashlib.sha256(raw).hexdigest())),
                    (
                        "selection",
                        (
                            None,
                            json.dumps({"width": 2, "height": 2, "maskBase64": mask}),
                            "application/json",
                        ),
                    ),
                    ("file", ("source.png", raw, "image/png")),
                ]
                created_img = (await call("create", files=files)).json()["data"]
                ijid = UUID(created_img["jobId"])
                provider.next = "succeeded"
                assert await image.tick()
                await due_now(db, ijid)
                assert await image.tick()
                assert (await attempt(db, ijid))["state"] == "succeeded"
                assert (
                    await call("preview", {"jobId": str(ijid), "attemptNo": 1, "view": "front"})
                ).headers["content-type"] == "image/png"
                decision = {
                    "jobId": str(ijid),
                    "attemptNo": 1,
                    "requestId": str(uuid4()),
                    "action": "save",
                }
                saved = (await call("decide", decision)).json()["data"]
                assert saved["state"] == "saved"
                async with db.transaction() as c:
                    j = await row(
                        c,
                        "SELECT workspace_id,created_by FROM workbench.generation_jobs WHERE id=:id",
                        id=ijid,
                    )
                    assert j == {"workspace_id": teams[0], "created_by": actor}
                    asset = await row(
                        c,
                        "SELECT workspace_id,created_by,decided_by,model_key FROM workbench.assets WHERE id=CAST(:id AS uuid)",
                        id=saved["assetId"],
                    )
                    assert (
                        asset["workspace_id"] == teams[0]
                        and asset["created_by"] == asset["decided_by"] == actor
                    )
                    assert asset["model_key"].startswith(
                        f"robotic_workshop/3d_workbench/{owner.team_id}/"
                    )
                    retry_actor = await row(
                        c,
                        "SELECT requested_by FROM workbench.job_execute_log WHERE job_id=:id AND attempt_no=2",
                        id=tjid,
                    )
                    assert retry_actor["requested_by"] == actor
                async with db.transaction() as c:
                    await c.execute(text("DELETE FROM workbench.user_roles WHERE nt=:nt"),{"nt":actor})
                await call("text-create", {**payload, "requestId": str(uuid4())}, code=403)
                async with db.transaction() as c:
                    await c.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(:nt,1,'fixture')"),{"nt":actor})
                async with db.transaction() as c:
                    await run(
                        c,
                        "UPDATE workbench.team_workspaces SET members='[]'::jsonb WHERE id=:id",
                        id=teams[0],
                    )
                await call("text-create", {**payload, "requestId": str(uuid4())}, token="owner", code=403)
        finally:
            await cleanup(db, teams)
            async with db.transaction() as c:
                await run(
                    c, "DELETE FROM workbench.user_roles WHERE nt=:nt", nt=actor
                )
            await db.dispose()

    asyncio.run(scenario())


def test_concurrent_claims_and_stale_fence():
    async def scenario():

        db = V23Database(DSN, allow_local_plaintext=True)
        team = uuid4()
        scope = await seed(db, team, "NT1")
        store = MemoryStore()
        svc = GenerationV23Service(db, store, text_enabled=True)
        provider = FakeProvider(store)
        a = GenerationV23Worker(svc, provider, scope="text")
        b = GenerationV23Worker(svc, provider, scope="text")
        try:
            await svc.create_text(scope, uuid4(), "A", "Test", {})
            await svc.create_text(scope, uuid4(), "B", "Test", {})
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET max_active=1 WHERE scope='global'",
                )
            one, two = await asyncio.gather(a.claim(), b.claim())
            assert (one is None) != (two is None)
            owner, old = (a, one) if one is not None else (b, two)
            next_worker = b if owner is a else a
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_execute_log SET lease_until=clock_timestamp()-interval '1 second' WHERE id=:id",
                    id=old.id,
                )
            new = await next_worker.claim()
            assert new.id == old.id and new.fence == old.fence + 1
            assert not await owner.mark_sent(old, owner.payload(old))
            assert await next_worker.mark_sent(new, next_worker.payload(new))
            assert not await next_worker.observe(
                new,
                "failed",
                {
                    "requestId": str(new.id),
                    "state": "failed",
                    "errorCode": "E",
                    "errorMessage": "Failed.",
                },
            )
            assert await owner.claim() is not None
        finally:
            await cleanup(db, [team])
            await db.dispose()

    asyncio.run(scenario())


def test_invalid_provider_state_retains_slot():
    async def scenario():
        from uuid import UUID

        db = V23Database(DSN, allow_local_plaintext=True)
        team = uuid4()
        scope = await seed(db, team, "NT1")
        store = MemoryStore()
        svc = GenerationV23Service(db, store, text_enabled=True)

        class Malformed(FakeProvider):
            async def execute(self, payload, source_type):
                self.payloads[payload["requestId"]] = payload
                return {"requestId": payload["requestId"], "state": []}

        provider = Malformed(store)
        worker = GenerationV23Worker(svc, provider, scope="text")
        try:
            created = await svc.create_text(scope, uuid4(), "Poison", "Test", {})
            jid = UUID(created["jobId"])
            assert await worker.tick()
            a = await attempt(db, jid)
            assert (
                a["provider_state"] is None
                and a["released_at"] is None
                and a["state"] == "reconciling"
            )
            provider.next = "failed"
            await due_now(db, jid)
            assert await worker.tick()
            assert (await attempt(db, jid))["state"] == "failed"
        finally:
            await cleanup(db, [team])
            await db.dispose()

    asyncio.run(scenario())


def test_orphan_upload_gc_never_touches_current_or_future_fence():
    async def scenario():
        from datetime import datetime, timedelta, timezone

        from workshop_api.generation_input import validate_metadata
        from workshop_api.generation_service import prefix

        db = V23Database(DSN, allow_local_plaintext=True)
        team = uuid4()
        scope = await seed(db, team, "NT1")

        class Listed(MemoryStore):
            async def list_job_input(self, bucket, p):
                return [
                    {"key": k, "lastModified": datetime.now(timezone.utc) - timedelta(hours=2)}
                    for k in self.objects
                    if k.startswith(p + "/")
                ]

        store = Listed()
        svc = GenerationV23Service(db, store, text_enabled=True)
        try:
            raw = png((2, 2), "RGB")
            mask = base64.b64encode(png((2, 2), "L")).decode()
            meta = validate_metadata(
                {
                    "requestId": str(uuid4()).encode(),
                    "name": b"Old upload",
                    "sourceType": b"image",
                    "mediaSha256": hashlib.sha256(raw).hexdigest().encode(),
                    "selection": json.dumps(
                        {"width": 2, "height": 2, "maskBase64": mask}
                    ).encode(),
                }
            )
            old = await svc.reserve_upload(scope, meta)
            async with db.transaction() as c:
                job = await row(
                    c,
                    "SELECT created_at FROM workbench.generation_jobs WHERE id=:id",
                    id=old.job_id,
                )
                await run(
                    c,
                    "UPDATE workbench.generation_jobs SET upload_lease_until=clock_timestamp()-interval '1 second' WHERE id=:id",
                    id=old.job_id,
                )
            new = await svc.reserve_upload(scope, meta)
            assert new.fence == old.fence + 1
            base = f"{prefix(scope.team_id, job['created_at'])}/jobs/{old.job_id}/input"
            stale = f"{base}/{old.fence}-{old.owner}/source.png"
            current = f"{base}/{new.fence}-{new.owner}/source.png"
            future = f"{base}/{new.fence + 1}-{uuid4()}/source.png"
            for key in [stale, current, future]:
                await store.put_file(
                    store.bucket, key, io.BytesIO(raw), "image/png", meta.media_sha, len(raw)
                )
            assert await svc.collect_orphan_garbage() == 1
            assert (
                stale not in store.objects
                and current in store.objects
                and future in store.objects
            )
            with pytest.raises(HTTPException) as exc:
                await svc.finish_upload(scope, old, meta, io.BytesIO(raw), len(raw))
            assert exc.value.status_code == 409
            await svc.finish_upload(scope, new, meta, io.BytesIO(raw), len(raw))
        finally:
            await cleanup(db, [team])
            await db.dispose()

    asyncio.run(scenario())


def test_confirmed_failed_delivery_gc_exact_keys():
    async def scenario():
        from uuid import UUID

        db = V23Database(DSN, allow_local_plaintext=True)
        team = uuid4()
        scope = await seed(db, team, "NT1")
        store = MemoryStore()
        svc = GenerationV23Service(db, store, text_enabled=True)
        provider = FakeProvider(store)
        worker = GenerationV23Worker(svc, provider, scope="text")
        try:
            created = await svc.create_text(scope, uuid4(), "Failed", "Test", {})
            jid = UUID(created["jobId"])
            await worker.tick()
            provider.next = "failed"
            await due_now(db, jid)
            await worker.tick()
            a = await attempt(db, jid)
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET created_at=clock_timestamp()-interval '3 hours',
                 admitted_at=clock_timestamp()-interval '3 hours',sent_at=clock_timestamp()-interval '3 hours',
                 released_at=clock_timestamp()-interval '2 hours',finished_at=clock_timestamp()-interval '2 hours' WHERE id=:id""",
                    id=a["id"],
                )
                asset = await row(
                    c,
                    "SELECT model_key,preview_keys FROM workbench.assets WHERE attempt_id=:id",
                    id=a["id"],
                )
            keys = [asset["model_key"], *asset["preview_keys"].values()]
            raw = b"abandoned"
            sha = hashlib.sha256(raw).hexdigest()
            for key in keys + ["unrelated/key.png"]:
                await store.put_file(
                    store.bucket, key, io.BytesIO(raw), "image/png", sha, len(raw)
                )
            assert await svc.collect_failed_delivery_garbage()
            assert set(store.objects) == {"unrelated/key.png"}
        finally:
            await cleanup(db, [team])
            await db.dispose()

    asyncio.run(scenario())


def test_http_image_provider_contract_paths_and_envelope():
    from workshop_api.receipt_worker import Image2CADProvider, ProviderUnavailable

    async def scenario():
        rid = str(uuid4())
        seen = []

        def handle(req):
            seen.append(req.url.path)
            assert "authorization" not in req.headers
            if req.url.path.endswith("execute"):
                assert json.loads(req.content)["requestId"] == rid
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "message": "Success",
                        "data": {"requestId": rid, "state": "accepted"},
                    },
                )
            if req.url.path.endswith("receipt"):
                return httpx.Response(
                    200,
                    content=b'{"code":0,"code":0,"message":"Success","data":{}}',
                    headers={"content-type": "application/json"},
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            provider = Image2CADProvider("https://model.example.invalid", client=client)
            assert (await provider.execute({"requestId": rid}, "image"))["state"] == "accepted"
            with pytest.raises(ProviderUnavailable):
                await provider.receipt(rid, "image")
        assert seen == ["/api/image2cad/v1/reconstruction/execute", "/api/image2cad/v1/reconstruction/receipt"]

    asyncio.run(scenario())


def test_provider_rejects_huge_progress_slow_drip_and_injected_credentials():
    from workshop_api.receipt_worker import Claim, Image2CADProvider

    rid = uuid4()
    claim = Claim({"id": rid, "fence": 1}, 240, 30, 30)
    with pytest.raises(ProviderUnavailable):
        GenerationV23Worker.inspect_state(
            claim, {"requestId": str(rid), "state": "running", "progress": 10**1000}
        )

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                await asyncio.sleep(0.01)
                yield b"x"

    async def scenario():
        def handler(req):
            assert "authorization" not in req.headers and "cookie" not in req.headers
            assert "x-workspace-id" not in req.headers and "x-expected-workspace-id" not in req.headers
            assert req.headers["accept-encoding"] == "identity"
            if req.url.path.endswith("execute"):
                return httpx.Response(
                    200, headers={"content-type": "application/json"}, stream=SlowBody()
                )
            return httpx.Response(
                200,
                headers={"content-type": "application/json", "content-encoding": "gzip"},
                content=b"not actually compressed",
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers={
                "Authorization": "Bearer should-not-leak",
                "Cookie": "session=private",
                "X-Workspace-Id": "private-scope",
                "X-Expected-Workspace-Id": "private-scope",
            },
        ) as client:
            provider = Image2CADProvider(
                "https://model.example.invalid", client=client, deadline_seconds=0.05
            )
            with pytest.raises(ProviderUnavailable):
                await provider.execute({"requestId": str(rid)}, "image")
            with pytest.raises(ProviderUnavailable):
                await provider.receipt(str(rid), "image")

    asyncio.run(scenario())


def test_four_replicas_75_team_admission_and_source_limits():
    """Actual PG, 8 logical workers across 4 Pods. Upstream is a deterministic stub.

    The 60-second rate window is advanced by changing test admission timestamps,
    not a claim about measured production AI completion throughput.
    """
    from workshop_api.generation_input import validate_metadata

    async def scenario():
        db = V23Database(DSN, allow_local_plaintext=True)
        teams = []
        store = MemoryStore()
        svc = GenerationV23Service(db, store, text_enabled=True)
        provider = FakeProvider(store)
        workers = [
            GenerationV23Worker(svc, provider, scope=scope)
            for _ in range(4)
            for scope in ("image_video", "text")
        ]
        try:
            raw = png((2, 2), "RGB")
            mask = base64.b64encode(png((2, 2), "L")).decode()
            for index in range(75):
                team = uuid4()
                teams.append(team)
                scope = await seed(db, team, f"TEST_{index}")
                if index % 2:
                    await svc.create_text(scope, uuid4(), f"Task {index}", "Test", {})
                else:
                    meta = validate_metadata(
                        {
                            "requestId": str(uuid4()).encode(),
                            "name": f"Task {index}".encode(),
                            "sourceType": b"image",
                            "mediaSha256": hashlib.sha256(raw).hexdigest().encode(),
                            "selection": json.dumps(
                                {"width": 2, "height": 2, "maskBase64": mask}
                            ).encode(),
                        }
                    )
                    reserve = await svc.reserve_upload(scope, meta)
                    await svc.finish_upload(scope, reserve, meta, io.BytesIO(raw), len(raw))
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_runtime_config SET
                    max_active=CASE WHEN scope='global' THEN 4 ELSE 2 END,
                    max_starts=2,window_seconds=60,worker_max_active=2""",
                )
                total = await row(
                    c,
                    "SELECT count(*) AS n FROM workbench.job_execute_log "
                    "WHERE workspace_id=ANY(CAST(:teams AS uuid[]))",
                    teams=teams,
                )
                assert total["n"] == 75

            async def burst():
                # 8 worker identities, each simultaneously making a DB claim.
                return [
                    pair
                    for pair in zip(
                        workers, await asyncio.gather(*(w.claim() for w in workers))
                    )
                    if pair[1] is not None
                ]

            async def counts():
                async with db.transaction() as c:
                    active = await row(
                        c,
                        """SELECT count(*) AS total,
                        count(*) FILTER(WHERE j.source_type='text') texts,
                        count(*) FILTER(WHERE j.source_type<>'text') images
                        FROM workbench.job_execute_log e JOIN workbench.generation_jobs j
                        ON j.id=e.job_id WHERE e.admitted_at IS NOT NULL
                        AND e.released_at IS NULL AND e.workspace_id=ANY(CAST(:teams AS uuid[]))""",
                        teams=teams,
                    )
                    assert (
                        active["total"] <= 4 and active["texts"] <= 2 and active["images"] <= 2
                    )
                    per_worker = await row(
                        c,
                        """SELECT coalesce(max(n),0) AS n FROM
                        (SELECT count(*) n FROM workbench.job_execute_log
                        WHERE admitted_at IS NOT NULL AND released_at IS NULL
                        AND workspace_id=ANY(CAST(:teams AS uuid[]))
                        GROUP BY admission_worker) x""",
                        teams=teams,
                    )
                    assert per_worker["n"] <= 2
                    return active["total"]

            first = await burst()
            assert len(first) == 2 and await counts() == 2
            assert not await burst()  # start quota, not model queue length
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log
                    SET admitted_at=clock_timestamp()-interval '61 seconds'
                    WHERE admitted_at IS NOT NULL AND workspace_id=ANY(CAST(:teams AS uuid[]))""",
                    teams=teams,
                )
            async with db.transaction() as c:
                await run(
                    c, "UPDATE workbench.job_runtime_config SET admission_timestamps='[]'::jsonb"
                )
            second = await burst()
            assert len(second) == 2 and await counts() == 4
            assert len({c.id for _, c in first + second}) == 4
            assert not await burst()  # all four global slots occupied

            worker, chosen = first[0]
            assert await worker.mark_sent(chosen, worker.payload(chosen))
            # Unconfirmed receipt must not release the GPU admission slot.
            await worker.observe(chosen, "unknown")
            assert await counts() == 4
            assert not await burst()
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log
                    SET due_at=clock_timestamp()-interval '1 second',
                        lease_until=clock_timestamp()-interval '1 second',
                        lease_owner=:owner WHERE id=:id""",
                    owner=worker.worker_id,
                    id=chosen.id,
                )
            takeover = next(w for w in workers if w.scope == worker.scope and w is not worker)
            recovered = await takeover.claim()
            assert recovered.id == chosen.id and recovered.fence > chosen.fence
            assert not await worker.mark_sent(chosen, worker.payload(chosen))
            await takeover.observe(
                recovered, "delivering", {"requestId": str(recovered.id), "state": "delivering"}
            )
            assert await counts() == 3
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log
                    SET admitted_at=clock_timestamp()-interval '62 seconds'
                    WHERE admitted_at IS NOT NULL AND sent_at IS NULL
                    AND workspace_id=ANY(CAST(:teams AS uuid[]))""",
                    teams=teams,
                )
            async with db.transaction() as c:
                await run(
                    c, "UPDATE workbench.job_runtime_config SET admission_timestamps='[]'::jsonb"
                )
            third = await burst()
            assert len(third) == 1 and await counts() == 4
        finally:
            await cleanup(db, teams)
            await db.dispose()

    asyncio.run(scenario())


def test_admission_keeps_old_unreleased_and_longer_scope_recent_starts():
    """Historical pruning must preserve permits and the longer independent window."""

    async def scenario():
        db = V23Database(DSN, allow_local_plaintext=True)
        team = uuid4()
        store = MemoryStore()
        svc = GenerationV23Service(db, store, text_enabled=True)
        worker = GenerationV23Worker(svc, FakeProvider(store), scope="text")
        try:
            scope = await seed(db, team, "WINDOW_TEST")
            for i in range(3):
                await svc.create_text(scope, uuid4(), f"Window {i}", "Test", {})
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_runtime_config SET
                max_active=2,worker_max_active=2,
                max_starts=CASE WHEN scope='text' THEN 1 ELSE 10 END,
                window_seconds=CASE WHEN scope='text' THEN 120 ELSE 30 END""",
                )
            first = await worker.claim()
            assert first is not None
            assert await worker.mark_sent(first, worker.payload(first))
            await worker.observe(
                first,
                "failed",
                {
                    "requestId": str(first.id),
                    "state": "failed",
                    "errorCode": "GENERATION_FAILED",
                    "errorMessage": "Confirmed test failure.",
                },
            )
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET
                admitted_at=clock_timestamp()-interval '80 seconds',
                created_at=clock_timestamp()-interval '80 seconds'
                WHERE id=:id""",
                    id=first.id,
                )
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_runtime_config SET admission_timestamps=jsonb_build_array(
                  (extract(epoch FROM (clock_timestamp()-interval '80 seconds'))*1000000)::bigint)
                  WHERE scope IN ('global','text')""",
                )
            # Outside the global window, but still a released start in text's 120s window.
            assert await worker.claim() is None
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET
                admitted_at=clock_timestamp()-interval '130 seconds',
                created_at=clock_timestamp()-interval '130 seconds'
                WHERE id=:id""",
                    id=first.id,
                )
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_runtime_config SET admission_timestamps=jsonb_build_array(
                  (extract(epoch FROM (clock_timestamp()-interval '130 seconds'))*1000000)::bigint)
                  WHERE scope IN ('global','text')""",
                )
            second = await worker.claim()
            assert second is not None and second.id != first.id
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET
                admitted_at=clock_timestamp()-interval '130 seconds',
                created_at=clock_timestamp()-interval '130 seconds'
                WHERE id=:id""",
                    id=second.id,
                )
                await run(c, "UPDATE workbench.job_runtime_config SET max_active=1")
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_runtime_config SET admission_timestamps='[]'::jsonb""",
                )
            # The old, still unresolved permit must count even outside both windows.
            assert await worker.claim() is None
            assert await worker.mark_sent(second, worker.payload(second))
            await worker.observe(
                second,
                "failed",
                {
                    "requestId": str(second.id),
                    "state": "failed",
                    "errorCode": "GENERATION_FAILED",
                    "errorMessage": "Confirmed test failure.",
                },
            )
            third = await worker.claim()
            assert third is not None and third.id not in {first.id, second.id}
        finally:
            await cleanup(db, [team])
            async with db.transaction() as c:
                await run(c, "UPDATE workbench.job_runtime_config SET window_seconds=60")
            await db.dispose()

    asyncio.run(scenario())


def test_v24_closed_admission_and_mixed_callback_text_rate():
    from workshop_api.generation_input import validate_metadata
    from workshop_api.v24_generation_worker import GenerationV24Worker

    async def scenario():
        db = V23Database(DSN, allow_local_plaintext=True)
        team = uuid4()
        store = MemoryStore()
        service = GenerationV23Service(db, store, text_enabled=True, callback_enabled=True)
        legacy = GenerationV23Service(db, store, text_enabled=True)
        raw = png((2, 2), "RGB")
        mask = base64.b64encode(png((2, 2), "L")).decode()

        def metadata():
            return validate_metadata(
                {
                    "requestId": str(uuid4()).encode(),
                    "name": b"Drain test",
                    "sourceType": b"image",
                    "mediaSha256": hashlib.sha256(raw).hexdigest().encode(),
                    "selection": json.dumps(
                        {"width": 2, "height": 2, "maskBase64": mask}
                    ).encode(),
                }
            )

        try:
            scope = await seed(db, team, "V24_DRAIN")
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24' WHERE scope='image_video'",
                )
            meta = metadata()
            reservation = await service.reserve_upload(scope, meta)
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET admission_open=false WHERE scope='image_video'",
                )
            with pytest.raises(HTTPException) as err:
                await service.reserve_upload(scope, metadata())
            assert err.value.status_code == 503
            with pytest.raises(HTTPException):
                await legacy.reserve_upload(scope, meta)
            duplicate = await service.reserve_upload(scope, meta)
            assert duplicate.job_id == reservation.job_id and duplicate.owner is None
            await service.finish_upload(scope, reservation, meta, io.BytesIO(raw), len(raw))
            await service.create_text(scope, uuid4(), "Text drain", "Prompt", {})
            async with db.transaction() as c:
                await run(c, "UPDATE workbench.job_runtime_config SET max_starts=1")
            visual = GenerationV24Worker(service, FakeProvider(store), scope="image_video")
            text_worker = GenerationV23Worker(service, FakeProvider(store), scope="text")
            old = GenerationV23Worker(legacy, FakeProvider(store), scope="image_video")
            assert await old.claim() is None
            claim = await visual.claim()
            assert claim is not None
            await visual.defer_or_revoke(claim, 1)
            assert await text_worker.claim() is None  # BUSY still counts globally
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET admission_timestamps='[]'::jsonb WHERE scope='global'",
                )
            assert await text_worker.claim() is not None
        finally:
            await cleanup(db, [team])
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET provider_protocol='receipt_v23',admission_open=true WHERE scope='image_video'",
                )
            await db.dispose()

    asyncio.run(scenario())


def test_v24_callback_four_replicas_75_team_capacity_and_shrink():
    """Real PG contention; V2.4 callback grants on both sources, not legacy receipt mode."""
    from workshop_api.generation_input import digest, validate_metadata
    from workshop_api.v24_callback import apply_callback
    from workshop_api.v24_generation_worker import GenerationV24Worker

    async def scenario():
        db = V23Database(DSN, allow_local_plaintext=True)
        teams = []
        storage = MemoryStore()
        service = GenerationV23Service(
            db, storage, text_enabled=True, callback_enabled=True, text_callback_enabled=True
        )
        # Each logical Worker has its own DB engine/pool. The only shared
        # admission authority is PostgreSQL, not a process-local mutex or pool.
        worker_dbs = [V23Database(DSN, allow_local_plaintext=True) for _ in range(8)]
        workers = [
            GenerationV24Worker(
                GenerationV23Service(
                    worker_db,
                    storage,
                    text_enabled=True,
                    callback_enabled=True,
                    text_callback_enabled=True,
                ),
                FakeProvider(storage),
                scope=scope,
            )
            for worker_db, scope in zip(worker_dbs, ("image_video", "text") * 4)
        ]
        try:
            raw = png((2, 2), "RGB")
            mask = base64.b64encode(png((2, 2), "L")).decode()
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24' WHERE scope IN ('image_video','text')",
                )
            for i in range(75):
                team = uuid4()
                teams.append(team)
                scope = await seed(db, team, f"CALLBACK_{i}")
                if i % 2:
                    await service.create_text(
                        scope, uuid4(), f"Task {i}", "Robot gripper", {"format": "urdf"}
                    )
                else:
                    meta = validate_metadata(
                        {
                            "requestId": str(uuid4()).encode(),
                            "name": f"Task {i}".encode(),
                            "sourceType": b"image",
                            "mediaSha256": hashlib.sha256(raw).hexdigest().encode(),
                            "selection": json.dumps(
                                {"width": 2, "height": 2, "maskBase64": mask}
                            ).encode(),
                        }
                    )
                    reservation = await service.reserve_upload(scope, meta)
                    await service.finish_upload(
                        scope, reservation, meta, io.BytesIO(raw), len(raw)
                    )
            async with db.transaction() as c:
                await run(
                    c,
                    """UPDATE workbench.job_runtime_config SET
                    max_active=CASE scope WHEN 'global' THEN 4 WHEN 'image_video' THEN 3 ELSE 2 END,
                    max_starts=CASE WHEN scope='global' THEN 4 ELSE 100 END,
                    window_seconds=60,worker_max_active=CASE WHEN scope='text' THEN 0 ELSE 1 END,
                    rate_paused_until=NULL,admission_timestamps='[]'::jsonb""",
                )
                assert (
                    await row(
                        c,
                        "SELECT count(*) AS n FROM workbench.job_execute_log WHERE workspace_id=ANY(CAST(:teams AS uuid[]))",
                        teams=teams,
                    )
                )["n"] == 75

            async def burst():
                return [
                    (w, claim)
                    for w, claim in zip(
                        workers, await asyncio.gather(*(w.claim() for w in workers))
                    )
                    if claim
                ]

            async def active():
                async with db.transaction() as c:
                    return await row(
                        c,
                        """SELECT count(*) AS n,
                        count(*) FILTER(WHERE j.source_type='text') AS texts,
                        count(*) FILTER(WHERE j.source_type<>'text') AS images
                        FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                        WHERE e.workspace_id=ANY(CAST(:teams AS uuid[])) AND e.admitted_at IS NOT NULL AND e.released_at IS NULL""",
                        teams=teams,
                    )

            async def grant(w, claim):
                payload = w.payload(claim)
                assert await w.mark_sent(claim, payload)
                owner = {
                    "requestId": payload["requestId"],
                    "dispatchId": payload["dispatchId"],
                    "executionId": str(uuid4()),
                }
                event = {
                    **owner,
                    "event": "claim",
                    "requestSha256": digest(
                        {k: v for k, v in payload.items() if k != "dispatchId"}
                    ),
                }
                ack = await apply_callback(db, event, source_scope=w.scope)
                assert ack["granted"] is True
                assert await apply_callback(db, event, source_scope=w.scope) == ack
                with pytest.raises(HTTPException) as conflict:
                    await apply_callback(
                        db, {**event, "executionId": str(uuid4())}, source_scope=w.scope
                    )
                assert conflict.value.status_code == 409
                return w.scope, owner

            async def finish(scope, owner):
                event = {
                    **owner,
                    "event": "failed",
                    "errorCode": "GENERATION_FAILED",
                    "errorMessage": "Synthetic provider confirmed stop.",
                }
                result = await apply_callback(db, event, source_scope=scope)
                assert result["applied"] is True
                assert await apply_callback(db, event, source_scope=scope) == result

            first = await burst()
            assert len(first) == 4 and len({claim.id for _, claim in first}) == 4
            assert not await burst()
            counts = await active()
            assert counts["n"] == 4 and 1 <= counts["texts"] <= 2 and 2 <= counts["images"] <= 3
            owners = await asyncio.gather(*(grant(w, claim) for w, claim in first))
            assert not await burst()  # grant does not release compute slots.
            await asyncio.gather(*(finish(scope, owner) for scope, owner in owners[:2]))
            assert (await active())["n"] == 2
            assert (
                not await burst()
            )  # released slots still count as starts in the rolling window.
            async with db.transaction() as c:
                # Advance only this disposable test's durable ledger; no production SQL bypass.
                await run(
                    c, "UPDATE workbench.job_runtime_config SET admission_timestamps='[]'::jsonb"
                )
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET max_active=2 WHERE scope='global'",
                )
            assert not await burst()  # cap shrink does not evict already granted work.
            await finish(*owners[2])
            second = await burst()
            assert len(second) == 1 and second[0][1].id not in {claim.id for _, claim in first}
            assert (await active())["n"] == 2
            new_owner = await grant(*second[0])
            await asyncio.gather(finish(*owners[3]), finish(*new_owner))
            assert (await active())["n"] == 0
        finally:
            await cleanup(db, teams)
            async with db.transaction() as c:
                await run(
                    c,
                    "UPDATE workbench.job_runtime_config SET provider_protocol='receipt_v23',admission_open=true WHERE scope IN ('image_video','text')",
                )
            await asyncio.gather(*(worker_db.dispose() for worker_db in worker_dbs))
            await db.dispose()

    asyncio.run(scenario())


def test_workspace_model_name_atomic_admission():
    async def scenario():
        db = V23Database(DSN, allow_local_plaintext=True)
        teams = [uuid4(), uuid4()]
        first = await seed(db, teams[0], "NT1")
        second = await seed(db, teams[1], "NT2")
        service = GenerationV23Service(db, MemoryStore(), text_enabled=True)
        try:
            async def create(scope, name, request=None):
                return await service.create_text(
                    scope, request or uuid4(), name, "A gripper body",
                )

            # Independent request IDs race on case-normalized names.
            outcomes = await asyncio.gather(
                create(first, "Gripper"), create(first, "Ｇｒｉｐｐｅｒ"),
                return_exceptions=True,
            )
            assert sum(isinstance(x, dict) for x in outcomes) == 1
            clashes = [x for x in outcomes if isinstance(x, HTTPException)]
            assert [x.status_code for x in clashes] == [409]
            # Same name is allowed in another workspace.
            assert (await create(second, "Gripper"))["phase"] == "queued"
        finally:
            await cleanup(db, teams)
            await db.dispose()

    asyncio.run(scenario())

def test_concurrent_same_request_replay_precedes_late_name_conflict(monkeypatch):
    """Force the precise old read-replay / name-check interleaving on real PG."""

    async def scenario():
        db = V23Database(DSN, allow_local_plaintext=True)
        other_db = V23Database(DSN, allow_local_plaintext=True)
        workspace = uuid4()
        scope = await seed(db, workspace, "NT1")
        first = GenerationV23Service(db, MemoryStore(), text_enabled=True)
        second = GenerationV23Service(other_db, MemoryStore(), text_enabled=True)
        request_id = uuid4()
        preflight_read = asyncio.Event()
        release = asyncio.Event()
        tasks = []
        original = first.text_create_replay

        async def paused_replay(c, *args):
            result = await original(c, *args)
            if not preflight_read.is_set():
                assert result is None
                preflight_read.set()
                await asyncio.wait_for(release.wait(), 5)
            return result

        monkeypatch.setattr(first, "text_create_replay", paused_replay)
        try:
            tasks.append(asyncio.create_task(first.create_text(
                scope, request_id, "Same model", "A gripper body",
            )))
            await asyncio.wait_for(preflight_read.wait(), 5)
            # Without the fixed preflight lock, another API pod can insert the
            # receipt between the first request's replay read and name check.
            # With the lock, the first short transaction must finish before
            # the competing pod can inspect or commit the same receipt.
            async with other_db.transaction() as c:
                unlocked = await c.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key,0))"),
                    {"key": f"workshop-name:{workspace}"},
                )
            tasks.append(asyncio.create_task(second.create_text(
                scope, request_id, "Same model", "A gripper body",
            )))
            if unlocked:
                # Deterministically reproduce the stale replay miss on the old
                # implementation: second commits before first checks name.
                await asyncio.wait_for(asyncio.shield(tasks[-1]), 5)
            release.set()
            one, two = await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert one == two and one["phase"] == "queued"
            assert not unlocked, "The preflight name lock must guard the replay read."
            async with db.transaction() as c:
                count = await c.scalar(
                    text("SELECT count(*) FROM workbench.generation_jobs "
                         "WHERE workspace_id=:w AND request_id=:rid"),
                    {"w": workspace, "rid": request_id},
                )
            assert count == 1
            # A different ID must still be rejected for this occupied name.
            with pytest.raises(HTTPException) as conflict:
                await second.create_text(scope, uuid4(), "Same model", "A gripper body")
            assert conflict.value.status_code == 409
            with pytest.raises(HTTPException) as mismatch:
                await second.create_text(scope, request_id, "Same model", "Changed prompt")
            assert mismatch.value.status_code == 409
            assert "different input" in mismatch.value.detail
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await cleanup(db, [workspace])
            await asyncio.gather(db.dispose(), other_db.dispose())

    asyncio.run(scenario())
