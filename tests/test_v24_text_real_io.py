"""Stage2 synthetic Text2CAD: actual HTTP callbacks, PG and MinIO, not an AI model."""

import asyncio
import base64
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import psycopg
import pytest
import uvicorn
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import make_url
from test_v23_generation_pg import attempt, due_now, glb, png, seed
from test_v24_worker_real_io import ENV, ROOT

from workshop_api.app import create_v23_app, identity_dependency
from workshop_api.db import V23Database
from workshop_api.generation_routes import generation_v23_router
from workshop_api.generation_service import GenerationV23Service, row
from workshop_api.object_store import S3Limits, V23ObjectStore, sdk_client
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.v24_callback import CallbackKeys, create_callback_router
from workshop_api.v24_generation_worker import (
    GenerationV24Worker,
    Image2CADCallbackProvider,
    Text2CADCallbackProvider,
)
from workshop_api.v24_prompt_check import PromptChecker

URDF = b"""<robot name="synthetic"><link name="base"><visual><geometry>
<box size=".1 .1 .1"/></geometry></visual></link><link name="arm"><visual><geometry>
<mesh filename="meshes/arm.glb"/></geometry></visual></link>
<joint name="hinge" type="revolute"><parent link="base"/><child link="arm"/>
<axis xyz="0 0 1"/><limit lower="-1" upper="1" effort="1" velocity="1"/></joint></robot>"""
VIEWS = {"front", "back", "left", "right", "top", "bottom", "iso"}


def robot_zip():
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        archive.writestr("robot.urdf", URDF)
        archive.writestr("meshes/arm.glb", glb())
    return out.getvalue()


def claim(body, execution_id=None):
    immutable = {k: body[k] for k in ("requestId", "sourceType", "input", "output")}
    fingerprint = hashlib.sha256(
        json.dumps(
            immutable,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return dict(
        requestId=body["requestId"],
        dispatchId=body["dispatchId"],
        executionId=execution_id or str(uuid4()),
        event="claim",
        requestSha256=fingerprint,
    )


@pytest.mark.skipif(
    not all(os.getenv(k) for k in ENV), reason="Explicit isolated PG/MinIO required"
)
def test_text_callback_real_io():
    url = make_url(os.environ[ENV[0]])
    endpoint = os.environ[ENV[1]]
    assert url.host == "127.0.0.1" and urlsplit(endpoint).hostname == "127.0.0.1"
    assert url.port and urlsplit(endpoint).port
    dbname = "test_v24_text_real_io_" + uuid4().hex
    bucket = "test-workshop-v24-text-" + uuid4().hex
    admin_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    dsn = url.set(drivername="postgresql", database=dbname).render_as_string(
        hide_password=False
    )
    args = dict(
        endpoint=endpoint,
        access_key=os.environ[ENV[2]],
        secret_key=os.environ[ENV[3]],
        region="us-east-1",
        allow_loopback_http=True,
    )
    s3 = sdk_client(**args, limits=S3Limits())
    state = {"requests": [], "owners": {}, "mode": "claim", "errors": [], "origin": None}

    def callback(event, source):
        with httpx.Client(trust_env=False, timeout=10) as client:
            response = client.post(
                state["origin"] + "/api/workbench/v1/internal/job-callback", json=event,
                headers={"X-API-Key": "test-internal", "X-Provider-Source": "text" if source == "text" else "image_video"}
            )
        assert response.status_code == 200, response.text
        return response.json()

    class Producer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, data):
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/text2cad/v1/generation/prompt-check":
                    assert set(body) <= {"requestId", "messages", "locale"}
                    assert {"requestId", "messages"} <= set(body)
                    assert not any(
                        self.headers.get(h) is not None
                        for h in ("Authorization", "Cookie", "X-Workspace-Id")
                    )
                    state.setdefault("checks", []).append(body)
                    from workshop_api.v24_prompt_check import validate_messages
                    messages = validate_messages(body["messages"])
                    prompt, last = messages[0]["content"], messages[-1]["content"]
                    first = len(messages) == 1
                    if first and prompt == "Slow detail":
                        time.sleep(12)
                    if first and prompt == "Retry timeout" and not state.get("checker_recovered"):
                        time.sleep(.3)
                        try:
                            self.respond(200, {
                                "code": 0, "message": "Success",
                                "data": {"stage": "confirm", "passed": False, "feedback": prompt},
                            })
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                            pass
                        return
                    if first and prompt == "Checker unavailable":
                        self.respond(
                            503, {"code": 503, "message": "Synthetic unavailable", "data": None}
                        )
                    else:
                        if first and prompt in {"Needs detail", "Slow detail"}:
                            stage, feedback = "question", "Describe the intended joint."
                        elif last == "y":
                            stage, feedback = "passed", ""
                        else:
                            stage, feedback = "confirm", prompt
                        self.respond(200, {"code": 0, "message": "Success", "data": {
                            "stage": stage, "passed": stage == "passed", "feedback": feedback}})
                    return
                source = body["sourceType"]
                assert self.path == (
                    "/api/text2cad/v1/generation/execute"
                    if source == "text"
                    else "/api/image2cad/v1/reconstruction/execute"
                )
                assert not any(
                    self.headers.get(h) is not None
                    for h in (
                        "Authorization",
                        "Cookie",
                        "X-Workspace-Id",
                        "Proxy-Authorization",
                    )
                )
                assert set(body) == {"requestId", "dispatchId", "sourceType", "input", "output"}
                assert set(body["output"]["views"]) == VIEWS
                state["requests"].append(body)
                ids = {k: body[k] for k in ("requestId", "dispatchId")}
                if state["mode"] == "busy":
                    return self.respond(
                        200,
                        dict(
                            code=0,
                            message="Success",
                            data=dict(**ids, state="busy", retryAfterSeconds=5),
                        ),
                    )
                if state["mode"] == "429":
                    return self.respond(
                        429, dict(code=429, message="Provider quota unavailable", data=None)
                    )
                if source == "text":
                    assert set(body["input"]) == {"prompt", "options"}
                    assert body["input"][
                        "prompt"
                    ]  # exact Unicode checked by fingerprint and test.
                proposed = claim(body)
                wrong = callback(proposed, "image" if source == "text" else "text")
                assert wrong["code"] == 409, wrong
                granted = callback(proposed, source)
                assert granted["code"] == 0 and granted["data"]["granted"] is True, granted
                owner = {k: proposed[k] for k in ("requestId", "dispatchId", "executionId")}
                state["owners"][body["requestId"]] = (owner, source)
                self.respond(
                    200, dict(code=0, message="Success", data=dict(**owner, state="accepted"))
                )
            except Exception as exc:
                state["errors"].append(repr(exc))
                self.respond(
                    500, dict(code=500, message="Synthetic assertion failure", data=None)
                )

    async def scenario(provider_origin):
        db = V23Database(dsn, allow_local_plaintext=True)
        store = V23ObjectStore.configure(**args, bucket=bucket)
        service = GenerationV23Service(
            db, store, text_enabled=True, callback_enabled=True, text_callback_enabled=True
        )
        team = uuid4()
        async with db.transaction() as conn:
            migrated = await row(
                conn,
                "SELECT provider_protocol FROM workbench.job_runtime_config WHERE scope='text'",
            )
            assert migrated["provider_protocol"] == "receipt_v23"
        sc = await seed(db, team, "text-qa")
        async with db.transaction() as conn:
            await conn.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('text-qa-admin',1,'fixture')"))
        async with db.transaction() as conn:
            await conn.execute(
                text(
                    "UPDATE workbench.job_runtime_config SET rate_paused_until=NULL, admission_open=true, worker_max_active=CASE WHEN scope='text' THEN 0 ELSE 1 END"
                )
            )
            await conn.execute(
                text(
                    "UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24' WHERE scope IN ('image_video','text')"
                )
            )
            await conn.execute(
                text(
                    "UPDATE workbench.job_runtime_config SET max_active=CASE scope WHEN 'global' THEN 3 WHEN 'text' THEN 2 ELSE 2 END, max_starts=CASE WHEN scope='global' THEN 3 ELSE 100 END"
                )
            )

        async def verify(token):
            if token == "text-admin":
                return OfficialClaims("text-qa-admin", "fixture:text-qa-admin")
            return (
                OfficialClaims(sc.actor, "fixture:" + sc.actor)
                if token == "text-browser"
                else None
            )

        identity = OfficialIdentityAdapter(db, verify)
        app = create_v23_app(
            db,
            origin="http://127.0.0.1",
            identity=identity,
            routers=[
                generation_v23_router(service, identity_dependency(identity)),
                create_callback_router(service),
                create_metadata_router(db, identity, store),
            ],
            resources=(),
            callback_keys=CallbackKeys(
                "test-internal", mode="development"
            ),
        )
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        state["origin"] = f"http://127.0.0.1:{listener.getsockname()[1]}"
        api_server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        serving = asyncio.create_task(api_server.serve(sockets=[listener]))
        for _ in range(200):
            if api_server.started:
                break
            assert not serving.done()
            await asyncio.sleep(0.025)
        assert api_server.started
        provider_http = httpx.AsyncClient(
            trust_env=False,
            timeout=75,
            headers={
                "Authorization": "injected-browser-token",
                "Cookie": "test",
                "X-Workspace-Id": "test",
            },
        )
        tp = Text2CADCallbackProvider(
            provider_origin, allow_loopback=True, client=provider_http
        )
        ip = Image2CADCallbackProvider(
            provider_origin, allow_loopback=True, client=provider_http
        )
        tw = GenerationV24Worker(service, tp, scope="text")
        iw = GenerationV24Worker(service, ip, scope="image_video")

        async def cb(event, source):
            return await asyncio.to_thread(callback, event, source)

        async def create_text(http, name, fmt, prompt):
            body = dict(
                requestId=str(uuid4()), name=name, prompt=prompt, options={"format": fmt}
            )
            response = await http.post(
                "/api/workbench/v1/job/text-create",
                content=json.dumps(body, ensure_ascii=True).encode("ascii"),
                headers={"Content-Type": "application/json"},
            )
            result = response.json()
            assert result["code"] == 0, result
            duplicate = (await http.post("/api/workbench/v1/job/text-create", json=body)).json()
            assert duplicate["data"]["jobId"] == result["data"]["jobId"]
            return UUID(result["data"]["jobId"])

        async def create_image(http):
            raw = png((2, 2), "RGB")
            fields = dict(
                requestId=str(uuid4()),
                name="ImageFixture",
                sourceType="image",
                mediaSha256=hashlib.sha256(raw).hexdigest(),
                selection=json.dumps(
                    dict(
                        width=2,
                        height=2,
                        maskBase64=base64.b64encode(png((2, 2), "L")).decode(),
                    )
                ),
            )
            response = (
                await http.post(
                    "/api/workbench/v1/job/create",
                    data=fields,
                    files={"file": ("source.png", raw, "image/png")},
                )
            ).json()
            assert response["code"] == 0, response
            return UUID(response["data"]["jobId"])

        async def expire(jid):
            async with db.transaction() as conn:
                await conn.execute(
                    text(
                        "UPDATE workbench.job_execute_log SET dispatch_deadline=clock_timestamp()-interval '1 second',due_at=clock_timestamp() WHERE job_id=:id"
                    ),
                    {"id": jid},
                )

        async def payload_for(jid):
            rid = str((await attempt(db, jid))["id"])
            return next(req for req in reversed(state["requests"]) if req["requestId"] == rid)

        async def terminal(jid, data, mime, *, publish=True, corrupt_preview=False):
            body = await payload_for(jid)
            owner, _ = state["owners"][body["requestId"]]
            out = body["output"]
            files = []
            items = [(out["modelKey"], mime, data)] + [
                (
                    key,
                    "image/png",
                    png((512, 360), "RGBA" if view == "iso" else "RGB")
                    + (b"TRAILING_NON_PNG" if corrupt_preview and view == "front" else b""),
                )
                for view, key in out["views"].items()
            ]

            def put():
                for key, typ, raw in items:
                    s3.put_object(
                        Bucket=bucket, Key=key, Body=raw, ContentType=typ, IfNoneMatch="*"
                    )
                    files.append(
                        dict(
                            key=key,
                            contentType=typ,
                            bytes=len(raw),
                            sha256=hashlib.sha256(raw).hexdigest(),
                        )
                    )
                result = dict(**owner, event="succeeded", files=files)
                if publish:
                    s3.put_object(
                        Bucket=bucket,
                        Key=out["receiptKey"],
                        Body=json.dumps(result).encode(),
                        ContentType="application/json",
                        IfNoneMatch="*",
                    )
                return result

            return await asyncio.to_thread(put)

        async def finish(worker, jid):
            await due_now(db, jid)
            for _ in range(5):
                a = await attempt(db, jid)
                if a["state"] in {"succeeded", "failed"}:
                    return a
                assert await worker.tick()
            pytest.fail("Delivery not settled")

        prompt = '设计双指夹爪 🧪e\u0301 "引号" \\路径\n第二行\t30 mm'
        try:
            async with httpx.AsyncClient(
                base_url=state["origin"],
                headers={"Authorization": "Bearer text-browser"},
                trust_env=False,
            ) as http:
                oversized = await http.post(
                    "/api/workbench/v1/job/text-create",
                    json=dict(
                        requestId=str(uuid4()),
                        name="TooLong",
                        prompt="🧪" * 32001,
                        options={"format": "glb"},
                    ),
                )
                assert oversized.status_code == 200 and oversized.json()["code"] == 422
                malformed_unicode = await http.post(
                    "/api/workbench/v1/job/text-create",
                    content=json.dumps(
                        dict(
                            requestId=str(uuid4()),
                            name="BadScalar",
                            prompt=chr(0xD800),
                            options={"format": "glb"},
                        )
                    ).encode("ascii"),
                    headers={"Content-Type": "application/json"},
                )
                assert malformed_unicode.status_code == 400
                malformed_key = await http.post(
                    "/api/workbench/v1/job/text-create",
                    content=json.dumps({chr(0xD800): "not allowed"}).encode("ascii"),
                    headers={"Content-Type": "application/json"},
                )
                assert malformed_key.status_code == 400
                first = await create_text(http, "TextGLB", "glb", prompt)
                second = await create_text(http, "TextURDF", "urdf", "設計有可動關節的治具")
                third = await create_text(http, "TextMalformed", "urdf", "第三個模型")
                image = await create_image(http)
                assert await tw.tick()
                assert (
                    await tw.tick()
                )  # same WorkerID exceeds visual per-worker limit, Text scope=2.
                assert (await attempt(db, first))["released_at"] is None
                assert (await attempt(db, second))["released_at"] is None
                assert not await GenerationV24Worker(service, tp, scope="text").tick()
                assert await iw.tick()  # mixed global=3, text source ceiling=2.
                assert not await tw.tick()
                sent = await payload_for(first)
                assert sent["input"]["prompt"] == prompt
                # Image grant cannot accept ZIP descriptor by source schema, no permit release.
                img_result = await terminal(
                    image, robot_zip(), "application/zip", publish=False
                )
                assert (await cb(img_result, "image"))["code"] == 422
                assert (await attempt(db, image))["released_at"] is None
                img_owner, _ = state["owners"][img_result["requestId"]]
                failed = dict(
                    **img_owner,
                    event="failed",
                    errorCode="GENERATION_FAILED",
                    errorMessage="Synthetic producer confirmed stop.",
                )
                img_body = await payload_for(image)
                await asyncio.to_thread(
                    s3.put_object,
                    Bucket=bucket,
                    Key=img_body["output"]["receiptKey"],
                    Body=json.dumps(failed).encode(),
                    ContentType="application/json",
                    IfNoneMatch="*",
                )
                assert (await cb(failed, "image"))["code"] == 0
                # Complete Text GLB via direct callback, Text URDF via missing callback receipt recovery.
                result = await terminal(first, glb(), "model/gltf-binary")
                ack = await cb(result, "text")
                assert ack["code"] == 0
                assert await cb(result, "text") == ack
                done = await finish(tw, first)
                assert done["state"] == "succeeded", done
                result2 = await terminal(second, robot_zip(), "application/zip")
                done2 = await finish(GenerationV24Worker(service, tp, scope="text"), second)
                assert done2["state"] == "succeeded", done2
                assert (await cb(result2, "text"))["code"] == 0
                for jid in (first, second):
                    detail = (
                        await http.post("/api/workbench/v1/job/detail", json={"jobId": str(jid)})
                    ).json()
                    assert detail["data"]["phase"] == "pending_review"
                    assert set(detail["data"]["availableViews"]) == VIEWS
                    for view in VIEWS:
                        preview = await http.post(
                            "/api/workbench/v1/job/preview",
                            json=dict(jobId=str(jid), attemptNo=1, view=view),
                        )
                        assert preview.content.startswith(b"\x89PNG")
                    decision = (
                        await http.post(
                            "/api/workbench/v1/job/decide",
                            json=dict(jobId=str(jid), attemptNo=1, requestId=str(uuid4()), action="save"),
                        )
                    ).json()
                    assert decision["code"] == 0 and decision["data"]["state"] == "saved"
                    asset_id = decision["data"]["assetId"]
                    for view in VIEWS:
                        saved_preview = await http.post(
                            "/api/workbench/v1/asset/preview",
                            json=dict(assetId=asset_id, expectedRevision=0, view=view),
                        )
                        assert saved_preview.status_code == 200, saved_preview.text[:400]
                        assert saved_preview.headers["content-type"] == "image/png"
                        assert saved_preview.content == png((512, 360), "RGBA" if view == "iso" else "RGB")
                    # A legacy corrupted but re-hashed object cannot leak trailing bytes
                    # through either protected endpoint; simulate matching stored metadata.
                    if jid == first:
                        async with db.transaction() as conn:
                            meta = await row(
                                conn,
                                "SELECT file_manifest FROM workbench.assets WHERE id=:id",
                                id=UUID(asset_id),
                            )
                        original = meta["file_manifest"]["front"]
                        corrupt = png((512, 360), "RGB") + b"TRAILING_NON_PNG"
                        upload = await asyncio.to_thread(
                            s3.put_object,
                            Bucket=bucket,
                            Key=original["key"],
                            Body=corrupt,
                            ContentType="image/png",
                        )
                        async with db.transaction() as conn:
                            await conn.execute(
                                text("UPDATE workbench.assets SET file_manifest=CAST(:payload AS jsonb) WHERE id=:id"),
                                {
                                    "id": UUID(asset_id),
                                    "payload": json.dumps({
                                        **meta["file_manifest"],
                                        "front": {
                                            **original,
                                            "bytes": len(corrupt),
                                            "sha256": hashlib.sha256(corrupt).hexdigest(),
                                            "etag": upload["ETag"],
                                        },
                                    }),
                                },
                            )
                        for api_path, payload in (
                            ("/api/workbench/v1/job/preview", dict(jobId=str(jid), attemptNo=1, view="front")),
                            ("/api/workbench/v1/asset/preview", dict(assetId=asset_id, expectedRevision=0, view="front")),
                        ):
                            rejected = await http.post(api_path, json=payload)
                            assert rejected.status_code == 502, rejected.text
                            assert rejected.json()["code"] == 502
                # Mixed rolling-window history survives completion.
                assert not await tw.tick()
                async with db.transaction() as conn:
                    await conn.execute(
                        text(
                            "UPDATE workbench.job_runtime_config SET admission_timestamps=(SELECT jsonb_agg((v::text::bigint)-((window_seconds+1)::bigint*1000000)) FROM jsonb_array_elements(admission_timestamps) AS v) WHERE scope='global'"
                        )
                    )
                # Explicit preclaim quota BUSY safely requeues; 429 does not imply busy.
                state["mode"] = "busy"
                assert await tw.tick()
                old = await payload_for(third)
                assert (await attempt(db, third))["state"] == "queued"
                await due_now(db, third)
                state["mode"] = "429"
                assert await tw.tick()
                unknown = await payload_for(third)
                assert (
                    old["requestId"] == unknown["requestId"]
                    and old["dispatchId"] != unknown["dispatchId"]
                )
                assert (await attempt(db, third))["released_at"] is None
                await expire(third)
                assert await tw.tick()
                assert (await attempt(db, third))["state"] == "queued"
                assert (await cb(claim(unknown), "text"))["code"] == 409
                state["mode"] = "claim"
                await due_now(db, third)
                assert await tw.tick()
                malformed = await terminal(third, URDF, "application/zip")  # raw XML not ZIP.
                ack = await cb(malformed, "text")
                assert ack["code"] == 0
                bad = await finish(tw, third)
                assert bad["state"] == "failed" and bad["error_code"] == "DELIVERY_INVALID"
                assert bad["released_at"] is not None
                retried = (
                    await http.post(
                        "/api/workbench/v1/job/retry",
                        json=dict(
                            jobId=str(third), requestId=str(uuid4()), expectedAttemptNo=1
                        ),
                    )
                ).json()
                assert retried["code"] == 0 and retried["data"]["attemptNo"] == 2
                async with db.transaction() as conn:
                    saved = await row(
                        conn,
                        "SELECT input_payload,input_expires_at FROM workbench.generation_jobs WHERE id=:id",
                        id=third,
                    )
                assert saved["input_payload"]["prompt"] == "第三個模型"
                assert saved["input_expires_at"] is None
                assert (await cb(malformed, "text"))["code"] == 409

                # Independent Text gate/rollback through the real admin API.
                async def update(changes):
                    async with db.transaction() as conn:
                        cfg = await row(
                            conn,
                            "SELECT revision FROM workbench.job_runtime_config WHERE scope='text'",
                        )
                    response = await http.post(
                        "/api/workbench/v1/runtime/update",
                        headers={"Authorization": "Bearer text-admin"},
                        json=dict(
                            scope="text",
                            changes=changes,
                            expectedRevision=cfg["revision"],
                            requestId=str(uuid4()),
                        ),
                    )
                    return response.json()

                assert (await update({"admissionOpen": False}))["code"] == 0
                denied = (
                    await http.post(
                        "/api/workbench/v1/job/text-create",
                        json=dict(
                            requestId=str(uuid4()),
                            name="Closed",
                            prompt="Closed",
                            options={"format": "glb"},
                        ),
                    )
                ).json()
                assert denied["code"] == 503
                assert (await update({"providerProtocol": "receipt_v23"}))["code"] == 409
                assert (await update({"maxActive": 0}))["code"] == 0
                still_queued = await update({"providerProtocol": "receipt_v23"})
                assert still_queued["code"] == 409 and "still active" in still_queued["message"]
                assert (await update({"maxActive": 2}))["code"] == 0
                # Drain existing authorized work despite the admission gate.
                async with db.transaction() as conn:
                    await conn.execute(
                        text(
                            "UPDATE workbench.job_runtime_config SET admission_timestamps='[]'::jsonb WHERE scope='global'"
                        )
                    )
                assert await tw.tick()
                corrupt = await terminal(third, robot_zip(), "application/zip", corrupt_preview=True)
                assert (await cb(corrupt, "text"))["code"] == 0
                rejected = await finish(tw, third)
                assert rejected["state"] == "failed" and rejected["error_code"] == "DELIVERY_INVALID"
                assert rejected["released_at"] is not None

                # Prompt Check gate on the same real HTTP API, PostgreSQL and private MinIO.
                # Preserve historical GLB/URDF jobs above; newly admitted URDF must pass the
                # actual synthetic private checker before any durable reservation exists.
                assert (await update({"admissionOpen": True}))["code"] == 0
                service.prompt_check_required = True
                service.prompt_checker = PromptChecker(
                    provider_origin, allow_loopback=True, client=provider_http
                )
                gate_path = "/api/workbench/v1/job/text-create"

                async def submit(prompt, rid=None, *, cid=None, messages=None, **extra):
                    return await http.post(
                        gate_path,
                        json=dict(
                            conversationId=str(cid or uuid4()),
                            requestId=str(rid or uuid4()),
                            name="CheckedURDF",
                            messages=messages if messages is not None else [{"role":"user","content":prompt}],
                            **extra,
                        ),
                        timeout=90,
                    )

                # A real 12-second checker uses production 75-second deadline, not fake progress.
                # The API remains responsive and no PG connection or generation row is held.
                slow_rid = uuid4()
                started = time.monotonic()
                slow_task = asyncio.create_task(submit("Slow detail", slow_rid, locale="zh-TW"))

                async def wait_check_started():
                    while not any(c["requestId"] == str(slow_rid) for c in state.get("checks", [])):
                        assert not slow_task.done()
                        await asyncio.sleep(.02)

                await asyncio.wait_for(wait_check_started(), timeout=5)
                assert not slow_task.done() and db.engine.pool.checkedout() == 0
                listed = await http.post("/api/workbench/v1/job/list", json={"page": 1, "pageSize": 9})
                assert listed.status_code == 200 and listed.json()["code"] == 0
                async with db.transaction() as conn:
                    assert await row(conn,
                        "SELECT id FROM workbench.generation_jobs WHERE request_id=:id",
                        id=slow_rid,
                    ) is None
                assert not slow_task.done()
                slow_response = await slow_task
                assert time.monotonic() - started >= 10
                assert slow_response.status_code == 200
                assert slow_response.json()["data"]["passed"] is False

                rejected_rid = uuid4()
                invalid = await submit("Needs detail", rejected_rid, locale="zh-TW")
                assert invalid.status_code == 200
                assert invalid.json()["data"] == {
                    "stage": "question",
                    "passed": False,
                    "feedback": "Describe the intended joint.",
                }
                unavailable_rid = uuid4()
                unavailable = await submit("Checker unavailable", unavailable_rid)
                assert unavailable.status_code == 503
                async with db.transaction() as conn:
                    assert (
                        await row(
                            conn,
                            "SELECT id FROM workbench.generation_jobs WHERE request_id=:id",
                            id=rejected_rid,
                        )
                        is None
                    )
                    assert (
                        await row(
                            conn,
                            "SELECT id FROM workbench.generation_jobs WHERE request_id=:id",
                            id=unavailable_rid,
                        )
                        is None
                    )
                assert (await submit("New invalid format", options={"format": "glb"})).json()[
                    "code"
                ] == 422
                checked_rid, checked_cid = uuid4(), uuid4()
                # Test-only short deadline: actual HTTP timeout leaves no record.
                # Recover and retry the same request ID, now at the production deadline.
                service.prompt_checker = PromptChecker(
                    provider_origin, allow_loopback=True, client=provider_http, deadline_seconds=.08
                )
                timed_out = await submit("Retry timeout", checked_rid, cid=checked_cid)
                assert timed_out.status_code == 504 and timed_out.json()["code"] == 504
                async with db.transaction() as conn:
                    assert await row(conn,
                        "SELECT id FROM workbench.generation_jobs WHERE request_id=:id",
                        id=checked_rid,
                    ) is None
                state["checker_recovered"] = True
                service.prompt_checker = PromptChecker(
                    provider_origin, allow_loopback=True, client=provider_http
                )
                ok1, ok2 = await asyncio.gather(
                    submit("Retry timeout", checked_rid, cid=checked_cid, locale="zh-TW"),
                    submit("Retry timeout", checked_rid, cid=checked_cid, locale="zh-TW"),
                )
                assert ok1.status_code == ok2.status_code == 200
                confirmed = ok1.json()["data"]
                assert confirmed == ok2.json()["data"] and confirmed["stage"] == "confirm"
                # Reject a forged canonical description, stale request IDs, and invalid approval.
                final_messages = [
                    {"role":"user","content":"Retry timeout"},
                    {"role":"assistant","content":confirmed["feedback"]},
                    {"role":"user","content":"y"},
                ]
                forged = [final_messages[0], {"role":"assistant","content":"Fake"}, final_messages[2]]
                assert (await submit("", cid=checked_cid, messages=forged)).json()["code"] == 409
                assert (await submit("", checked_rid, cid=checked_cid, messages=final_messages)).json()["code"] == 409
                final_id = uuid4()
                final1, final2 = await asyncio.gather(
                    submit("", final_id, cid=checked_cid, messages=final_messages),
                    submit("", final_id, cid=checked_cid, messages=final_messages),
                )
                assert final1.status_code == final2.status_code == 200
                passed = final1.json()["data"]
                assert passed == final2.json()["data"] and passed["stage"] == "passed"
                receipt = passed["job"]
                assert receipt["phase"] == "queued"
                service.prompt_checker = None
                assert (await submit("", final_id, cid=checked_cid, messages=final_messages)).json()["data"] == passed
                assert (await submit("Mismatch", final_id)).json()["code"] == 409
                assert (await submit("No checker configured")).status_code == 503
                checked_id = UUID(receipt["jobId"])
                async with db.transaction() as conn:
                    stored = await row(
                        conn,
                        "SELECT input_payload FROM workbench.generation_jobs WHERE id=:id",
                        id=checked_id,
                    )
                    assert stored["input_payload"]["options"] == {"format": "urdf"}
                    assert (
                        stored["input_payload"]["promptCheck"]["policyRevision"] == "v24-urdf-interview"
                    )
                    await conn.execute(
                        text(
                            "UPDATE workbench.job_runtime_config SET admission_timestamps='[]'::jsonb"
                        )
                    )
                assert await tw.tick()
                checked_payload = await payload_for(checked_id)
                assert checked_payload["input"] == {
                    "prompt": "Retry timeout",
                    "options": {"format": "urdf"},
                }
                assert checked_payload["output"]["modelKey"].endswith("/robot.zip")
                assert set(checked_payload["output"]["views"]) == VIEWS
                checked_result = await terminal(checked_id, robot_zip(), "application/zip")
                assert (await cb(checked_result, "text"))["code"] == 0
                assert (await finish(tw, checked_id))["state"] == "succeeded"
                assert (await update({"admissionOpen": False}))["code"] == 0
                assert (await update({"maxActive": 0}))["code"] == 0
                rolled = await update({"providerProtocol": "receipt_v23"})
                async with db.transaction() as conn:
                    diagnostic = (
                        (
                            await conn.execute(
                                text(
                                    "SELECT j.name,j.input_state,e.attempt_no,e.state,e.finished_at FROM workbench.generation_jobs j JOIN workbench.job_execute_log e ON e.job_id=j.id WHERE j.source_type='text' ORDER BY j.name,e.attempt_no"
                                )
                            )
                        )
                        .mappings()
                        .all()
                    )
                assert rolled["code"] == 0, (rolled, [dict(x) for x in diagnostic])
                assert (await update({"admissionOpen": True, "maxActive": 2}))["code"] == 0
                assert not await tw.tick()  # stale callback worker cannot claim after rollback.
                async with db.transaction() as conn:
                    cfg = await row(
                        conn,
                        "SELECT provider_protocol FROM workbench.job_runtime_config WHERE scope='image_video'",
                    )
                    assert (
                        cfg["provider_protocol"] == "callback_v24"
                    )  # Text change never switched Image.
                legacy = GenerationV23Service(
                    db,
                    store,
                    text_enabled=True,
                    callback_enabled=True,
                    text_callback_enabled=False,
                )
                created = await legacy.create_text(
                    sc, uuid4(), "LegacyText", "🧪" * 32000, {"format": "glb"}
                )
                legacy_id = UUID(str(created["jobId"]))
                leg = await attempt(db, legacy_id)
                assert leg["receipt_key"] is None
                async with db.transaction() as conn:
                    asset = await row(
                        conn,
                        "SELECT preview_keys FROM workbench.assets WHERE attempt_id=:id",
                        id=leg["id"],
                    )
                    assert set(asset["preview_keys"]) == VIEWS - {"iso"}
                assert not state["errors"], state["errors"]
        finally:
            await provider_http.aclose()
            api_server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)
            listener.close()
            await store.aclose()
            await db.dispose()

    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
        created_bucket = False
        try:
            migration = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=ROOT,
                env={
                    **os.environ,
                    "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
                    "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
                    "PYTHONIOENCODING": "utf-8",
                },
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )
            assert migration.returncode == 0, migration.stdout + migration.stderr
            s3.create_bucket(Bucket=bucket)
            created_bucket = True
            server = ThreadingHTTPServer(("127.0.0.1", 0), Producer)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(scenario(f"http://127.0.0.1:{server.server_port}"))
                downgrade = subprocess.run(
                    [sys.executable, "-m", "alembic", "downgrade", "0005_v24_iso_views"],
                    cwd=ROOT,
                    env={
                        **os.environ,
                        "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
                        "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
                        "PYTHONIOENCODING": "utf-8",
                    },
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=60,
                )
                assert (
                    downgrade.returncode != 0
                    and "Role/schema cutover is irreversible"
                    in (downgrade.stdout + downgrade.stderr)
                ), downgrade.stdout + downgrade.stderr
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
        finally:
            if created_bucket:
                for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                    for entry in page.get("Contents", []):
                        s3.delete_object(Bucket=bucket, Key=entry["Key"])
                s3.delete_bucket(Bucket=bucket)
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH(FORCE)").format(sql.Identifier(dbname))
            )
            s3.close()
