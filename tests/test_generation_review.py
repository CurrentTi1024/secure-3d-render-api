"""Review against delivered fixtures in real disposable PostgreSQL."""

import asyncio
from uuid import uuid4

import pytest
from test_generation_queue_pg import change, due, prepare, preview_keys, submit

from workshop_api.db import AsyncDatabase
from workshop_api.generation_queue import Delivery, GenerationQueue
from workshop_api.generation_review import GenerationReview, ResultConflict, ResultUnavailable

pytest_plugins = ("test_postgresql_expand",)


async def delivered(queue, workspace, dsn, format_="glb"):
    job = await submit(queue, workspace)
    claim = await queue.claim("test-worker")
    await queue.submission_accepted(claim, "synthetic-upstream")
    due(dsn, claim)
    claim = await queue.claim("test-worker")
    await queue.provider_finished(claim, provider_job_id="synthetic-upstream", outcome="succeeded")
    claim = await queue.claim("test-worker")
    asset = await queue.reserve_asset(
        claim, actor="test", name="SINGLE-test", bucket="synthetic-private", format_=format_,
    )
    await queue.delivery_succeeded(claim, asset.id, Delivery(100, "a"*64, preview_keys(asset)))
    return job, asset


def test_concurrent_same_calibration_persists_once(db_urls):
    dsn, url, workspace = prepare(db_urls)

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            job, asset = await delivered(GenerationQueue(db), workspace, dsn)
            select = """
                SELECT state, scale_xyz, model_key, preview_keys, preview_status, updated_at
                FROM assets WHERE id=%s
            """
            decide = GenerationReview(db).decide
            request = dict(workspace_id=workspace, job_id=job, expected_attempt=1,
                           action="save", scale_xyz=(1, 2, 3))
            a, b = await asyncio.gather(decide(**request), decide(**request))
            assert a == b and a.asset_id == asset.id
            first = change(dsn, select, asset.id)
            assert first[0][:5] == ("saved", [1,2,3], asset.model_key, preview_keys(asset), "stale")
            assert await decide(**request) == a
            assert change(dsn, select, asset.id) == first
            with pytest.raises(ResultConflict):
                await decide(**(request | {"scale_xyz": (1, 1, 1)}))
            with pytest.raises(ResultConflict):
                await decide(**(request | {"action": "discard", "scale_xyz": None}))
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [
                ("delivered",),
            ]
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_concurrent_opposite_decisions_one_winner(db_urls):
    dsn, url, workspace = prepare(db_urls)

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            job, asset = await delivered(GenerationQueue(db), workspace, dsn)
            decide = GenerationReview(db).decide
            request = dict(workspace_id=workspace, job_id=job, expected_attempt=1)
            results = await asyncio.gather(
                decide(**request, action="save"),
                decide(**request, action="discard"),
                return_exceptions=True,
            )
            assert sum(isinstance(result, ResultConflict) for result in results) == 1
            win = next(result for result in results if not isinstance(result, Exception))
            assert change(dsn, "SELECT state, deleted_at FROM assets WHERE id=%s", asset.id) == [
                (win.state, None),
            ]
            assert await decide(**request, action="save" if win.state == "saved" else "discard") == win
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_workspace_and_attempt_guards_and_urdf_calibration(db_urls):
    dsn, url, workspace = prepare(db_urls)

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        try:
            queue = GenerationQueue(db)
            job, asset = await delivered(queue, workspace, dsn, "urdf")
            queued = await submit(queue, workspace)
            decide = GenerationReview(db).decide
            request = dict(workspace_id=workspace, job_id=job, expected_attempt=1, action="save")
            for changes in (
                {"workspace_id": uuid4()}, {"expected_attempt": 2}, {"job_id": queued},
            ):
                with pytest.raises(ResultUnavailable):
                    await decide(**(request | changes))
            with pytest.raises(ResultConflict):
                await decide(**request, scale_xyz=(2, 2, 2))
            assert change(dsn, "SELECT state FROM assets WHERE id=%s", asset.id) == [
                ("pending_review",),
            ]
            assert (await decide(**request)).state == "saved"
        finally:
            await db.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize("overrides", [
    {"expected_attempt": True},
    {"action": "discard", "scale_xyz": (1, 1, 1)},
    {"scale_xyz": (True, 1, 1)},
    {"scale_xyz": (float("nan"), 1, 1)},
    {"scale_xyz": (1, 1, 0)},
])
def test_bad_requests_fail_before_opening_a_transaction(overrides):
    request = dict(workspace_id=uuid4(), job_id=uuid4(), expected_attempt=1, action="save")
    with pytest.raises(ValueError):
        asyncio.run(GenerationReview(None).decide(**(request | overrides)))
