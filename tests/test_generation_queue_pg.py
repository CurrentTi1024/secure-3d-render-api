"""Phase 2 repository tests using isolated real PG and an in-process provider stub."""
import asyncio
from uuid import uuid4

import psycopg
import pytest
from test_postgresql_expand import alembic

from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.generation_queue import Delivery, GenerationQueue, QueueConflict, StaleClaim

pytest_plugins = ("test_postgresql_expand",)

PROFILE = DatabaseProfile(pool_size=1, max_overflow=0, pool_timeout=4)
def preview_keys(asset):
    root = asset.model_key.rsplit("/", 1)[0]
    return {v: f"{root}/previews/{v}.png" for v in ("front", "back", "left", "right", "top", "bottom")}


class ProviderStub:
    def __init__(self):
        self.requests = []

    def accepted(self, claim):
        self.requests.append(claim.provider_request_id)
        return f"upstream-{claim.provider_request_id}"


def prepare(db_urls, *, worker=2, global_=4, window=2):
    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    workspace = uuid4()
    change(dsn, "INSERT INTO team_workspaces VALUES (%s,'event','team',now())", workspace)
    change(dsn, """
        UPDATE job_runtime_config SET worker_concurrency=%s, worker_global_concurrency=%s,
        admission_limit=%s
    """, worker, global_, window)
    return dsn, url, workspace


def change(dsn, statement, *args):
    with psycopg.connect(dsn) as conn:
        cursor = conn.execute(statement, args)
        return cursor.fetchall() if cursor.description else None


async def submit(queue, workspace, request_id=None, fingerprint="same input"):
    return await queue.enqueue(
        workspace_id=workspace, actor="member", request_id=request_id or uuid4(),
        fingerprint=fingerprint, source_type="text", payload={"prompt": "synthetic gripper"},
    )


def inspect(dsn, claim):
    return change(dsn, """
        SELECT execution_state, provider_job_id, ai_slot_acquired_at, ai_slot_released_at,
               provider_finished_at, lease_owner, step_retry_count
          FROM job_execution_logs WHERE id=%s
    """, claim.execution_id)[0]


def expire(dsn, claim):
    change(dsn, """
        UPDATE job_execution_logs SET lease_until=now()-interval '1 second',
          due_at=now()-interval '1 second' WHERE id=%s
    """, claim.execution_id)


def due(dsn, claim):
    change(dsn, "UPDATE job_execution_logs SET due_at=now()-interval '1 second' WHERE id=%s",
           claim.execution_id)


def test_concurrent_idempotent_create_and_three_admission_limits(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=2, window=20)

    async def exercise():
        dbs = [AsyncDatabase(url, PROFILE, allow_local_plaintext=True) for _ in range(8)]
        qs = [GenerationQueue(db) for db in dbs]
        try:
            request = uuid4()
            ids = await asyncio.gather(*(submit(q, workspace, request) for q in qs))
            assert len(set(ids)) == 1
            with pytest.raises(QueueConflict):
                await submit(qs[0], workspace, request, "different")
            assert change(dsn, "SELECT count(*) FROM generation_jobs") == [(1,)]
            await asyncio.gather(*(submit(q, workspace) for q in qs))
            single_owner = await asyncio.gather(*(q.claim("pod-a") for q in qs))
            assert sum(c is not None for c in single_owner) == 1
            multiple_owners = await asyncio.gather(*(q.claim(f"pod-{i}") for i, q in enumerate(qs)))
            assert sum(c is not None for c in multiple_owners) == 1
            assert change(dsn, """
                SELECT count(*) FROM job_execution_logs
                 WHERE ai_slot_acquired_at IS NOT NULL AND ai_slot_released_at IS NULL
            """) == [(2,)]

            # After reservations terminate, the rolling history still limits new admissions.
            for c in [c for c in [*single_owner, *multiple_owners] if c]:
                await qs[0].submission_accepted(c, f"remote-{c.job_id}")
                due(dsn, c)
                polled = await qs[1].claim("another-pod")
                assert polled and polled.execution_id == c.execution_id
                await qs[1].provider_finished(
                    polled, provider_job_id=f"remote-{c.job_id}", outcome="failed",
                )
            change(dsn, "UPDATE job_runtime_config SET admission_limit=2")
            assert all(c is None for c in await asyncio.gather(*(q.claim("pod-a") for q in qs)))
            change(dsn, """
                UPDATE job_execution_logs SET ai_slot_acquired_at=now()-interval '61 seconds'
                 WHERE ai_slot_acquired_at IS NOT NULL
            """)
            next_window = await asyncio.gather(*(q.claim(f"new-pod-{i}") for i, q in enumerate(qs)))
            assert sum(c is not None for c in next_window) == 2
        finally:
            await asyncio.gather(*(db.dispose() for db in dbs))

    asyncio.run(exercise())


def test_ambiguous_submit_restart_never_resends_or_releases(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)

    async def exercise():
        first_db, restarted_db = (
            AsyncDatabase(url, PROFILE, allow_local_plaintext=True) for _ in range(2)
        )
        first, restarted = GenerationQueue(first_db), GenerationQueue(restarted_db)
        provider = ProviderStub()
        try:
            job = await submit(first, workspace)
            await submit(first, workspace)
            claim = await first.claim("expired-pod")
            assert claim and claim.state == "submitting" and claim.payload["prompt"]
            remote_id = provider.accepted(claim)  # Stub result is lost before authoritative ack.
            await first_db.dispose()
            expire(dsn, claim)
            next_ = await restarted.claim("replacement-pod")
            assert next_ and next_.state == "reconcile" and next_.fence > claim.fence
            assert next_.provider_request_id == claim.provider_request_id
            with pytest.raises(StaleClaim):
                await first.submission_accepted(claim, remote_id)
            with pytest.raises(QueueConflict):
                await restarted.retry(workspace_id=workspace, job_id=job, expected_attempt=1)
            await restarted.status_pending(next_)
            assert await restarted.claim("replacement-pod") is None
            state = inspect(dsn, next_)
            assert state[0] == "reconcile" and state[2] and state[3] is None
            change(dsn, "UPDATE job_runtime_config SET admission_limit=0")
            due(dsn, next_)
            recovered = await restarted.claim("replacement-pod")
            assert recovered and recovered.state == "reconcile"
            await restarted.status_pending(recovered, provider_job_id=remote_id)
            due(dsn, recovered)
            polled = await restarted.claim("replacement-pod")
            assert polled and polled.state == "running"
            with pytest.raises(QueueConflict, match="does not match"):
                await restarted.provider_finished(polled, provider_job_id="other", outcome="failed")
            await restarted.provider_finished(polled, provider_job_id=remote_id, outcome="failed")
            assert inspect(dsn, polled)[3] is not None
            assert provider.requests == [claim.provider_request_id]
            assert await restarted.claim("replacement-pod") is None  # Paused config still respected.
        finally:
            await first_db.dispose()
            await restarted_db.dispose()

    asyncio.run(exercise())


def test_authoritative_release_then_ready_is_fenced_and_atomic(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)

    async def exercise():
        db = AsyncDatabase(url, PROFILE, allow_local_plaintext=True)
        queue = GenerationQueue(db)
        try:
            job = await submit(queue, workspace)
            next_job = await submit(queue, workspace)
            submit_claim = await queue.claim("worker")
            assert submit_claim and submit_claim.job_id == job
            await queue.submission_accepted(submit_claim, "provider-job")
            assert inspect(dsn, submit_claim)[3] is None
            due(dsn, submit_claim)
            poll = await queue.claim("worker")
            assert poll
            await queue.provider_finished(poll, provider_job_id="provider-job", outcome="succeeded")
            s = inspect(dsn, poll)
            assert s[0] == "collecting" and s[3] == s[4] and s[3] is not None
            assert change(dsn, "SELECT count(*) FROM assets") == [(0,)]
            collector = await queue.claim("worker")
            assert collector and collector.state == "collecting"
            # While the collector has an active lease and has not written a byte, admit another AI.
            second = await queue.claim("worker")
            assert second and second.state == "submitting" and second.job_id == next_job
            stage = await queue.reserve_asset(
                collector, actor="member", name="generated result", bucket="test", format_="glb",
            )
            assert stage.model_key.endswith(f"/{stage.id}/model.glb")
            await queue.heartbeat(collector)
            expire(dsn, collector)
            takeover = await queue.claim("new-worker")
            assert takeover and takeover.state == "collecting" and takeover.fence > collector.fence
            assert stage == await queue.reserve_asset(
                takeover, actor="member", name="generated result", bucket="test", format_="glb",
            )
            with pytest.raises(StaleClaim):
                await queue.delivery_succeeded(collector, stage.id, Delivery(12, "a"*64, preview_keys(stage)))
            with pytest.raises(QueueConflict, match="Invalid generated delivery metadata"):
                await queue.delivery_succeeded(
                    takeover, stage.id, Delivery(12, "a"*64, {"front": "only-one.png"}),
                )
            assert change(dsn, "SELECT state FROM assets WHERE id=%s", stage.id) == [("staging",)]
            assert inspect(dsn, collector)[0] == "collecting"
            await queue.delivery_succeeded(takeover, stage.id, Delivery(12, "a"*64, preview_keys(stage)))
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("delivered",)]
            assert change(dsn, "SELECT state FROM assets WHERE id=%s", stage.id) == [("pending_review",)]
            with pytest.raises(StaleClaim):
                await queue.delivery_succeeded(takeover, stage.id, Delivery(12, "a"*64, preview_keys(stage)))
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_retry_preserves_job_id_and_old_attempt_cannot_finish(db_urls):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)

    async def exercise():
        dbs = [AsyncDatabase(url, PROFILE, allow_local_plaintext=True) for _ in range(2)]
        queue, other = (GenerationQueue(db) for db in dbs)
        try:
            jid = await submit(queue, workspace)
            claim = await queue.claim("worker")
            assert claim
            await queue.submission_accepted(claim, "attempt-one")
            due(dsn, claim)
            prior = await queue.claim("worker")
            assert prior
            await queue.provider_finished(prior, provider_job_id="attempt-one", outcome="failed")
            retries = await asyncio.gather(
                queue.retry(workspace_id=workspace, job_id=jid, expected_attempt=1),
                other.retry(workspace_id=workspace, job_id=jid, expected_attempt=1),
                return_exceptions=True,
            )
            assert sum(isinstance(r, QueueConflict) for r in retries) == 1 and 2 in retries
            next_ = await other.claim("second-worker")
            assert next_ and next_.job_id == jid and next_.attempt_no == 2
            assert next_.provider_request_id != prior.provider_request_id
            with pytest.raises(StaleClaim):
                await queue.provider_finished(prior, provider_job_id="attempt-one", outcome="succeeded")
            assert change(dsn, "SELECT current_attempt_no FROM generation_jobs WHERE id=%s", jid) == [(2,)]
            assert change(dsn, "SELECT count(*) FROM generation_jobs") == [(1,)]
        finally:
            await asyncio.gather(*(db.dispose() for db in dbs))

    asyncio.run(exercise())


def test_exhausted_delivery_retries_same_execution_without_upstream(db_urls):
    dsn, url, workspace = prepare(db_urls)
    change(dsn, "UPDATE job_runtime_config SET max_fetch_retries=1")

    async def exercise():
        db = AsyncDatabase(url, PROFILE, allow_local_plaintext=True)
        queue = GenerationQueue(db)
        try:
            jid = await submit(queue, workspace)
            c = await queue.claim("worker")
            assert c
            await queue.submission_accepted(c, "one")
            due(dsn, c)
            c = await queue.claim("worker")
            assert c
            await queue.provider_finished(c, provider_job_id="one", outcome="succeeded")
            for _ in range(2):
                c = await queue.claim("worker")
                assert c and c.state == "collecting"
                await queue.delivery_retry(c, retryable=True)
                due(dsn, c)
            assert await queue.claim("worker") is None
            assert inspect(dsn, c)[0] == "delivery_failed"
            assert await queue.retry(workspace_id=workspace, job_id=jid, expected_attempt=1) == 1
            again = await queue.claim("other-pod")
            assert again and again.state == "collecting" and again.execution_id == c.execution_id
            assert inspect(dsn, again)[3] is not None and inspect(dsn, again)[6] == 0
        finally:
            await db.dispose()

    asyncio.run(exercise())
