"""Exercise the opt-in HTTP router with the real migrated PostgreSQL schema."""

import asyncio
from uuid import UUID, uuid4

import httpx
from test_generation_queue_pg import change
from test_postgresql_expand import alembic

from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.generation_queue import Delivery, GenerationQueue
from workshop_api.routes.generation_reads import VerifiedReader, generation_read_router
from workshop_api.routes.generation_writes import VerifiedEditor, generation_write_router

pytest_plugins = ("test_postgresql_expand",)
BASE = "/api/generation/v1"


def test_workspace_scope_and_actual_queue_pagination(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    first, second, other_event = uuid4(), uuid4(), uuid4()
    change(dsn, """
        INSERT INTO team_workspaces VALUES
        (%s,'event-a','first',now()), (%s,'event-a','second',now()),
        (%s,'event-b','second',now())
    """, first, second, other_event)

    async def exercise():
        db = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0), allow_local_plaintext=True)
        try:
            identities = {
                "member": VerifiedReader("event-a", "first", frozenset({"first"})),
                "admin": VerifiedReader("event-a", None, frozenset(), True),
            }

            async def identity():
                return identities.get(selected)

            async def editor():
                if selected == "member":
                    return VerifiedEditor("event-a", "member", "first", frozenset({"first"}))
                if selected == "admin":
                    return VerifiedEditor("event-a", "admin", "first", frozenset())
                return None

            app = create_app()
            app.include_router(generation_read_router(db, identity))
            app.include_router(generation_write_router(db, editor))
            queue = GenerationQueue(db)

            async def enqueue(team, model, source):
                return await queue.enqueue(workspace_id=team, actor="actor", request_id=uuid4(),
                                           fingerprint="synthetic", source_type=source,
                                           payload={"modelName": model, "private": "not exposed"})

            target = await enqueue(first, "arm_100%", "text")
            await enqueue(first, "ARMX100Y", "image_video")
            foreign = await enqueue(second, "second", "text")
            await enqueue(other_event, "other event", "text")
            change(dsn, '''
                UPDATE generation_jobs SET created_at = '2026-12-22 01:00+00'
            ''')
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                selected = None
                assert (await c.post(BASE + "/list", json={}, headers={
                    "x-team-id": "first", "x-role": "admin"
                })).status_code == 401
                selected = "member"
                assert (await c.post(BASE + "/list?teamId=second", json={})).json()["code"] == 403
                assert (await c.post(BASE + "/status", json={"jobId": str(foreign)})).json()["code"] == 404
                assert (await c.post(BASE + "/summary", json={"teamId": "second"})).json()["code"] == 422
                first_page = (await c.post(BASE + "/list", json={"limit": 1})).json()
                assert first_page["code"] == 0
                found = first_page["data"]
                assert len(found["items"]) == 1
                following = (await c.post(BASE + "/list", json={
                    "limit": 1, "cursor": found["nextCursor"]
                })).json()["data"]
                assert len(following["items"]) == 1
                assert following["nextCursor"] is None
                assert following["items"][0]["id"] != found["items"][0]["id"]
                filtered = (await c.post(BASE + "/list", json={"search": "_100%"})).json()["data"]
                assert [row["id"] for row in filtered["items"]] == [str(target)]
                result = (await c.post(BASE + "/status", json={"jobId": str(target)})).json()
                assert result["data"]["modelName"] == "arm_100%"
                assert "private" not in str(result)
                assert (await c.post(BASE + "/summary", json={})).json()["data"] == {
                    "active": 2, "pendingReview": 0
                }
                change(dsn, """
                    UPDATE job_execution_logs
                    SET due_at = now() + interval '1 hour' WHERE job_id <> %s
                """, target)
                claim = await queue.claim("worker")
                assert claim.job_id == target
                await queue.submission_accepted(claim, "stub-provider-id")
                change(dsn, "UPDATE job_execution_logs SET due_at=now() WHERE job_id=%s", target)
                claim = await queue.claim("worker")
                await queue.provider_finished(claim, provider_job_id="stub-provider-id", outcome="succeeded")
                claim = await queue.claim("worker")
                asset = await queue.reserve_asset(
                    claim, actor="actor", name="verified asset", bucket="private", format_="glb",
                )
                staged = (await c.post(BASE + "/status", json={"jobId": str(target)})).json()["data"]
                assert staged["assetId"] is None
                await queue.delivery_succeeded(claim, asset.id, Delivery(
                    100, "a"*64, {v: f"{asset.model_key.rsplit('/', 1)[0]}/previews/{v}.png" for v in (
                        "front", "back", "left", "right", "top", "bottom"
                    )},
                ))
                delivered = (await c.post(BASE + "/status", json={"jobId": str(target)})).json()["data"]
                assert delivered["assetState"] == "pending_review"
                assert delivered["attemptNo"] == 1
                assert delivered["assetId"] == str(asset.id)
                assert "private/" not in str(delivered)
                assert (await c.post(BASE + "/summary", json={})).json()["data"] == {
                    "active": 1, "pendingReview": 1
                }
                selected = "admin"
                assert (await c.post(BASE + "/list", json={})).json()["code"] == 403
                other = (await c.post(BASE + "/list?teamId=second", json={})).json()["data"]
                assert [row["id"] for row in other["items"]] == [str(foreign)]
                assert (await c.get(BASE + "/list")).status_code == 405
                payload = {"clientRequestId": str(uuid4()), "sourceType": "text",
                           "prompt": "  a robot stand  ", "modelName": "single-SINGLE-Stand"}
                selected = None
                assert (await c.post(BASE + "/submit", json=payload, headers={
                    "x-role": "admin", "x-team-id": "first"
                })).status_code == 401
                selected = "admin"
                assert (await c.post(BASE + "/submit", json=payload)).json()["code"] == 403
                selected = "member"
                assert (await c.post(BASE + "/submit?teamId=second", json=payload)).json()["code"] == 403
                assert (await c.post(BASE + "/submit", json={**payload, "sourceType": "image_video"})).json()["code"] == 422
                assert (await c.post(BASE + "/submit", json={**payload, "modelName": "../stand"})).json()["code"] == 422
                responses = await asyncio.gather(*(c.post(BASE + "/submit", json=payload) for _ in range(2)))
                submitted = responses[0].json()["data"]["jobId"]
                assert responses[1].json()["data"]["jobId"] == submitted
                assert (await c.post(BASE + "/submit", json={**payload, "modelName": "SINGLE-Stand"})).json()["data"]["jobId"] == submitted
                assert (await c.post(BASE + "/submit", json={**payload, "modelName": "Changed"})).json()["code"] == 409
                by_id = (await c.post(BASE + "/status", json={"jobId": submitted})).json()["data"]
                assert by_id["modelName"] == "SINGLE-Stand"
                retry = {"jobId": submitted, "expectedAttempt": 1}
                assert (await c.post(BASE + "/retry", json=retry)).json()["code"] == 409
                assert (await c.post(BASE + "/retry", json={**retry, "jobId": str(foreign)})).json()["code"] == 409
                claim = await queue.claim("worker")
                assert str(claim.job_id) == submitted
                await queue.submission_accepted(claim, "failed-provider")
                change(dsn, "UPDATE job_execution_logs SET due_at=now() WHERE job_id=%s", UUID(submitted))
                claim = await queue.claim("worker")
                await queue.provider_finished(claim, provider_job_id="failed-provider", outcome="failed")
                attempts = await asyncio.gather(*(c.post(BASE + "/retry", json=retry) for _ in range(2)))
                assert sorted(r.json()["code"] for r in attempts) == [0, 409]
                status = (await c.post(BASE + "/status", json={"jobId": submitted})).json()["data"]
                assert status["attemptNo"] == 2 and status["phase"] == "queued"
        finally:
            await db.dispose()

    asyncio.run(exercise())
