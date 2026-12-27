"""Opt-in decision route exercises the real asset transaction."""

import asyncio
from uuid import uuid4

import httpx
from test_generation_queue_pg import change, prepare
from test_generation_review import delivered

from workshop_api.db import AsyncDatabase
from workshop_api.generation_queue import GenerationQueue
from workshop_api.routes.generation_decisions import generation_review_router
from workshop_api.routes.generation_reads import VerifiedReader, generation_read_router
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope

pytest_plugins = ("test_postgresql_expand",)
BASE = "/api/generation/v1"


def test_decision_requires_member_and_replays_without_a_second_mutation(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url, first = prepare(db_urls)
    second = uuid4()
    change(dsn, "INSERT INTO team_workspaces VALUES (%s,'event','second',now())", second)

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            queue = GenerationQueue(db)
            first_job, first_asset = await delivered(queue, first, dsn)
            second_job, second_asset = await delivered(queue, second, dsn)

            async def identity():
                return selected

            async def editor():
                return selected_editor

            app = create_app()
            assert not any(route.path == BASE + "/decision" for route in app.routes)
            app.include_router(generation_read_router(db, identity))
            app.include_router(generation_review_router(db, generation_editor_scope(db, editor)))
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                async def decide(job, url_team="", **overrides):
                    body = {"jobId": str(job), "expectedAttempt": 1, "action": "save", **overrides}
                    return await client.post(BASE + "/decision" + url_team, json=body)

                selected = None
                selected_editor = None
                assert (await decide(first_job)).status_code == 401
                selected = VerifiedReader("event", "team", frozenset({"team"}), True)
                selected_editor = VerifiedEditor("event", "owner", "team", frozenset())
                admin_view = await client.post(
                    BASE + "/status?teamId=second", json={"jobId": str(second_job)},
                )
                assert admin_view.json()["data"]["assetId"] == str(second_asset.id)
                assert (await decide(first_job)).json()["code"] == 403
                selected_editor = VerifiedEditor("event", "owner", "team", frozenset({"team"}))
                assert (await decide(second_job, "?teamId=second")).json()["code"] == 403
                assert (await decide(second_job)).json()["code"] == 404
                assert (await decide(first_job, expectedAttempt=2)).json()["code"] == 404
                assert (await decide(first_job, expectedAttempt=True)).json()["code"] == 422
                assert (await decide(first_job, scaleXYZ=[1, True, 1])).json()["code"] == 422
                assert (await decide(first_job, action="discard", scaleXYZ=[1, 1, 1])).json()[
                    "code"
                ] == 422
                assert (await decide(first_job, teamId="second")).json()["code"] == 422
                a = await decide(first_job, scaleXYZ=[2, 2, 2])
                assert a.status_code == 200
                assert a.json()["data"] == {
                    "assetId": str(first_asset.id), "assetState": "saved", "scaleXYZ": [2, 2, 2],
                }
                snapshot_sql = "SELECT updated_at FROM assets WHERE id=%s"
                before = change(dsn, snapshot_sql, first_asset.id)
                assert (await decide(first_job, scaleXYZ=[2, 2, 2])).json() == a.json()
                assert change(dsn, snapshot_sql, first_asset.id) == before
                assert (await decide(first_job, action="discard")).json()["code"] == 409
                selected_editor = VerifiedEditor("event", "owner2", "second", frozenset({"second"}))
                discarded = await decide(second_job, action="discard")
                assert discarded.json()["data"]["assetState"] == "discarded"
                assert (await decide(second_job, action="discard")).json() == discarded.json()
                assert (await client.get(BASE + "/decision")).status_code == 405
        finally:
            await db.dispose()

    asyncio.run(exercise())
