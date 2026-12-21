"""Phase 2 file-to-database test with real local PG and conditional storage stub."""
import asyncio
import io

import pytest
from test_generated_delivery import AtomicMemoryStore, glb, view_streams
from test_generation_queue_pg import change, due, submit
from test_generation_queue_pg import prepare as database_setup
from test_generation_worker_pg import Provider, database, worker

from workshop_api.generated_delivery import prepare, publish_prepared
from workshop_api.generation_queue import GenerationQueue
from workshop_api.generation_worker import DeliveryPlan, TerminalOutcome, VerifiedTerminal

pytest_plugins = ("test_postgresql_expand",)


@pytest.mark.parametrize("changed_result", [False, True])
def test_worker_real_files_storage_replay_and_visibility(db_urls, changed_result):
    dsn, url, workspace = database_setup(db_urls)

    class Collector:
        color = "red"

        def __init__(self):
            self.storage = AtomicMemoryStore()
            self.storage.fail_once_on = "previews/back.jpeg"
            self.seen_assets = []

        async def inspect(self, claim):
            return DeliveryPlan("synthetic robot", "glb")

        async def collect(self, claim, asset):
            self.seen_assets.append(asset)
            verified = prepare("glb", io.BytesIO(glb()), view_streams(color=self.color))
            return await publish_prepared(self.storage, asset, verified)

    async def exercise():
        db = database(url)
        queue, provider, collector = GenerationQueue(db), Provider(), Collector()
        engine = worker(queue, provider, collector)
        try:
            job = await submit(queue, workspace)
            assert await engine.step_once()
            sent = provider.sent[0]
            provider.observation = VerifiedTerminal(
                sent.provider_request_id, "stub-task", TerminalOutcome.SUCCEEDED,
            )
            due(dsn, sent)
            assert await engine.step_once()
            assert await engine.step_once()  # Storage interrupted before back preview.
            assert change(dsn, "SELECT state FROM assets") == [("staging",)]
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("collecting",)]
            original_objects = collector.storage.objects.copy()
            assert len(original_objects) == 3

            if changed_result:
                collector.color = "blue"
            due(dsn, sent)
            assert await engine.step_once()
            assert collector.seen_assets[0] == collector.seen_assets[1]
            assert len(provider.sent) == 1
            if changed_result:
                assert change(dsn, "SELECT state FROM assets") == [("staging",)]
                assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("delivery_failed",)]
                assert collector.storage.objects == original_objects
            else:
                state, checksum, keys = change(dsn, "SELECT state,checksum,preview_keys FROM assets")[0]
                assert state == "pending_review" and checksum and len(keys) == 6
                assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("delivered",)]
                assert len(collector.storage.writes) == len(set(collector.storage.writes)) == 8
                assert all(collector.storage.objects[key] == content for key, content in original_objects.items())
        finally:
            await db.dispose()

    asyncio.run(exercise())
