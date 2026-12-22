"""Real ASGI/lifespan against migrated disposable PostgreSQL, with test-only identity."""
from uuid import uuid4

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from test_generation_queue_pg import change
from test_postgresql_expand import alembic

from workshop_api.db import AsyncDatabase
from workshop_api.routes.generation_reads import VerifiedReader
from workshop_api.routes.generation_writes import VerifiedEditor
from workshop_api.stage_app import MAX_JSON_BYTES, create_stage_app

pytest_plugins = ("test_postgresql_expand",)
BASE = "/api/generation/v1"
ORIGIN = "http://127.0.0.1:51591"


async def reader():
    return VerifiedReader("stage-event", "stage-team", frozenset({"stage-team"}))


async def writer():
    return VerifiedEditor("stage-event", "stage-actor", "stage-team", frozenset({"stage-team"}))


def test_stage_origin_limits_lifespan_and_database(db_urls):
    dsn, url = db_urls
    db = AsyncDatabase(url, allow_local_plaintext=True)
    with pytest.raises(ValueError, match="origin"):
        create_stage_app(db, origin="http://external.invalid", verified_reader=reader, verified_editor=writer)
    app = create_stage_app(db, origin=ORIGIN, verified_reader=reader, verified_editor=writer)
    with pytest.raises(Exception) as startup:
        with TestClient(app):
            pytest.fail("Startup must fail before migration.")
    assert "alembic_version" in str(startup.value)
    alembic(url, "upgrade", "head")
    change(dsn, "INSERT INTO team_workspaces VALUES (%s,'stage-event','stage-team',now())", uuid4())
    router = APIRouter()

    @router.post("/api/contracts/v1/ping")
    async def extension():
        return {"code": 0, "message": "Success", "data": {"pong": True}}

    app = create_stage_app(db, origin=ORIGIN, verified_reader=reader, verified_editor=writer,
                           additional_routers=(router,))
    with TestClient(app, headers={"x-workshop": "1", "origin": ORIGIN}) as client:
        ready = client.post("/api/system/v1/ready", json={})
        assert ready.json()["data"] == {"ready": True}
        assert ready.headers["cache-control"] == "private, no-store"
        assert client.post("/api/contracts/v1/ping", json={}).json()["data"] == {"pong": True}
        assert client.post(BASE + "/summary", json={}, headers={"origin": "http://other.invalid"}).status_code == 401
        assert client.post(BASE + "/summary", json={}, headers={"sec-fetch-site": "cross-site"}).status_code == 401
        assert client.post(BASE + "/summary", json={}, headers={"x-workshop": "0"}).status_code == 401
        assert client.post(BASE + "/summary", content="{}").status_code == 415
        assert client.get(BASE + "/summary").status_code == 405
        assert client.post("/api/unknown", json={}).status_code == 404
        payload = {"clientRequestId": str(uuid4()), "sourceType": "text",
                   "modelName": "Stage Asset", "prompt": "A synthetic asset"}
        assert client.post(BASE + "/submit", json=payload).json()["code"] == 0
        summary = client.post(BASE + "/summary", json={}).json()
        assert summary["data"] == {"pendingReview": 0, "active": 1}
        denied = client.post(BASE + "/summary?teamId=other", json={})
        assert denied.status_code == 200 and denied.json()["code"] == 403
        for resp in [client.post(BASE + "/summary", json={"x": "a" * MAX_JSON_BYTES}),
                     client.post(BASE + "/summary", content=iter([b" " * 40000, b" " * 40000]),
                                 headers={"content-type": "application/json"})]:
            assert resp.status_code == 413
            assert resp.json()["code"] == 413
