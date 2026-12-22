import asyncio
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from test_generation_queue_pg import change, prepare, submit
from test_generation_worker_pg import Collector, Provider, database

from workshop_api import generation_runtime as runtime
from workshop_api.generation_queue import GenerationQueue

pytest_plugins = ("test_postgresql_expand",)


def test_explicit_opt_in_and_sanitized_cli(monkeypatch, caplog):
    monkeypatch.setenv("WORKSHOP_WORKER_DSN", "private-dsn")
    monkeypatch.delenv("WORKSHOP_WORKER_ADAPTER_FACTORY", raising=False)
    assert runtime.cli([]) == 1
    assert "private-dsn" not in caplog.text
    assert runtime.cli(["unexpected"]) == 2


@pytest.mark.parametrize("age,expected", [(0, True), (19, True), (21, False), (-1, False)])
def test_readiness_freshness(tmp_path, age, expected):
    path = tmp_path / "ready"
    assert not runtime.ready(path, now=100)
    path.write_text(str(100 - age))
    assert runtime.ready(path, now=100) is expected


def test_monitor_withdraws_readiness_on_db_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "CHECK_INTERVAL", 0.02)
    path = tmp_path / "ready"
    path.write_text(str(time.monotonic()))

    async def check(_):
        raise RuntimeError("test DB unavailable")

    monkeypatch.setattr(runtime, "check_db", check)

    async def exercise():
        stop = asyncio.Event()
        monitor = asyncio.create_task(runtime.watch_readiness(None, stop, path))
        try:
            for _ in range(50):
                if not path.exists():
                    break
                await asyncio.sleep(0.01)
            assert not runtime.ready(path)
        finally:
            stop.set()
            await asyncio.wait_for(monitor, 1)

    asyncio.run(exercise())


def test_runtime_claim_and_graceful_stop_with_pg(db_urls, tmp_path):
    dsn, url, workspace = prepare(db_urls, worker=1, global_=1, window=10)
    path = tmp_path / "ready"
    closed = []

    async def exercise():
        db = database(url)
        stop = asyncio.Event()
        provider = Provider()

        @asynccontextmanager
        async def adapters():
            try:
                yield runtime.Adapters(provider, Collector())
            finally:
                closed.append(True)

        async with asyncio.TaskGroup() as group:
            runner = None
            try:
                queue = GenerationQueue(db)
                await submit(queue, workspace, uuid4())
                settings = runtime.Settings(url, "test-pod", "private-test", "unused:factory", None)
                runner = group.create_task(runtime.run(
                    settings, stop, database=db, adapters=adapters(), readiness_path=path,
                ))
                async with asyncio.timeout(5):
                    while not runtime.ready(path) or not provider.sent:
                        await asyncio.sleep(0.025)
                assert len(provider.sent) == 1
                assert not await runtime.check_db(db)
                change(dsn, """
                    UPDATE job_execution_logs
                    SET ai_slot_acquired_at = now() - interval '1 hour'
                    WHERE ai_slot_released_at IS NULL
                """)
                assert await runtime.check_db(db)
                assert await runtime.check_db(db)
            finally:
                stop.set()
                if runner is not None:
                    await runner
                await db.dispose()

    asyncio.run(exercise())
    assert closed == [True]
    assert not path.exists()
