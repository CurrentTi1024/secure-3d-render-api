"""Isolated PostgreSQL worker tests: in-process adapters only, no network."""
import asyncio
from uuid import uuid4

from test_generation_queue_pg import change, due, expire, inspect, prepare, submit

from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.generation_queue import Delivery, GenerationQueue
from workshop_api.generation_worker import (
    Accepted,
    DeliveryPlan,
    GenerationWorker,
    Pending,
    TerminalOutcome,
    Unconfirmed,
    VerifiedTerminal,
    WorkerLimits,
)

pytest_plugins = ("test_postgresql_expand",)

VIEWS = ("front", "back", "left", "right", "top", "bottom")


class Provider:
    def __init__(self):
        self.sent = []
        self.seen = []
        self.observation = Unconfirmed()

    async def submit(self, claim):
        self.sent.append(claim)
        return Accepted(claim.provider_request_id, "stub-task")

    async def observe(self, claim):
        self.seen.append(claim)
        return self.observation


class Collector:
    def __init__(self):
        self.staged = []

    async def inspect(self, claim):
        assert claim.provider_job_id == "stub-task"
        return DeliveryPlan("synthetic model", "glb")

    async def collect(self, claim, asset):
        self.staged.append(asset)
        base = asset.model_key.rsplit("/", 1)[0]
        return Delivery(128, "test-sha", {view: f"{base}/previews/{view}.png" for view in VIEWS})


def database(url):
    return AsyncDatabase(url, DatabaseProfile(2, 0), allow_local_plaintext=True)


def worker(queue, provider, collector=None, *, owner="pod-a", **limits):
    return GenerationWorker(
        queue, provider, collector or Collector(), owner=owner, bucket="private-test",
        limits=WorkerLimits(**limits),
    )


def test_only_verified_matching_terminal_releases_before_collection(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)

    async def exercise():
        db = database(url)
        queue, provider, collector = GenerationQueue(db), Provider(), Collector()
        engine = worker(queue, provider, collector)
        try:
            job = await submit(queue, workspace)
            assert await engine.step_once()
            original = provider.sent[0]
            assert inspect(dsn, original)[3] is None
            for bad in (
                {"provider_job_id": "stub-task", "outcome": "succeeded"},
                VerifiedTerminal(uuid4(), "stub-task", TerminalOutcome.SUCCEEDED),
                VerifiedTerminal(original.provider_request_id, "wrong-job", TerminalOutcome.SUCCEEDED),
            ):
                provider.observation = bad
                due(dsn, original)
                assert await engine.step_once()
                assert inspect(dsn, original)[3] is None and not collector.staged

            provider.observation = VerifiedTerminal(
                original.provider_request_id, "stub-task", TerminalOutcome.SUCCEEDED,
            )
            due(dsn, original)
            assert await engine.step_once()
            assert inspect(dsn, original)[0] == "collecting" and inspect(dsn, original)[3] is not None
            assert not collector.staged and change(dsn, "SELECT count(*) FROM assets") == [(0,)]
            assert await engine.step_once()
            assert len(collector.staged) == 1
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("delivered",)]
            assert change(dsn, "SELECT state,created_by FROM assets") == [("pending_review", "member")]
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_no_remote_id_without_authenticated_proof_neither_releases_nor_resends(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)

    class TimeoutProvider(Provider):
        async def submit(self, claim):
            self.sent.append(claim)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return Accepted(claim.provider_request_id, "stub-task")  # Returned only after deadline.

    async def exercise():
        db = database(url)
        queue, provider = GenerationQueue(db), TimeoutProvider()
        engine = worker(queue, provider, provider_seconds=0.05)
        try:
            await submit(queue, workspace)
            await submit(queue, workspace)
            assert await engine.step_once()
            sent = provider.sent[0]
            assert inspect(dsn, sent)[0] == "reconcile" and inspect(dsn, sent)[3] is None
            assert not await engine.step_once()
            for reply in ({"not_accepted": True}, Unconfirmed()):
                due(dsn, sent)
                provider.observation = reply
                assert await engine.step_once()
                assert inspect(dsn, sent)[0] == "reconcile" and inspect(dsn, sent)[3] is None
            provider.observation = Pending(sent.provider_request_id, "stub-task")
            due(dsn, sent)
            assert await engine.step_once()
            assert inspect(dsn, sent)[0] == "running" and inspect(dsn, sent)[3] is None
            assert len(provider.sent) == 1
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_graceful_stop_drains_bounded_local_steps_without_new_admission(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=5, global_=5, window=10)

    class BlockingProvider(Provider):
        def __init__(self):
            super().__init__()
            self.ready = asyncio.Event()
            self.allow_return = asyncio.Event()
            self.active = self.peak = 0

        async def submit(self, claim):
            self.active += 1
            self.peak = max(self.active, self.peak)
            if self.active == 2:
                self.ready.set()
            try:
                await self.allow_return.wait()
                return await super().submit(claim)
            finally:
                self.active -= 1

    async def exercise():
        db = database(url)
        queue, provider = GenerationQueue(db), BlockingProvider()
        engine = worker(queue, provider, slots=2, shutdown_seconds=1)
        try:
            for _ in range(4):
                await submit(queue, workspace)
            stop = asyncio.Event()
            run = asyncio.create_task(engine.serve(stop))
            try:
                await asyncio.wait_for(provider.ready.wait(), 2)
                stop.set()
                provider.allow_return.set()
                await asyncio.wait_for(run, 2)
            finally:
                if not run.done():
                    run.cancel()
                    await asyncio.gather(run, return_exceptions=True)
            assert provider.peak == 2 and len(provider.sent) == 2
            assert change(dsn, """
                SELECT execution_state,count(*) FROM job_execution_logs
                 GROUP BY execution_state ORDER BY execution_state
            """) == [("running", 2), ("waiting_admission", 2)]
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_shutdown_timeout_cancels_in_flight_and_restart_reconciles(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)

    class WaitingProvider(Provider):
        def __init__(self):
            super().__init__()
            self.started = asyncio.Event()
            self.cancelled = asyncio.Event()

        async def submit(self, claim):
            self.sent.append(claim)
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                return Accepted(claim.provider_request_id, "stub-task")  # Ignored after local abandon.

    async def exercise():
        db, replacement_db = database(url), database(url)
        queue, replacement = GenerationQueue(db), GenerationQueue(replacement_db)
        provider = WaitingProvider()
        engine = worker(queue, provider, slots=1, shutdown_seconds=0.02)
        try:
            await submit(queue, workspace)
            stop = asyncio.Event()
            run = asyncio.create_task(engine.serve(stop))
            try:
                await asyncio.wait_for(provider.started.wait(), 2)
                stop.set()
                await asyncio.wait_for(run, 2)
            finally:
                if not run.done():
                    run.cancel()
                    await asyncio.gather(run, return_exceptions=True)
            assert provider.cancelled.is_set()
            original = provider.sent[0]
            assert inspect(dsn, original)[0] == "submitting" and inspect(dsn, original)[3] is None
            await db.dispose()
            expire(dsn, original)
            assert await worker(replacement, provider, owner="replacement").step_once()
            assert len(provider.sent) == 1 and len(provider.seen) == 1
            assert provider.seen[0].fence > original.fence
            assert inspect(dsn, original)[0] == "reconcile" and inspect(dsn, original)[3] is None
        finally:
            await db.dispose()
            await replacement_db.dispose()

    asyncio.run(exercise())


def test_heartbeat_renewal_and_forced_takeover_prevent_stale_ack(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)
    change(dsn, "UPDATE job_runtime_config SET heartbeat_seconds=1, lease_seconds=5")

    class SlowProvider(Provider):
        def __init__(self):
            super().__init__()
            self.started = asyncio.Event()
            self.allow_return = asyncio.Event()

        async def submit(self, claim):
            self.sent.append(claim)
            self.started.set()
            await self.allow_return.wait()
            return Accepted(claim.provider_request_id, "stub-task")

    async def exercise():
        db, replacement_db = database(url), database(url)
        queue, replacement = GenerationQueue(db), GenerationQueue(replacement_db)
        provider = SlowProvider()
        engine = worker(queue, provider)
        try:
            await submit(queue, workspace)
            step = asyncio.create_task(engine.step_once())
            try:
                await asyncio.wait_for(provider.started.wait(), 2)
                claim = provider.sent[0]
                sql = "SELECT lease_until FROM job_execution_logs WHERE id=%s"
                first = change(dsn, sql, claim.execution_id)[0][0]
                async with asyncio.timeout(3):
                    while change(dsn, sql, claim.execution_id)[0][0] <= first:
                        await asyncio.sleep(0.05)

                expire(dsn, claim)
                replaced = await replacement.claim("replacement")
                assert replaced and replaced.state == "reconcile" and replaced.fence > claim.fence
                provider.allow_return.set()
                await asyncio.wait_for(step, 2)
                assert inspect(dsn, claim)[0] == "reconcile" and inspect(dsn, claim)[1] is None
                assert inspect(dsn, claim)[3] is None
            finally:
                if not step.done():
                    step.cancel()
                    await asyncio.gather(step, return_exceptions=True)
        finally:
            await db.dispose()
            await replacement_db.dispose()

    asyncio.run(exercise())


def test_unexpected_delivery_exception_retries_and_invalid_receipt_is_not_published(db_urls, caplog):
    dsn, url, workspace = prepare(db_urls)

    class FailureCollector(Collector):
        async def collect(self, claim, asset):
            self.staged.append(asset)
            if len(self.staged) == 1:
                raise RuntimeError("test confidential payload")
            receipt = await super().collect(claim, asset)
            receipt.preview_keys["top"] = "another-workspace/previews/top.png"
            return receipt

    async def exercise():
        db = database(url)
        queue, provider, collector = GenerationQueue(db), Provider(), FailureCollector()
        engine = worker(queue, provider, collector)
        try:
            await submit(queue, workspace)
            assert await engine.step_once()
            c = provider.sent[0]
            provider.observation = VerifiedTerminal(
                c.provider_request_id, "stub-task", TerminalOutcome.SUCCEEDED,
            )
            due(dsn, c)
            assert await engine.step_once()
            assert await engine.step_once()
            assert inspect(dsn, c)[0] == "collecting" and inspect(dsn, c)[6] == 1
            due(dsn, c)
            assert await engine.step_once()
            assert inspect(dsn, c)[0] == "delivery_failed" and inspect(dsn, c)[3] is not None
            assert collector.staged[0] == collector.staged[1]
            assert change(dsn, "SELECT state FROM assets") == [("staging",)]
            assert "test confidential payload" not in caplog.text
        finally:
            await db.dispose()

    asyncio.run(exercise())
