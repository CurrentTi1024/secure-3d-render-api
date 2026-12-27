"""Process liveness and bounded PostgreSQL readiness are private probe contracts."""

import asyncio
from time import monotonic

import httpx
import psycopg
from fastapi.testclient import TestClient
from test_v23_boundary_storage import DB, Identity
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn

from workshop_api.app import create_v23_app
from workshop_api.db import V23_REVISION, V23Database


def test_private_health_live_ready_boundary_and_dependency_separation():
    identity = Identity()
    calls = []

    async def probe_checker():
        calls.append("probe")

    async def deep_startup_check():
        calls.append("startup")

    app = create_v23_app(
        DB(), origin="http://127.0.0.1", identity=identity, routers=[],
        readiness_checker=deep_startup_check, probe_checker=probe_checker,
    )
    with TestClient(app) as client:
        assert calls == ["startup"]
        live = client.get("/health/live")
        assert live.status_code == 200
        assert live.json()["code"] == 0 and live.json()["data"] == {"alive": True}
        assert calls == ["startup"] and identity.calls == 0
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json()["code"] == 0 and ready.json()["data"] == {"ready": True}
        assert calls == ["startup","probe"] and identity.calls == 0
        for path in ("/health/live","/health/ready"):
            assert client.post(path,json={}).status_code == 405
            assert client.get(path+"?extra=1").status_code == 400
            for header in (
                {"Origin":"http://127.0.0.1"},
                {"Cookie":"oauth2_proxy=synthetic"},
                {"Authorization":"Bearer valid-test-token"},
                {"X-Forwarded-User":"browser"},
                {"Sec-Fetch-Site":"same-origin"},
            ):
                response=client.get(path,headers=header)
                assert response.status_code == 403 and response.json()["code"] == 403
        assert calls == ["startup","probe"] and identity.calls == 0
        old=client.post("/api/workbench/v1/system/ready",json={},
                        headers={"Authorization":"Bearer valid-test-token"})
        assert old.status_code == 404
        assert old.json()["code"] == 404
        assert "/api/workbench/v1/system/ready" not in app.openapi()["paths"]


def test_readiness_failure_and_deadline_do_not_damage_liveness():
    async def scenario():
        identity = Identity()
        calls, cancelled = [], asyncio.Event()

        async def dependency():
            calls.append("probe")
            if len(calls)==1:
                raise OSError("synthetic PG unavailable (must not leak)")
            try:
                await asyncio.sleep(60)
            finally:
                cancelled.set()

        app=create_v23_app(
            DB(),origin="http://127.0.0.1",identity=identity,routers=[],probe_checker=dependency,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url="http://127.0.0.1",
        ) as client:
            failed=await client.get("/health/ready")
            assert failed.status_code==503 and failed.json()["code"]==503
            assert failed.json()["data"] is None and "synthetic" not in failed.text
            assert (await client.get("/health/live")).json()["data"]=={"alive":True}
            start=monotonic()
            pending=asyncio.create_task(client.get("/health/ready"))
            await asyncio.sleep(0)
            # Liveness remains independent even while a readiness request is awaiting PG.
            live=await asyncio.wait_for(client.get("/health/live"),timeout=1)
            assert live.status_code==200 and live.json()["data"]=={"alive":True}
            delayed=await asyncio.wait_for(pending,timeout=5)
            elapsed=monotonic()-start
            assert elapsed<5 and delayed.status_code==503 and delayed.json()["code"]==503
            assert delayed.json()["data"] is None and cancelled.is_set()
            assert calls==["probe","probe"] and identity.calls==0
    asyncio.run(scenario())


def test_readiness_checks_actual_postgres_migration_and_protocol(dsn):
    alembic(dsn,"upgrade","head")

    async def scenario():
        db=V23Database(dsn,allow_local_plaintext=True)
        protocols={"image_video":"receipt_v23","text":"receipt_v23"}
        async def checker():
            await db.probe_ready(protocols)
        try:
            app=create_v23_app(db, origin="http://127.0.0.1", identity=Identity(),
                routers=[],probe_checker=checker)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                   base_url="http://127.0.0.1") as client:
                assert (await client.get("/health/ready")).json()["data"]=={"ready":True}
                with psycopg.connect(dsn) as conn:
                    conn.execute("UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24' WHERE scope='text'")
                rejected=await client.get("/health/ready")
                assert rejected.status_code==503 and rejected.json()["data"] is None
                assert (await client.get("/health/live")).json()["data"]=={"alive":True}
                with psycopg.connect(dsn) as conn:
                    conn.execute("UPDATE workbench.job_runtime_config SET provider_protocol='receipt_v23' WHERE scope='text'")
                    conn.execute("UPDATE public.alembic_version SET version_num='wrong-revision'")
                assert (await client.get("/health/ready")).status_code==503
                with psycopg.connect(dsn) as conn:
                    conn.execute("UPDATE public.alembic_version SET version_num=%s",(V23_REVISION,))
                assert (await client.get("/health/ready")).json()["data"]=={"ready":True}
        finally:
            await db.dispose()
    asyncio.run(scenario())
