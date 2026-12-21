"""Transport-neutral runner for normalized queued work; no executable or production wiring."""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Literal, Protocol, TypeVar
from uuid import UUID

from .generation_queue import (
    Claim,
    Delivery,
    GenerationQueue,
    QueueConflict,
    StagedAsset,
    StaleClaim,
)

log = logging.getLogger(__name__)
T = TypeVar("T")
_VIEWS = ("front", "back", "left", "right", "top", "bottom")


@dataclass(frozen=True)
class Accepted:
    provider_request_id: UUID
    provider_job_id: str


@dataclass(frozen=True)
class Pending:
    provider_request_id: UUID
    provider_job_id: str


class TerminalOutcome(Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


@dataclass(frozen=True)
class VerifiedTerminal:
    """Only a trusted adapter that verified source, identity and terminal status may construct this."""
    provider_request_id: UUID
    provider_job_id: str
    outcome: TerminalOutcome


@dataclass(frozen=True)
class Unconfirmed:
    """Includes any unproven 'not accepted' response, even when no upstream job ID exists."""


class ProviderAdapter(Protocol):
    """One attempt per logical send; never transparently replay timed-out submissions."""

    async def submit(self, claim: Claim) -> Accepted | Unconfirmed: ...
    async def observe(self, claim: Claim) -> Pending | VerifiedTerminal | Unconfirmed: ...


@dataclass(frozen=True)
class DeliveryPlan:
    name: str
    format: Literal["glb", "urdf"]


class InvalidDelivery(Exception):
    """The adapter positively validated an unrecoverably invalid collection result."""


class DeliveryAdapter(Protocol):
    async def inspect(self, claim: Claim) -> DeliveryPlan: ...

    async def collect(self, claim: Claim, asset: StagedAsset) -> Delivery:
        """Verify actual bytes and create objects conditionally under this exact reserved key."""
        ...


@dataclass(frozen=True)
class WorkerLimits:
    slots: int = 2
    idle_seconds: float = 1
    provider_seconds: float = 20
    delivery_seconds: float = 120
    shutdown_seconds: float = 20

    def __post_init__(self):
        if not (1 <= self.slots <= 16 and 0 < self.idle_seconds <= 10
                and 0 < self.provider_seconds <= 120 and 0 < self.delivery_seconds <= 600
                and 0 <= self.shutdown_seconds <= 120):
            raise ValueError("Invalid local generation worker limits.")


class GenerationWorker:
    def __init__(
        self, queue: GenerationQueue, provider: ProviderAdapter, delivery: DeliveryAdapter, *,
        owner: str, bucket: str, limits: WorkerLimits = WorkerLimits(),
    ):
        if not owner.strip() or len(owner) > 128 or not bucket.strip():
            raise ValueError("A stable owner identity and private asset bucket are required.")
        self.queue, self.provider, self.delivery = queue, provider, delivery
        self.owner, self.bucket, self.limits = owner, bucket, limits
        self._local_slots = asyncio.Semaphore(limits.slots)
        self._running = False

    async def serve(self, stop: asyncio.Event):
        """Stop acquiring new work, allow in-flight steps to drain, then cancel local I/O."""
        if self._running:
            raise RuntimeError("This generation worker is already running.")
        self._running = True
        tasks = [asyncio.create_task(self._loop(stop)) for _ in range(self.limits.slots)]
        try:
            await stop.wait()
            await asyncio.wait(tasks, timeout=self.limits.shutdown_seconds)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._running = False

    async def _loop(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                handled = await self.step_once(stop)
            except Exception:
                # No raw credentials, user input, transport error text, or object URLs in logs.
                log.warning("Generation queue step stopped; durable state retained.")
                handled = False
            if not handled:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.limits.idle_seconds)
                except TimeoutError:
                    pass

    async def step_once(self, stop: asyncio.Event | None = None) -> bool:
        """Run at most one short step; SQL sessions never span adapter I/O."""
        async with self._local_slots:
            if stop is not None and stop.is_set():
                return False
            claim = await self.queue.claim(self.owner)
            if claim is None:
                return False
            if stop is not None and stop.is_set():
                # A claim may commit while SIGTERM is delivered. Do not send after local stop.
                # Lease expiry permits takeover; a submitting phase reconciles, never resends.
                return True
            try:
                await self.queue.heartbeat(claim)
                if stop is not None and stop.is_set():
                    return True
                await self._while_lease_held(claim)
            except StaleClaim:
                log.info("Generation lease superseded; stale work discarded.")
            return True

    async def _while_lease_held(self, claim: Claim):
        abandoned = asyncio.Event()
        execute = asyncio.create_task(self._execute(claim, abandoned))
        heartbeat = asyncio.create_task(self._heartbeat(claim))
        try:
            done, _ = await asyncio.wait((execute, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if execute in done:
                await execute
            else:
                await heartbeat
        finally:
            abandoned.set()
            for task in (execute, heartbeat):
                if not task.done():
                    task.cancel()
            await asyncio.gather(execute, heartbeat, return_exceptions=True)

    async def _heartbeat(self, claim: Claim):
        while True:
            await asyncio.sleep(claim.heartbeat_seconds)
            await self.queue.heartbeat(claim)

    async def _execute(self, claim: Claim, abandoned: asyncio.Event):
        if claim.state == "submitting":
            reply = await self._provider_call(lambda: self.provider.submit(claim))
            _require_active(abandoned)
            if (isinstance(reply, Accepted) and reply.provider_request_id == claim.provider_request_id
                    and _valid_remote_id(reply.provider_job_id)):
                await self.queue.submission_accepted(claim, reply.provider_job_id)
            else:
                await self.queue.status_pending(claim)
        elif claim.state in {"running", "reconcile"}:
            reply = await self._provider_call(lambda: self.provider.observe(claim))
            _require_active(abandoned)
            if (isinstance(reply, VerifiedTerminal)
                    and isinstance(reply.outcome, TerminalOutcome)
                    and reply.provider_request_id == claim.provider_request_id
                    and _matching_remote_id(claim, reply.provider_job_id)):
                await self.queue.provider_finished(
                    claim, provider_job_id=reply.provider_job_id, outcome=reply.outcome.value,
                )
            elif (isinstance(reply, Pending) and reply.provider_request_id == claim.provider_request_id
                  and _matching_remote_id(claim, reply.provider_job_id)):
                await self.queue.status_pending(claim, provider_job_id=reply.provider_job_id)
            else:
                await self.queue.status_pending(claim)
        elif claim.state == "collecting":
            await self._collect(claim, abandoned)
        else:
            raise QueueConflict("Unexpected claimed generation execution state.")

    async def _provider_call(self, operation: Callable[[], Awaitable[T]]) -> T | None:
        try:
            return await _timed(self.limits.provider_seconds, operation)
        except Exception:
            log.warning("Generation provider call unconfirmed; submission will not be replayed.")
            return None

    async def _collect(self, claim: Claim, abandoned: asyncio.Event):
        try:
            plan = await _timed(self.limits.delivery_seconds, lambda: self.delivery.inspect(claim))
        except InvalidDelivery:
            _require_active(abandoned)
            await self.queue.delivery_retry(claim, retryable=False)
            return
        except Exception:
            log.warning("Generation delivery inspection needs retry.")
            _require_active(abandoned)
            await self.queue.delivery_retry(claim, retryable=True)
            return
        _require_active(abandoned)
        if not (isinstance(plan, DeliveryPlan) and plan.format in {"glb", "urdf"}
                and isinstance(plan.name, str) and plan.name.strip() and len(plan.name) <= 240):
            await self.queue.delivery_retry(claim, retryable=False)
            return

        # Separate SQL lease fence before storage I/O. Reservations survive collector restarts.
        asset = await self.queue.reserve_asset(
            claim, actor=claim.created_by, name=plan.name, bucket=self.bucket, format_=plan.format,
        )
        try:
            receipt = await _timed(
                self.limits.delivery_seconds, lambda: self.delivery.collect(claim, asset),
            )
        except InvalidDelivery:
            _require_active(abandoned)
            await self.queue.delivery_retry(claim, retryable=False)
            return
        except Exception:
            log.warning("Generation delivery needs retry.")
            _require_active(abandoned)
            await self.queue.delivery_retry(claim, retryable=True)
            return
        _require_active(abandoned)
        if not _valid_receipt(asset, receipt):
            await self.queue.delivery_retry(claim, retryable=False)
            return
        # No external data or stored URL goes through this transition; only verified object metadata.
        await self.queue.delivery_succeeded(claim, asset.id, receipt)


async def _timed(seconds: float, operation: Callable[[], Awaitable[T]]) -> T:
    async with asyncio.timeout(seconds) as deadline:
        result = await operation()
    if deadline.expired():
        # Do not trust an adapter result returned only after swallowing its deadline cancellation.
        raise TimeoutError
    return result


def _require_active(abandoned: asyncio.Event):
    if abandoned.is_set():
        raise StaleClaim("The local runner abandoned this lease.")


def _valid_remote_id(value):
    return isinstance(value, str) and value.strip() and len(value) <= 256


def _matching_remote_id(claim, received):
    return _valid_remote_id(received) and claim.provider_job_id in (None, received)


def _valid_receipt(asset, receipt):
    if not (isinstance(receipt, Delivery) and type(receipt.size_bytes) is int
            and receipt.size_bytes > 0 and isinstance(receipt.checksum, str)
            and receipt.checksum.strip() and len(receipt.checksum) <= 256
            and isinstance(receipt.preview_keys, dict) and set(receipt.preview_keys) == set(_VIEWS)):
        return False
    base = asset.model_key.rsplit("/", 1)[0]
    return all(
        receipt.preview_keys[view] in {
            f"{base}/previews/{view}.{extension}" for extension in ("png", "jpg", "jpeg")
        } if isinstance(receipt.preview_keys[view], str) else False
        for view in _VIEWS
    )
