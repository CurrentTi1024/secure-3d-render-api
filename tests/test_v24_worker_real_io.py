"""V2.4 callback protocol gate: synthetic producer, real HTTP/PG/MinIO; no GPU."""

import asyncio
import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import uvicorn
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import make_url
from test_v23_generation_pg import attempt, due_now, glb, png, seed

from workshop_api.app import create_v23_app, identity_dependency
from workshop_api.db import V23Database
from workshop_api.generation_routes import generation_v23_router
from workshop_api.generation_service import GenerationV23Service, row
from workshop_api.object_store import S3Limits, V23ObjectStore, sdk_client
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.v24_callback import CallbackKeys, create_callback_router
from workshop_api.v24_generation_worker import GenerationV24Worker, Image2CADCallbackProvider

ROOT = Path(__file__).resolve().parents[1]
ENV = (
    "WORKSHOP_V23_REAL_IO_DSN",
    "WORKSHOP_V23_REAL_IO_S3",
    "WORKSHOP_V23_REAL_IO_ACCESS_KEY",
    "WORKSHOP_V23_REAL_IO_SECRET_KEY",
)


@pytest.mark.skipif(
    not all(os.getenv(k) for k in ENV), reason="Explicit isolated local PG and MinIO required"
)
def test_v24_real_callback_http_and_storage():
    url = make_url(os.environ[ENV[0]])
    endpoint = os.environ[ENV[1]]
    assert url.host == "127.0.0.1" and urlsplit(endpoint).hostname == "127.0.0.1"
    assert url.port and urlsplit(endpoint).port
    dbname = "test_v24_real_io_" + uuid4().hex
    bucket = "test-workshop-v24-real-io-" + uuid4().hex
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
    state = {
        "requests": [],
        "mode": "busy",
        "errors": [],
        "owner": None,
        "claim": None,
        "callback_origin": None,
    }

    def callback(event):
        response = httpx.post(
            state["callback_origin"] + "/api/workbench/v1/internal/job-callback",
            json=event,
            headers={"X-API-Key": "test-internal", "X-Provider-Source": "image_video"},
            timeout=10,
            trust_env=False,
        )
        assert response.status_code == 200, response.text
        return response.json()

    def claim_request(body, execution_id=None):
        immutable = {k: body[k] for k in ("requestId", "sourceType", "input", "output")}
        digest = hashlib.sha256(
            json.dumps(
                immutable, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
        return dict(
            requestId=body["requestId"],
            dispatchId=body["dispatchId"],
            executionId=execution_id or str(uuid4()),
            event="claim",
            requestSha256=digest,
        )

    class Producer(BaseHTTPRequestHandler):
        """One mock producer listener, two concurrent candidate execution instances."""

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
                assert self.path == "/api/image2cad/v1/reconstruction/execute"
                assert not any(
                    self.headers.get(h) is not None
                    for h in (
                        "Authorization",
                        "Cookie",
                        "X-Workspace-Id",
                        "X-Workshop",
                        "Proxy-Authorization",
                    )
                )
                assert self.headers.get("X-API-Key") == "test-internal"
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert set(body) == {"requestId", "dispatchId", "sourceType", "input", "output"}
                assert body["sourceType"] == "image"
                assert body["input"]["bucket"] == bucket == body["output"]["bucket"]
                assert set(body["output"]["views"]) == {
                    "front",
                    "back",
                    "left",
                    "right",
                    "top",
                    "bottom",
                    "iso",
                }
                assert (
                    len(
                        {
                            body["output"]["modelKey"],
                            body["output"]["receiptKey"],
                            *body["output"]["views"].values(),
                        }
                    )
                    == 9
                )
                state["requests"].append(body)
                ids = dict(requestId=body["requestId"], dispatchId=body["dispatchId"])
                if state["mode"] == "busy":
                    return self.respond(
                        200,
                        dict(
                            code=0,
                            message="Success",
                            data=dict(**ids, state="busy", retryAfterSeconds=5),
                        ),
                    )
                if state["mode"] == "lost_before_grant":
                    return self.respond(
                        503, dict(code=503, message="Unknown outcome", data=None)
                    )
                for role in ("media", "selection"):
                    inp = body["input"]
                    with s3.get_object(Bucket=bucket, Key=inp[role + "Key"])["Body"] as stream:
                        assert hashlib.sha256(stream.read()).hexdigest() == inp[role + "Sha256"]
                # Synthetic competing Pods. Both send actual concurrent HTTP callbacks.
                claims = [claim_request(body), claim_request(body)]
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(callback, claims))
                assert sorted(r["code"] for r in results) == [0, 409], results
                winner = next(c for c, r in zip(claims, results) if r["code"] == 0)
                assert callback(winner)["data"]["granted"] is True
                state["owner"] = {
                    k: winner[k] for k in ("requestId", "dispatchId", "executionId")
                }
                state["claim"] = winner
                # Upstream claim committed, but the execute ACK was lost. The worker must
                # preserve the active grant rather than revert or launch another execution.
                return self.respond(503, dict(code=503, message="Lost execute ACK", data=None))
            except Exception as error:
                state["errors"].append(repr(error))
                self.respond(
                    500,
                    dict(code=500, message="Synthetic producer assertion failed", data=None),
                )

    async def run_scenario(origin):
        receipt_reads = []
        db = V23Database(dsn, allow_local_plaintext=True)
        store = V23ObjectStore.configure(**args, bucket=bucket)
        original_get = store.get

        async def observed_get(bucket_name, key, max_bytes):
            if key.endswith("/receipt.json"):
                receipt_reads.append(key)
            return await original_get(bucket_name, key, max_bytes)

        store.get = observed_get
        service = GenerationV23Service(db, store, text_enabled=False, callback_enabled=True)
        team, other = uuid4(), uuid4()
        async with db.transaction() as conn:
            barrier = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM workbench.job_runtime_config WHERE rate_paused_until IS NOT NULL"
                    )
                )
            ).scalar_one()
            assert barrier == 3
        sc = await seed(db, team, "worker-one")
        outsider = await seed(db, other, "worker-other")
        async with db.transaction() as conn:
            await conn.execute(
                text("UPDATE workbench.job_runtime_config SET rate_paused_until=NULL")
            )
            await conn.execute(
                text(
                    "UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24', admission_open=true, rate_paused_until=NULL WHERE scope='image_video'"
                )
            )

        async def verify(token):
            if token == "browser-synthetic-one":
                return OfficialClaims(sc.actor, "fixture:" + sc.actor)
            if token == "browser-synthetic-other":
                return OfficialClaims(outsider.actor, "fixture:" + outsider.actor)
            return None

        identity = OfficialIdentityAdapter(db, verify)
        app = create_v23_app(
            db,
            origin="http://127.0.0.1",
            identity=identity,
            routers=[
                generation_v23_router(service, identity_dependency(identity)),
                create_callback_router(service),
            ],
            resources=(),
            callback_keys=CallbackKeys("test-internal", sources=("image_video",), mode="development"),
        )
        # Actual loopback HTTP for callbacks as well as provider dispatch; both API
        # handlers and SQLAlchemy connections remain on one event loop.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        state["callback_origin"] = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        for _ in range(200):
            if server.started:
                break
            if serving.done():
                await serving
            await asyncio.sleep(0.025)
        assert server.started

        provider_http = httpx.AsyncClient(
            trust_env=False,
            headers={
                "Authorization": "Bearer deliberately-injected-browser-token",
                "Cookie": "browser=synthetic",
                "X-Workspace-Id": str(team),
                "X-Workshop": "synthetic",
                "Proxy-Authorization": "synthetic",
            },
        )
        provider = Image2CADCallbackProvider(origin, allow_loopback=True, client=provider_http)
        worker = GenerationV24Worker(service, provider)
        headers = {"Authorization": "Bearer browser-synthetic-one"}
        foreign = {"Authorization": "Bearer browser-synthetic-other"}

        async def cb(event):
            return await asyncio.to_thread(callback, event)

        try:
            async with httpx.AsyncClient(
                base_url=state["callback_origin"], headers=headers, trust_env=False
            ) as http:

                async def post(path, body, auth=None):
                    return (
                        await http.post("/api/workbench/v1/job/" + path, json=body, headers=auth)
                    ).json()

                async def create(name):
                    request_id = str(uuid4())
                    raw = png((2, 2), "RGB")
                    fields = dict(
                        requestId=request_id,
                        name=name,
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
                    files = {"file": ("source.png", raw, "image/png")}
                    response = await http.post("/api/workbench/v1/job/create", data=fields, files=files)
                    assert response.json()["code"] == 0, response.text
                    created = response.json()["data"]
                    duplicate = await http.post("/api/workbench/v1/job/create", data=fields, files=files)
                    assert duplicate.json()["data"]["jobId"] == created["jobId"]
                    return UUID(created["jobId"])

                async def expire_grant(jid):
                    async with db.transaction() as conn:
                        await conn.execute(
                            text(
                                "UPDATE workbench.job_execute_log SET dispatch_deadline=clock_timestamp()-interval '1 second', due_at=clock_timestamp() WHERE job_id=:id"
                            ),
                            {"id": jid},
                        )

                async def publish_receipt(body, owner, *, bad_sha=False):
                    out = body["output"]
                    assets = [(out["modelKey"], "model/gltf-binary", glb())]
                    assets.extend(
                        (key, "image/png", png((512, 360), "RGB"))
                        for key in out["views"].values()
                    )

                    def put():
                        files = []
                        for key, mime, data in assets:
                            s3.put_object(
                                Bucket=bucket,
                                Key=key,
                                Body=data,
                                ContentType=mime,
                                IfNoneMatch="*",
                            )
                            files.append(
                                dict(
                                    key=key,
                                    bytes=len(data),
                                    contentType=mime,
                                    sha256=hashlib.sha256(data).hexdigest(),
                                )
                            )
                        if bad_sha:
                            files[0]["sha256"] = "0" * 64
                        terminal = dict(**owner, event="succeeded", files=files)
                        s3.put_object(
                            Bucket=bucket,
                            Key=out["receiptKey"],
                            Body=json.dumps(terminal).encode(),
                            ContentType="application/json",
                            IfNoneMatch="*",
                        )
                        return terminal

                    return await asyncio.to_thread(put)

                jid = await create("SyntheticCallback")
                assert (await post("detail", {"jobId": str(jid)}, foreign))["code"] == 404
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, client=("203.0.113.77", 45678)),
                    base_url="http://127.0.0.1",
                ) as external:
                    denied = await external.post(
                        "/api/workbench/v1/internal/job-callback", json=dict(event="claim")
                    )
                    assert denied.status_code in {401, 403, 404}, denied.text
                denied_browser = await http.post(
                    "/api/workbench/v1/internal/job-callback", json={"event": "claim"}
                )
                assert denied_browser.status_code in {401, 403, 404}
                # Explicit BUSY closes only the ungranted dispatch, keeps attempt and rate history.
                assert await worker.tick()
                a = await attempt(db, jid)
                assert a["state"] == "queued" and a["execution_id"] is None
                assert a["due_at"] > datetime.now(timezone.utc)
                sent = state["requests"][0]
                assert (await cb(claim_request(sent)))["code"] == 409
                state["mode"] = "lost_before_grant"
                await due_now(db, jid)
                assert await worker.tick()
                old = state["requests"][-1]
                assert (
                    old["requestId"] == sent["requestId"]
                    and old["dispatchId"] != sent["dispatchId"]
                )
                assert (await attempt(db, jid))["released_at"] is None
                # No grant ever committed. Revoke after deadline and deliver a stale claim.
                await expire_grant(jid)
                assert await worker.tick()
                assert (await cb(claim_request(old)))["code"] == 409
                state["mode"] = "claim"
                await due_now(db, jid)
                assert await worker.tick()
                current = state["requests"][-1]
                assert (
                    current["requestId"] == old["requestId"]
                    and current["dispatchId"] != old["dispatchId"]
                )
                assert current["output"] == old["output"] == sent["output"]
                a = await attempt(db, jid)
                assert str(a["execution_id"]) == state["owner"]["executionId"]
                assert a["released_at"] is None
                # Same authorized live execution can recover claim ACK after deadline.
                await expire_grant(jid)
                assert (await cb(state["claim"]))["data"]["granted"] is True
                assert (await cb(claim_request(current)))["code"] == 409
                # Missing exact private receipt is not proof of failure or release.
                assert await worker.tick()
                assert (await attempt(db, jid))["released_at"] is None
                assert (
                    await cb(dict(**state["owner"], event="claim", requestSha256="0" * 64))
                )["code"] == 409
                async with httpx.AsyncClient(
                    base_url=state["callback_origin"], trust_env=False
                ) as internal:
                    malformed = await internal.post(
                        "/api/workbench/v1/internal/job-callback",
                        content=b'{"event":',
                        headers={"Content-Type": "application/json"},
                    )
                    assert malformed.status_code == 403, malformed.text
                    authenticated_malformed = await internal.post(
                        "/api/workbench/v1/internal/job-callback",
                        content=b'{"event":',
                        headers={
                            "Content-Type": "application/json",
                            "X-API-Key": "test-internal",
                            "X-Provider-Source": "image_video",
                        },
                    )
                    assert authenticated_malformed.status_code == 400, authenticated_malformed.text
                # Schema-invalid content uses HTTP 200, business 422.
                invalid = await cb(dict(**state["owner"], event="running", progress=True))
                assert invalid["code"] == 422
                running = dict(**state["owner"], event="running")
                assert (await cb(running))["code"] == 0
                delivering = dict(**state["owner"], event="delivering")
                first = await cb(delivering)
                assert first["code"] == 0
                released = (await attempt(db, jid))["released_at"]
                assert released is not None
                assert await cb(delivering) == first
                assert (await cb(state["claim"]))["code"] == 409
                # Receipt exists but the succeeded callback was lost. Reconciliation
                # reads the exact privately assigned object; no HTTP receipt endpoint.
                terminal = await publish_receipt(current, state["owner"])
                await due_now(db, jid)
                for _ in range(4):
                    if (await attempt(db, jid))["state"] == "succeeded":
                        break
                    await worker.tick()
                    await due_now(db, jid)
                a = await attempt(db, jid)
                assert a["state"] == "succeeded" and a["released_at"] == released, a
                assert receipt_reads and set(receipt_reads) == {current["output"]["receiptKey"]}
                terminal_ack = await cb(terminal)
                assert terminal_ack["code"] == 0
                assert await cb(terminal) == terminal_ack
                assert (
                    await cb(
                        dict(
                            **state["owner"],
                            event="failed",
                            errorCode="GENERATION_FAILED",
                            errorMessage="Conflicting terminal",
                        )
                    )
                )["code"] == 409
                async with db.transaction() as conn:
                    asset = await row(
                        conn, "SELECT * FROM workbench.assets WHERE attempt_id=:id", id=a["id"]
                    )
                assert asset["state"] == "pending_review" and len(asset["file_manifest"]) == 8
                for entry in asset["file_manifest"].values():
                    data = await store.get(bucket, entry["key"], entry["bytes"])
                    assert hashlib.sha256(data.data).hexdigest() == entry["sha256"]
                detail = await post("detail", {"jobId": str(jid)})
                assert detail["data"]["phase"] == "pending_review"
                assert set(detail["data"]["availableViews"]) == set(current["output"]["views"])
                for view in current["output"]["views"]:
                    preview = await http.post(
                        "/api/workbench/v1/job/preview", json=dict(jobId=str(jid), attemptNo=1, view=view)
                    )
                    assert preview.status_code == 200 and preview.content.startswith(b"\x89PNG")
                decision = dict(
                    jobId=str(jid),
                    attemptNo=1,
                    requestId=str(uuid4()),
                    action="save",
                    name="Approved",
                )
                saved = await post("decide", decision)
                assert saved["data"]["name"] == "SINGLE-Approved"
                assert await post("decide", decision) == saved
                assert (await post("detail", {"jobId": str(jid)}))["data"]["phase"] == "saved"
                assert len(state["requests"]) == 3
                # Structurally valid terminal callbacks release the GPU permit.
                # Wrong object identity and invalid file digests are delivery failures;
                # neither may make an asset reviewable or access an arbitrary object.
                for bad_key in (True, False):
                    second = await create("BadKey" if bad_key else "BadDigest")
                    assert await worker.tick()
                    second_owner = state["owner"].copy()
                    second_request = state["requests"][-1]
                    bad = await publish_receipt(
                        second_request, second_owner, bad_sha=not bad_key
                    )
                    if bad_key:
                        bad["files"][0]["key"] = second_request["output"]["receiptKey"]
                    identical_dup = json.loads(json.dumps(bad))
                    identical_dup["files"][2] = identical_dup["files"][1].copy()
                    assert (await cb(identical_dup))["code"] == 422
                    assert (await attempt(db, second))["released_at"] is None
                    if bad_key:
                        bad["files"][2]["key"] = bad["files"][1]["key"]
                        bad["files"][2]["sha256"] = "a" * 64
                    before_reads = list(receipt_reads)
                    assert (await attempt(db, second))["released_at"] is None
                    direct_ack = await cb(bad)
                    assert direct_ack["code"] == 0, direct_ack
                    done = await attempt(db, second)
                    assert done["released_at"] is not None
                    assert done["state"] == "verifying"
                    assert await cb(bad) == direct_ack
                    assert (
                        await cb({**bad, "files": list(reversed(bad["files"]))}) == direct_ack
                    )
                    await due_now(db, second)
                    assert await worker.tick()
                    failed = await attempt(db, second)
                    assert (
                        failed["state"] == "failed"
                        and failed["released_at"] == done["released_at"]
                    )
                    assert failed["error_code"] == "DELIVERY_INVALID"
                    assert (await post("detail", {"jobId": str(second)}))["data"][
                        "phase"
                    ] == "failed"
                    assert receipt_reads == before_reads
                    if not bad_key:
                        retry = dict(
                            jobId=str(second), requestId=str(uuid4()), expectedAttemptNo=1
                        )
                        retried = await post("retry", retry)
                        assert retried["code"] == 0 and retried["data"]["attemptNo"] == 2
                        assert (await attempt(db, second))["id"] != failed["id"]
                        assert (await cb(bad))["code"] == 409
                assert len(state["requests"]) == 5
                # Original worker crashed after reserving but before recording sent_at.
                crashed = await worker.claim()
                assert crashed is not None and crashed.values["job_id"] == second
                assert crashed.values["sent_at"] is None
                await expire_grant(second)
                replacement = GenerationV24Worker(service, provider)
                recovered = await replacement.claim()
                assert recovered is not None and recovered.id == crashed.id
                assert (await GenerationV24Worker(service, provider).claim()) is None
                await replacement.defer_or_revoke(recovered)
                assert len(state["requests"]) == 5
                assert (await attempt(db, second))["state"] == "queued"
                assert not await worker.mark_sent(crashed, worker.payload(crashed))
                await due_now(db, second)
                assert await replacement.tick()
                active = await attempt(db, second)
                assert active["execution_id"] is not None and active["released_at"] is None
                assert active["dispatch_id"] != crashed.values["dispatch_id"]
                # Worker restart after grant. Missing receipt retains permit and never resends.
                await due_now(db, second)
                another = GenerationV24Worker(service, provider)
                assert await another.tick()
                assert (await attempt(db, second))["released_at"] is None
                assert len(state["requests"]) == 6
                stopped = dict(
                    **state["owner"],
                    event="failed",
                    errorCode="GENERATION_FAILED",
                    errorMessage="Synthetic model confirmed computation and all writes stopped.",
                )
                out = state["requests"][-1]["output"]
                await asyncio.to_thread(
                    s3.put_object,
                    Bucket=bucket,
                    Key=out["receiptKey"],
                    Body=json.dumps(stopped).encode(),
                    ContentType="application/json",
                    IfNoneMatch="*",
                )
                failure_ack = await cb(stopped)
                assert failure_ack["code"] == 0 and await cb(stopped) == failure_ack
                confirmed = await attempt(db, second)
                assert confirmed["state"] == "failed" and confirmed["released_at"] is not None
                assert (await cb(state["claim"]))["code"] == 409
                from workshop_api.v24_reconcile import resolve

                owner = state["owner"].copy()
                args_ids = (owner["requestId"], owner["dispatchId"], owner["executionId"])
                # Manual reconciliation must prefer an existing valid receipt, not fabricate failure.
                receipt_result = await resolve(
                    db, store, *args_ids, operator="qa-synthetic", evidence_id="stop-proof-1"
                )
                assert receipt_result["state"] == "failed"
                with pytest.raises(ValueError):
                    await resolve(
                        db,
                        store,
                        args_ids[0],
                        args_ids[1],
                        str(uuid4()),
                        operator="qa-synthetic",
                        evidence_id="stop-proof-1",
                    )
                # A different fresh execution with no receipt may be resolved only on
                # an explicit confirmed-stop operator action. The mock performs no inference.
                retry3 = dict(jobId=str(second), requestId=str(uuid4()), expectedAttemptNo=2)
                result = await post("retry", retry3)
                assert result["code"] == 0 and result["data"]["attemptNo"] == 3
                assert await another.tick()
                owner = state["owner"].copy()
                args_ids = (owner["requestId"], owner["dispatchId"], owner["executionId"])
                with pytest.raises(ValueError):
                    await resolve(db, store, *args_ids, operator="", evidence_id="stop-proof-2")
                assert (await attempt(db, second))["released_at"] is None
                resolved = await resolve(
                    db, store, *args_ids, operator="qa-synthetic", evidence_id="stop-proof-2"
                )
                assert resolved["state"] == "failed"
                final = await attempt(db, second)
                assert (
                    final["error_code"] == "EXECUTION_CONFIRMED_STOPPED"
                    and final["released_at"] is not None
                )
                assert "stop-proof-2" in json.dumps(final["callback_state"])
                assert not state["errors"], state["errors"]
                assert len(state["requests"]) == 7
        finally:
            await provider_http.aclose()
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)
            listener.close()
            await store.aclose()
            await db.dispose()

    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
        created_bucket = False
        try:
            migration = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "0011_admin_readonly_bypass"],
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
            # Fresh DB with no ISO assets: independently guard downgrade of the
            # callback protocol itself, not merely the later ISO migration guard.
            with psycopg.connect(dsn, autocommit=True) as before:
                before.execute(
                    "UPDATE workshop.job_runtime_config SET provider_protocol='callback_v24' WHERE scope='image_video'"
                )
            core_down = subprocess.run(
                [sys.executable, "-m", "alembic", "downgrade", "0003_legacy_cutover_guard"],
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
                core_down.returncode != 0
                and "destructive downgrade refused"
                in (core_down.stdout + core_down.stderr).lower()
            ), core_down.stdout + core_down.stderr
            with psycopg.connect(dsn, autocommit=True) as before:
                before.execute(
                    "UPDATE workshop.job_runtime_config SET provider_protocol='receipt_v23' WHERE scope='image_video'"
                )

            migration = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=ROOT, env={**os.environ,"WORKSHOP_MIGRATION_DATABASE_URL":dsn,
                    "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT":"1","PYTHONIOENCODING":"utf-8"},
                capture_output=True,text=True,encoding="utf-8",timeout=60,
            )
            assert migration.returncode == 0, migration.stdout + migration.stderr
            s3.create_bucket(Bucket=bucket)
            created_bucket = True
            server = ThreadingHTTPServer(("127.0.0.1", 0), Producer)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(run_scenario(f"http://127.0.0.1:{server.server_port}"))
                downgrade = subprocess.run(
                    [sys.executable, "-m", "alembic", "downgrade", "0003_legacy_cutover_guard"],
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
                    and "role/schema cutover is irreversible"
                    in (downgrade.stdout + downgrade.stderr).lower()
                ), downgrade.stdout + downgrade.stderr
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
        finally:
            if created_bucket:
                for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                    for item in page.get("Contents", []):
                        s3.delete_object(Bucket=bucket, Key=item["Key"])
                s3.delete_bucket(Bucket=bucket)
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH(FORCE)").format(sql.Identifier(dbname))
            )
            s3.close()
