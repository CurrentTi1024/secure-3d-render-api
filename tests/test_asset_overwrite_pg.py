"""Real PostgreSQL asset overwrite preflight; no object store calls."""
import asyncio
from uuid import uuid4

import httpx
import pytest
from test_generation_queue_pg import change, prepare
from test_generation_review import delivered

from workshop_api.asset_overwrite import AssetOverwrite, AssetUnavailable, OverwriteConflict
from workshop_api.db import AsyncDatabase
from workshop_api.generation_queue import GenerationQueue
from workshop_api.generation_review import GenerationReview
from workshop_api.routes.generation_reads import VerifiedReader, generation_read_workspace
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope
from workshop_api.routes.saved_assets import saved_assets_router

pytest_plugins = ("test_postgresql_expand",)


def test_fenced_reserve_replay_and_delete(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url, workspace = prepare(db_urls)

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            queue = GenerationQueue(db)
            job, asset = await delivered(queue, workspace, dsn)
            await GenerationReview(db).decide(
                workspace_id=workspace, job_id=job, expected_attempt=1, action="save",
            )
            repo = AssetOverwrite(db)
            request = dict(workspace_id=workspace, asset_id=asset.id, operation_id=uuid4(),
                           actor_id="actor", current_checksum="a"*64, proposed_checksum="b"*64,
                           previous_etag='"valid-multipart-2"')
            with pytest.raises(ValueError):
                await repo.prepare(**(request | {"previous_etag": '*'}))
            with pytest.raises(AssetUnavailable):
                await repo.prepare(**(request | {"workspace_id": uuid4()}))
            with pytest.raises(OverwriteConflict):
                await repo.prepare(**(request | {"current_checksum": "c"*64}))

            same_a, same_b = await asyncio.gather(
                repo.prepare(**request), repo.prepare(**request),
            )
            assert same_a == same_b and same_a.state == "prepared"
            with pytest.raises(OverwriteConflict):
                await repo.prepare(**(request | {"actor_id": "different"}))
            with pytest.raises(OverwriteConflict):
                await repo.prepare(**(request | {"proposed_checksum": "c"*64}))
            with pytest.raises(OverwriteConflict):
                await repo.prepare(**(request | {"operation_id": uuid4()}))

            cancel = {k: request[k] for k in ("workspace_id", "asset_id", "operation_id", "actor_id")}
            with pytest.raises(OverwriteConflict):
                await repo.cancel_prepared(**(cancel | {"actor_id": "other"}))

            async def identity():
                return VerifiedReader("event", "team", frozenset({"team"}))

            async def editor():
                return VerifiedEditor("event", "actor", "team", frozenset({"team"}))

            app = create_app()
            app.include_router(saved_assets_router(
                db, generation_read_workspace(db, identity), generation_editor_scope(db, editor),
            ))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                async def delete():
                    return await client.post("/api/assets/v1/delete", json={"assetId": str(asset.id)})

                assert (await delete()).json()["code"] == 409
                assert (await repo.cancel_prepared(**cancel)).state == "failed"
                assert (await repo.cancel_prepared(**cancel)).state == "failed"
                assert (await repo.prepare(**request)).state == "failed"

                # Prove different operation IDs cannot acquire capacity concurrently.
                ops = [uuid4(), uuid4()]
                results = await asyncio.gather(*(
                    repo.prepare(**(request | {"operation_id": op})) for op in ops
                ), return_exceptions=True)
                assert sum(isinstance(result, OverwriteConflict) for result in results) == 1
                winner = next(result for result in results if not isinstance(result, Exception))
                cancel["operation_id"] = winner.operation_id

                # Simulate an ambiguous adapter write; neither cancellation nor delete may release it.
                change(dsn, "UPDATE asset_write_ops SET state='needs_reconcile' WHERE id=%s",
                       winner.operation_id)
                assert (await repo.prepare(**(request | {
                    "operation_id": winner.operation_id
                }))).state == "needs_reconcile"
                with pytest.raises(OverwriteConflict):
                    await repo.cancel_prepared(**cancel)
                assert (await delete()).json()["code"] == 409

                # No writer exists here. Simulate an externally reconciled failure for this fixture.
                change(dsn, "UPDATE asset_write_ops SET state='failed',finished_at=now() WHERE id=%s",
                       winner.operation_id)
                assert (await delete()).json()["data"]["deleted"] is True
                with pytest.raises(AssetUnavailable):
                    await repo.prepare(**(request | {"operation_id": uuid4()}))
                assert change(dsn, "SELECT checksum,model_key FROM assets WHERE id=%s", asset.id) == [
                    ("a"*64, asset.model_key),
                ]
        finally:
            await db.dispose()

    asyncio.run(exercise())
