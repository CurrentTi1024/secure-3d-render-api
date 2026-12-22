import asyncio
from dataclasses import replace

import pytest
from test_generation_queue_pg import change, due, expire, inspect, prepare, preview_keys, submit
from test_generation_worker_pg import Collector, Provider, database, worker

from workshop_api.generation_queue import Delivery, GenerationQueue, StaleClaim, valid_delivery
from workshop_api.generation_worker import DeliveryPlan, TerminalOutcome

pytest_plugins = ("test_postgresql_expand",)


@pytest.mark.parametrize("signal_point", ["claim", "heartbeat"])
def test_stop_before_dispatch_refunds_once_with_same_job_and_window(db_urls, signal_point):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=1)

    async def exercise():
        db, stop, provider = database(url), asyncio.Event(), Provider()

        class StoppingQueue(GenerationQueue):
            captured = None

            async def claim(self, owner):
                result = await super().claim(owner)
                self.captured = result
                if signal_point == "claim":
                    stop.set()
                return result

            async def heartbeat(self, claim):
                await super().heartbeat(claim)
                if signal_point == "heartbeat":
                    stop.set()

        queue = StoppingQueue(db)
        try:
            job = await submit(queue, workspace)
            assert await worker(queue, provider).step_once(stop)
            prior = queue.captured
            assert not provider.sent
            assert inspect(dsn, prior)[:4] == ("waiting_admission", None, None, None)
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("queued",)]
            replacement = await GenerationQueue(db).claim("new-pod")
            assert replacement.job_id == job and replacement.attempt_no == 1
            assert replacement.provider_request_id == prior.provider_request_id
            with pytest.raises(StaleClaim):
                await queue.abandon_before_dispatch(prior)
            assert inspect(dsn, replacement)[0] == "submitting"
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_expired_dispatch_never_refunded_without_authoritative_result(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=1)

    async def exercise():
        db = database(url)
        try:
            queue = GenerationQueue(db)
            await submit(queue, workspace)
            claim = await queue.claim("old-pod")
            expire(dsn, claim)
            with pytest.raises(StaleClaim):
                await queue.abandon_before_dispatch(claim)
            replacement = await queue.claim("replacement")
            assert replacement.state == "reconcile"
            assert inspect(dsn, replacement)[2] is not None
            assert inspect(dsn, replacement)[3] is None
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_conflicting_reservation_is_terminal_without_storage(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=1)

    class ConflictingDelivery(Collector):
        async def inspect(self, claim):
            return DeliveryPlan("synthetic", "urdf")

    async def exercise():
        db, provider, collector = database(url), Provider(), ConflictingDelivery()
        try:
            q = GenerationQueue(db)
            job = await submit(q, workspace)
            claim = await q.claim("old-pod")
            await q.submission_accepted(claim, "id")
            due(dsn, claim)
            claim = await q.claim("old-pod")
            await q.provider_finished(claim, provider_job_id="id", outcome=TerminalOutcome.SUCCEEDED.value)
            claim = await q.claim("old-pod")
            asset = await q.reserve_asset(claim, actor="member", name="synthetic",
                                          bucket="private-test", format_="glb")
            expire(dsn, claim)
            assert await worker(q, provider, collector).step_once()
            assert not collector.staged
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("delivery_failed",)]
            assert change(dsn, "SELECT state FROM assets WHERE id=%s", asset.id) == [("staging",)]
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_receipt_limits_and_canonical_paths():
    from uuid import uuid4

    from workshop_api.generation_queue import StagedAsset
    from workshop_api.schemas import MAX_UPLOAD_BYTES

    workspace, asset = uuid4(), uuid4()
    key = f"robotic_workshop/workspaces/{workspace}/assets/{asset}/model.glb"
    views = preview_keys(StagedAsset(asset, "bucket", key))
    original = Delivery(12, "a"*64, views)
    assert valid_delivery(workspace, asset, original)
    for invalid in (
        replace(original, size_bytes=MAX_UPLOAD_BYTES + 1),
        replace(original, checksum="non-digest"),
        replace(original, preview_keys=views | {"front": views["front"].replace(".png", ".jpg")}),
        replace(original, preview_keys=views | {"front": views["back"]}),
    ):
        assert not valid_delivery(workspace, asset, invalid)
