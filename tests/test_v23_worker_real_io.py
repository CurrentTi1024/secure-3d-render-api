"""Synthetic AI producer over actual HTTP, PostgreSQL and MinIO (no Render)."""

import asyncio
import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import make_url
from test_v23_generation_pg import attempt, due_now, glb, png, seed

from workshop_api.db import V23Database
from workshop_api.v23_app import create_v23_app, identity_dependency
from workshop_api.v23_generation import GenerationV23Service, row
from workshop_api.v23_generation_routes import generation_v23_router
from workshop_api.v23_generation_worker import GenerationV23Worker, Image2CADProvider
from workshop_api.v23_platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.v23_storage import S3Limits, V23ObjectStore, sdk_client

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
def test_real_worker_http_and_storage():
    url = make_url(os.environ[ENV[0]])
    endpoint = os.environ[ENV[1]]
    assert url.host == "127.0.0.1" and urlsplit(endpoint).hostname == "127.0.0.1"
    assert url.port and urlsplit(endpoint).port
    dbname = "test_v23_real_io_" + uuid4().hex
    bucket = "test-workshop-real-io-" + uuid4().hex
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
    state = {"requests": [], "ledgers": {}, "fail_first": True, "mode": "running", "errors": []}

    class Producer(BaseHTTPRequestHandler):
        """Synthetic private producer with a receipt ledger; not a real AI implementation."""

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
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                action = self.path.removeprefix("/api/v1/reconstruction/")
                assert action in ("execute", "receipt")
                state["requests"].append((action, body))
                rid = body["requestId"]
                if action == "execute":
                    assert set(body) == {"requestId", "sourceType", "input", "output"}
                    assert body["sourceType"] == "image"
                    assert body["input"]["bucket"] == bucket == body["output"]["bucket"]
                    for role in ("media", "selection"):
                        inp = body["input"]
                        with s3.get_object(Bucket=bucket, Key=inp[role + "Key"])[
                            "Body"
                        ] as stream:
                            assert (
                                hashlib.sha256(stream.read()).hexdigest()
                                == inp[role + "Sha256"]
                            )
                    if state["fail_first"]:
                        state["fail_first"] = False
                        self.respond(
                            503,
                            {
                                "code": 503,
                                "message": "Synthetic lost acknowledgement",
                                "data": None,
                            },
                        )
                        return
                    previous = state["ledgers"].setdefault(rid, body)
                    assert previous == body
                    result = {"requestId": rid, "state": "accepted"}
                elif rid not in state["ledgers"]:
                    assert set(body) == {"requestId"}
                    result = {"requestId": rid, "state": "unknown"}
                else:
                    assert set(body) == {"requestId"}
                    mode = state["mode"]
                    result = {"requestId": rid, "state": mode}
                    if mode == "failed":
                        result.update(
                            errorCode="GENERATION_FAILED", errorMessage="Synthetic failure"
                        )
                    elif mode == "succeeded":
                        output = state["ledgers"][rid]["output"]
                        files = []
                        assets = [(output["modelKey"], "model/gltf-binary", glb())]
                        assets.extend(
                            (key, "image/png", png((512, 360), "RGB"))
                            for key in output["views"].values()
                        )
                        for key, mime, data in assets:
                            s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType=mime)
                            files.append(
                                {
                                    "key": key,
                                    "bytes": len(data),
                                    "contentType": mime,
                                    "sha256": hashlib.sha256(data).hexdigest(),
                                }
                            )
                        result["files"] = files
                self.respond(200, {"code": 0, "message": "Success", "data": result})
            except Exception as error:
                state["errors"].append(str(error))
                self.respond(
                    500,
                    {
                        "code": 500,
                        "message": "Synthetic producer assertion failed",
                        "data": None,
                    },
                )

    async def run_scenario(origin):
        db = V23Database(dsn, allow_local_plaintext=True)
        store = V23ObjectStore.configure(**args, bucket=bucket)
        service = GenerationV23Service(db, store, text_enabled=False)
        team, other = uuid4(), uuid4()
        sc = await seed(db, team, "worker-one")
        outsider = await seed(db, other, "worker-other")

        async def verify(token):
            if token == "browser-synthetic-one":
                return OfficialClaims(sc.actor, False, (sc.team_id,), sc.team_id)
            if token == "browser-synthetic-other":
                return OfficialClaims(
                    outsider.actor, False, (outsider.team_id,), outsider.team_id
                )
            return None

        identity = OfficialIdentityAdapter(db, verify)
        # No Render client exists. The only producer network target is our loopback HTTP server.
        app = create_v23_app(
            db,
            origin="http://127.0.0.1",
            identity=identity,
            routers=[generation_v23_router(service, identity_dependency(identity))],
            resources=(),
        )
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
        provider = Image2CADProvider(
            origin, durable_exact_replay=True, allow_loopback=True, client=provider_http
        )
        worker = GenerationV23Worker(service, provider)
        headers = {"Authorization": "Bearer browser-synthetic-one"}
        foreign = {"Authorization": "Bearer browser-synthetic-other"}
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
                headers=headers,
            ) as http:

                async def post(path, body, auth=None):
                    response = await http.post("/api/v1/job/" + path, json=body, headers=auth)
                    return response.json()

                async def create(name):
                    request_id = str(uuid4())
                    raw = png((2, 2), "RGB")
                    fields = {
                        "requestId": request_id,
                        "name": name,
                        "sourceType": "image",
                        "mediaSha256": hashlib.sha256(raw).hexdigest(),
                        "selection": json.dumps(
                            {
                                "width": 2,
                                "height": 2,
                                "maskBase64": base64.b64encode(png((2, 2), "L")).decode(),
                            }
                        ),
                    }
                    files = {"file": ("source.png", raw, "image/png")}
                    response = await http.post("/api/v1/job/create", data=fields, files=files)
                    assert response.json()["code"] == 0, response.text
                    created = response.json()["data"]
                    duplicate = await http.post("/api/v1/job/create", data=fields, files=files)
                    assert duplicate.json()["data"]["jobId"] == created["jobId"]
                    return UUID(created["jobId"])

                jid = await create("SyntheticImage")
                assert (await post("detail", {"jobId": str(jid)}, foreign))["code"] == 404
                assert await worker.tick()
                a = await attempt(db, jid)
                assert a["state"] == "reconciling" and a["released_at"] is None
                await due_now(db, jid)
                assert await worker.tick()
                a = await attempt(db, jid)
                assert a["state"] == "running" and a["released_at"] is None
                execute_requests = [
                    body for action, body in state["requests"] if action == "execute"
                ]
                assert len(execute_requests) == 2 and execute_requests[0] == execute_requests[1]
                assert len(state["ledgers"]) == 1
                # A running receipt keeps the AI permit even after the HTTP call returns.
                await due_now(db, jid)
                assert await worker.tick()
                a = await attempt(db, jid)
                assert a["provider_state"] == "running" and a["released_at"] is None
                state["mode"] = "delivering"
                await due_now(db, jid)
                assert await worker.tick()
                a = await attempt(db, jid)
                released = a["released_at"]
                assert released is not None and a["provider_state"] == "delivering"
                state["mode"] = "succeeded"
                await due_now(db, jid)
                assert await worker.tick()
                a = await attempt(db, jid)
                assert a["state"] == "succeeded" and a["released_at"] == released
                async with db.transaction() as conn:
                    asset = await row(
                        conn, "SELECT * FROM workshop.assets WHERE attempt_id=:id", id=a["id"]
                    )
                assert asset["state"] == "pending_review" and len(asset["file_manifest"]) == 7
                for entry in asset["file_manifest"].values():
                    data = await store.get(bucket, entry["key"], entry["bytes"])
                    assert hashlib.sha256(data.data).hexdigest() == entry["sha256"]
                detail = await post("detail", {"jobId": str(jid)})
                assert detail["data"]["phase"] == "pending_review"
                for view in ("front", "back", "left", "right", "top", "bottom"):
                    preview = await http.post(
                        "/api/v1/job/preview",
                        json={"jobId": str(jid), "attemptNo": 1, "view": view},
                    )
                    assert preview.status_code == 200 and preview.content.startswith(b"\x89PNG")
                decision = {
                    "jobId": str(jid),
                    "attemptNo": 1,
                    "requestId": str(uuid4()),
                    "action": "save",
                    "name": "Approved",
                }
                saved = await post("decide", decision)
                assert saved["data"]["name"] == "SINGLE-Approved"
                assert (await post("decide", decision)) == saved
                assert (await post("detail", {"jobId": str(jid)}))["data"]["phase"] == "saved"
                assert await service.cleanup_input()
                # Separate real HTTP confirmed failure and same-job retry.
                second = await create("RetryImage")
                assert await worker.tick()
                state["mode"] = "failed"
                await due_now(db, second)
                assert await worker.tick()
                failed = await attempt(db, second)
                assert failed["state"] == "failed" and failed["released_at"] is not None
                retry = {
                    "jobId": str(second),
                    "requestId": str(uuid4()),
                    "expectedAttemptNo": 1,
                }
                r = await post("retry", retry)
                assert r["code"] == 0 and r["data"]["attemptNo"] == 2
                assert (await post("retry", retry)) == r
                assert await worker.tick()
                retried = await attempt(db, second)
                assert retried["id"] != failed["id"]
                state["mode"] = "succeeded"
                await due_now(db, second)
                assert await worker.tick()
                assert (await attempt(db, second))["state"] == "succeeded"
                assert not state["errors"], state["errors"]
                assert len(state["ledgers"]) == 3
                # Run the documented read-only monitoring queries against the actual
                # current schema with populated job/attempt/asset states.
                runbook = (ROOT / "docs/v2.3/operations-observability.md").read_text(encoding="utf-8")
                sql_block = runbook.split("```sql\n", 1)[1].split("```", 1)[0]
                queries = [q.strip() for q in sql_block.split(";") if q.strip()]
                assert len(queries) == 3
                async with db.transaction() as conn:
                    results = [(await conn.execute(text(q))).mappings().all() for q in queries]
                assert sum(r["jobs"] for r in results[0]) == 2
                assert not results[1]
                assert sum(r["finished_attempts"] for r in results[2]) == 3
        finally:
            await provider_http.aclose()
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
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert migration.returncode == 0, migration.stdout + migration.stderr
            s3.create_bucket(Bucket=bucket)
            created_bucket = True
            server = ThreadingHTTPServer(("127.0.0.1", 0), Producer)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(run_scenario(f"http://127.0.0.1:{server.server_port}"))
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
