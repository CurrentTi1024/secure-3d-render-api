"""Opt-in saved-model routes against generation decision and real PostgreSQL."""
import asyncio
from uuid import uuid4

import httpx
from test_generation_queue_pg import change, prepare
from test_generation_review import delivered

from workshop_api.db import AsyncDatabase
from workshop_api.generation_queue import GenerationQueue
from workshop_api.generation_review import GenerationReview
from workshop_api.routes.generation_reads import VerifiedReader, generation_read_workspace
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope
from workshop_api.routes.saved_assets import saved_assets_router

pytest_plugins = ("test_postgresql_expand",)
BASE = "/api/assets/v1"


def test_saved_assets_filters_visibility_and_soft_delete(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url, first = prepare(db_urls, window=20)
    second = uuid4()
    change(dsn, "INSERT INTO team_workspaces VALUES (%s,'event','second',now())", second)

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            queue = GenerationQueue(db)
            first_job, first_ai = await delivered(queue, first, dsn)
            second_job, second_ai = await delivered(queue, second, dsn)
            _, pending = await delivered(queue, first, dsn)
            review = GenerationReview(db)
            for workspace, job in [(first, first_job), (second, second_job)]:
                await review.decide(
                    workspace_id=workspace, job_id=job, expected_attempt=1, action="save",
                )
            assembly = uuid4()
            change(dsn, """
                INSERT INTO assets (
                    id, workspace_id, created_by, source, kind, state, name, bucket, model_key,
                    format, preview_status, created_at, updated_at
                ) VALUES (%s, %s,'fixture','assembly','assembly','saved','ASSEMBLY-100%%_A',
                          'private-test','private-assembly-key','glb','absent',now(),now())
            """, assembly, first)
            change(dsn, "UPDATE assets SET updated_at='2026-12-20 12:00+00'")

            async def identity():
                return reader

            async def write_identity():
                return editor

            app = create_app()
            assert not any(route.path.startswith(BASE) for route in app.routes)
            app.include_router(saved_assets_router(
                db, generation_read_workspace(db, identity), generation_editor_scope(db, write_identity),
            ))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                async def call(route, body, team=""):
                    return await client.post(BASE + route + team, json=body)

                reader = None
                editor = None
                assert (await call("/list", {})).status_code == 401
                reader = VerifiedReader("event", "team", frozenset({"team"}), True)
                editor = VerifiedEditor("event", "actor", "team", frozenset({"team"}))

                body = {"limit": 1}
                page = (await call("/list", body)).json()["data"]
                following = (await call("/list", body | {"cursor": page["nextCursor"]})).json()["data"]
                assert following["nextCursor"] is None
                assert {row["id"] for row in page["items"] + following["items"]} == {
                    str(first_ai.id), str(assembly),
                }
                filtered = (await call("/list", {"kind": "assembly", "search": "%_a"})).json()["data"]
                assert [item["id"] for item in filtered["items"]] == [str(assembly)]
                assert (await call("/list", {"kind": "assembly", "search": "%_b"})).json()[
                    "data"
                ]["items"] == []
                assert "private" not in str(filtered)
                assert (await call("/list", {"limit": 101})).json()["code"] == 422
                assert (await call("/list", {"cursor": {"updatedAt": "2026-12-20", "id": str(assembly)}})).json()[
                    "code"
                ] == 422
                assert (await call("/status", {"assetId": str(pending.id)})).json()["code"] == 404
                assert (await call("/status", {"assetId": str(second_ai.id)})).json()["code"] == 404
                assert (await call("/status", {"assetId": str(second_ai.id)}, "?teamId=second")).json()[
                    "code"
                ] == 0
                assert (await call("/delete", {"assetId": str(second_ai.id)}, "?teamId=second")).json()[
                    "code"
                ] == 403
                assert (await call("/delete", {"assetId": str(pending.id)})).json()["code"] == 404
                assert (await call("/delete", {"assetId": str(second_ai.id)})).json()["code"] == 404

                sql = """
                    SELECT state, deleted_at, updated_at, bucket, model_key, preview_keys
                    FROM assets WHERE id=%s
                """
                before = change(dsn, sql, first_ai.id)[0]
                result = {"assetId": str(first_ai.id), "deleted": True}
                one, two = await asyncio.gather(*(
                    call("/delete", {"assetId": str(first_ai.id)}) for _ in range(2)
                ))
                assert one.json()["data"] == two.json()["data"] == result
                after = change(dsn, sql, first_ai.id)[0]
                assert after[0] == "saved" and after[1] is not None
                assert after[3:] == before[3:]
                assert (await call("/delete", {"assetId": str(first_ai.id)})).json()["data"] == result
                assert change(dsn, sql, first_ai.id)[0] == after
                assert (await call("/status", {"assetId": str(first_ai.id)})).json()["code"] == 404
                remaining = (await call("/list", {})).json()["data"]["items"]
                assert [item["id"] for item in remaining] == [str(assembly)]
                assert (await client.get(BASE + "/list")).status_code == 405
        finally:
            await db.dispose()

    asyncio.run(exercise())
