"""Opt-in generation process. No production provider is bundled."""
import asyncio
import logging
import os
import signal
import sys
import time
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path

from sqlalchemy import func, select

from .db import WORKER_PROFILE, AsyncDatabase
from .db_schema import job_execution_logs, job_runtime_config
from .generation_queue import GenerationQueue
from .generation_worker import DeliveryAdapter, GenerationWorker, ProviderAdapter

log = logging.getLogger(__name__)
READINESS = Path("/tmp/workshop-generation-ready")
PROBE_AGE = 20
CHECK_INTERVAL = 5


@dataclass(frozen=True)
class Adapters:
    provider: ProviderAdapter
    delivery: DeliveryAdapter


@dataclass(frozen=True)
class Settings:
    dsn: str
    owner: str
    bucket: str
    factory: str
    ca_file: str | None

    @classmethod
    def read(cls, env: Mapping[str, str]):
        required = ("WORKSHOP_WORKER_DSN", "WORKSHOP_WORKER_OWNER",
                    "WORKSHOP_WORKER_BUCKET", "WORKSHOP_WORKER_ADAPTER_FACTORY")
        values = [env.get(key, "").strip() for key in required]
        if not all(values):
            raise ValueError("Explicit worker DB, identity, bucket and adapter factory required.")
        module, separator, name = values[3].partition(":")
        if not (separator and all(part.isidentifier() for part in module.split("."))
                and name.isidentifier()):
            raise ValueError("Adapter factory must be a module:callable reference.")
        return cls(*values, env.get("WORKSHOP_WORKER_PG_CA") or None)


def load_factory(reference: str):
    module, _, name = reference.partition(":")
    factory = getattr(import_module(module), name)
    if not callable(factory):
        raise ValueError("Adapter factory is not callable.")
    return factory


async def check_db(db: AsyncDatabase) -> bool:
    await db.check_schema()
    async with db.transaction() as session:
        threshold = await session.scalar(select(job_runtime_config.c.provider_age_alert_seconds).where(
            job_runtime_config.c.config_id == "generation",
        ))
        if threshold is None:
            raise RuntimeError("Generation runtime configuration is missing.")
        log_table = job_execution_logs.c
        overdue = select(job_execution_logs.c.id).where(
            log_table.ai_slot_acquired_at.is_not(None),
            log_table.ai_slot_released_at.is_(None),
            log_table.ai_slot_acquired_at < func.now() - func.make_interval(0, 0, 0, 0, 0, 0, threshold),
        ).exists()
        return bool(await session.scalar(select(overdue)))


def ready(path: Path, *, now: float | None = None) -> bool:
    try:
        age = (time.monotonic() if now is None else now) - float(path.read_text())
        return 0 <= age <= PROBE_AGE
    except (OSError, ValueError):
        return False


async def watch_readiness(db: AsyncDatabase, stop: asyncio.Event, path: Path):
    tmp = path.with_suffix(".tmp")
    alerted = False
    try:
        while not stop.is_set():
            try:
                overdue = await asyncio.wait_for(check_db(db), timeout=CHECK_INTERVAL)
            except Exception:
                path.unlink(missing_ok=True)
            else:
                if overdue and not alerted:
                    log.warning("An upstream AI reservation is overdue; capacity is retained.")
                alerted = overdue
                if not stop.is_set():
                    tmp.write_text(str(time.monotonic()))
                    tmp.replace(path)
            try:
                await asyncio.wait_for(stop.wait(), timeout=CHECK_INTERVAL)
            except TimeoutError:
                pass
    finally:
        tmp.unlink(missing_ok=True)
        path.unlink(missing_ok=True)


async def run(
    settings: Settings, stop: asyncio.Event, *,
    database: AsyncDatabase, adapters: AbstractAsyncContextManager[Adapters],
    readiness_path: Path = READINESS,
):
    readiness_path.unlink(missing_ok=True)
    await check_db(database)
    if stop.is_set():
        return
    async with adapters as wired:
        if not isinstance(wired, Adapters):
            raise ValueError("Factory must yield generation adapters.")
        worker = GenerationWorker(
            GenerationQueue(database), wired.provider, wired.delivery,
            owner=settings.owner, bucket=settings.bucket,
        )
        if stop.is_set():
            return
        tasks = (
            asyncio.create_task(worker.serve(stop)),
            asyncio.create_task(watch_readiness(database, stop, readiness_path)),
        )
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if not stop.is_set():
                raise RuntimeError("Generation worker or monitor exited unexpectedly.")
        finally:
            stop.set()
            readiness_path.unlink(missing_ok=True)
            results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result


async def main(settings: Settings):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGTERM, signal.SIGINT)
    for signum in signals:
        loop.add_signal_handler(signum, stop.set)
    try:
        factory = load_factory(settings.factory)
        db = AsyncDatabase(settings.dsn, WORKER_PROFILE, ca_file=settings.ca_file)
        try:
            await run(settings, stop, database=db, adapters=factory(settings))
        finally:
            await db.dispose()
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)


def cli(args: list[str]) -> int:
    if args == ["--readiness"]:
        return 0 if ready(READINESS) else 1
    if args:
        return 2
    try:
        asyncio.run(main(Settings.read(os.environ)))
    except Exception:
        log.error("Generation worker stopped; check deployment configuration and dependencies.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
