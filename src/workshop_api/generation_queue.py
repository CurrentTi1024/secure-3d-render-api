"""Normalized Phase 2 job repository. No provider, MinIO, renderer or HTTP I/O."""
import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import and_, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .db import AsyncDatabase
from .db_schema import assets
from .db_schema import generation_jobs as jobs
from .db_schema import job_execution_logs as attempts
from .db_schema import job_runtime_config as runtime
from .schemas import MAX_UPLOAD_BYTES

_PROVIDER_ID_LIMIT = 256
VIEWS = ("front", "back", "left", "right", "top", "bottom")
_SHA256 = re.compile("[a-f0-9]{64}")


class QueueConflict(Exception):
    """A repeated or incompatible request cannot change the canonical job."""


class StaleClaim(QueueConflict):
    """The execution lease no longer grants permission to write."""


@dataclass(frozen=True)
class Claim:
    execution_id: UUID
    workspace_id: UUID
    job_id: UUID
    attempt_no: int
    provider_request_id: UUID
    provider_job_id: str | None
    state: str
    owner: str
    fence: int
    heartbeat_seconds: int
    source_type: str
    created_by: str
    payload: dict = field(repr=False)


@dataclass(frozen=True)
class StagedAsset:
    id: UUID
    bucket: str
    model_key: str


@dataclass(frozen=True)
class Delivery:
    """Metadata of a model and six views already verified and stored by a caller."""
    size_bytes: int
    checksum: str
    preview_keys: dict[str, str]


def valid_delivery(workspace_id: UUID, asset_id: UUID, receipt: Delivery) -> bool:
    root = f"robotic_workshop/workspaces/{workspace_id}/assets/{asset_id}/previews"
    return (
        isinstance(receipt, Delivery) and type(receipt.size_bytes) is int
        and 0 < receipt.size_bytes <= MAX_UPLOAD_BYTES
        and isinstance(receipt.checksum, str) and _SHA256.fullmatch(receipt.checksum) is not None
        and isinstance(receipt.preview_keys, dict) and set(receipt.preview_keys) == set(VIEWS)
        and all(
            isinstance(receipt.preview_keys[view], str)
            and receipt.preview_keys[view] in (f"{root}/{view}.png", f"{root}/{view}.jpeg")
            for view in VIEWS
        )
    )


class GenerationQueue:
    def __init__(self, db: AsyncDatabase):
        self.db = db

    async def enqueue(
        self, *, workspace_id: UUID, actor: str, request_id: UUID, fingerprint: str,
        source_type: Literal["image_video", "text"], payload: dict,
    ) -> UUID:
        async with self.db.transaction() as session:
            now = await self._now(session)
            job = uuid4()
            added = await session.scalar(
                pg_insert(jobs).values(
                    id=job, workspace_id=workspace_id, created_by=actor,
                    client_request_id=request_id, request_fingerprint=fingerprint,
                    source_type=source_type, input_payload=payload, phase="queued",
                    current_attempt_no=1, created_at=now, updated_at=now,
                ).on_conflict_do_nothing(
                    index_elements=[jobs.c.workspace_id, jobs.c.created_by, jobs.c.client_request_id],
                ).returning(jobs.c.id),
            )
            if added is None:
                old = (await session.execute(select(
                    jobs.c.id, jobs.c.request_fingerprint,
                ).where(
                    jobs.c.workspace_id == workspace_id, jobs.c.created_by == actor,
                    jobs.c.client_request_id == request_id,
                ))).one()
                if old.request_fingerprint != fingerprint:
                    raise QueueConflict("Request ID is already associated with different input.")
                return old.id
            await session.execute(insert(attempts).values(
                id=uuid4(), job_id=job, workspace_id=workspace_id, attempt_no=1,
                provider_request_id=uuid4(), execution_state="waiting_admission", due_at=now,
            ))
            return job

    async def claim(self, owner: str) -> Claim | None:
        """Return one fenced step. Never issue a second submission for a stale submit lease."""
        if not isinstance(owner, str) or not owner.strip() or len(owner) > 128:
            raise ValueError("A stable, nonempty worker owner ID is required.")
        async with self.db.transaction() as session:
            config = await self._config(session)
            row = await self._next(session, ("collecting", "running", "reconcile", "submitting"))
            if row:
                state = "reconcile" if row.execution_state == "submitting" else row.execution_state
                return await self._lease(session, row, state, owner, config)
        # Independent transaction for admissions: never hold a nonadmission execution lock
        # while waiting for the serialized config lock. Read counts after taking the lock.
        async with self.db.transaction() as session:
            config = await self._config(session, lock=True)
            if config.admission_limit == 0:
                return None
            now = await self._now(session)
            active = and_(
                attempts.c.ai_slot_acquired_at.is_not(None), attempts.c.ai_slot_released_at.is_(None),
            )
            def count_where(*predicates):
                return select(func.count()).select_from(attempts).where(*predicates).scalar_subquery()

            counts = (await session.execute(select(
                count_where(active),
                count_where(active, attempts.c.ai_slot_owner == owner),
                count_where(
                    attempts.c.ai_slot_acquired_at >
                    now - timedelta(seconds=config.admission_window_seconds),
                ),
            ))).one()
            if (counts[0] >= config.worker_global_concurrency
                    or counts[1] >= config.worker_concurrency
                    or counts[2] >= config.admission_limit):
                return None
            row = await self._next(session, ("waiting_admission",))
            if row is None:
                return None
            return await self._lease(session, row, "submitting", owner, config, admission=True)

    async def abandon_before_dispatch(self, claim: Claim):
        """Only a stopping local runner that has not scheduled provider I/O may call this."""
        async with self.db.transaction() as session:
            row, now = await self._fenced(session, claim, "submitting")
            if row.provider_job_id is not None or row.ai_slot_released_at is not None:
                raise StaleClaim("Generation reservation is no longer unsent.")
            # No outbound call occurred. Restore this same attempt and refund the unsent
            # reservation in both running counts and the admission window. Replay is
            # impossible with the old fence; a later claim generates a newer fence.
            await self._park(
                session, row, "waiting_admission", now, 0,
                ai_slot_owner=None, ai_slot_acquired_at=None, started_at=None,
            )
            await self._change_job(session, row, now, "queued")

    async def heartbeat(self, claim: Claim):
        async with self.db.transaction() as session:
            config = await self._config(session)
            row, now = await self._fenced(session, claim)
            await self._change_attempt(
                session, row, lease_until=now + timedelta(seconds=config.lease_seconds),
            )

    async def submission_accepted(self, claim: Claim, provider_job_id: str):
        _check_remote_id(provider_job_id)
        async with self.db.transaction() as session:
            config = await self._config(session)
            row, now = await self._fenced(session, claim, "submitting")
            await self._park(session, row, "running", now, config.active_poll_seconds,
                             provider_job_id=provider_job_id)

    async def status_pending(self, claim: Claim, *, provider_job_id: str | None = None):
        """Record a nonterminal observation, or reconcile ambiguous submission without resend."""
        if provider_job_id is not None:
            _check_remote_id(provider_job_id)
        async with self.db.transaction() as session:
            config = await self._config(session)
            row, now = await self._fenced(session, claim, "submitting", "running", "reconcile")
            bound = self._bound_provider(row.provider_job_id, provider_job_id)
            state = "running" if bound is not None else "reconcile"
            await self._park(session, row, state, now, config.active_poll_seconds,
                             provider_job_id=bound)
            await self._change_job(session, row, now, "ai_running" if bound else "needs_reconcile")

    async def provider_finished(
        self, claim: Claim, *, provider_job_id: str, outcome: Literal["succeeded", "failed", "canceled"],
    ):
        """Use only with authoritative, verified upstream status; no model access here."""
        _check_remote_id(provider_job_id)
        if outcome not in {"succeeded", "failed", "canceled"}:
            raise ValueError("Invalid authoritative terminal outcome.")
        async with self.db.transaction() as session:
            row, now = await self._fenced(session, claim, "running", "reconcile")
            bound = self._bound_provider(row.provider_job_id, provider_job_id)
            state = "collecting" if outcome == "succeeded" else outcome
            extra = (
                {"due_at": now} if state == "collecting"
                else {"finished_at": now, "due_at": None}
            )
            await self._change_attempt(
                session, row, provider_job_id=bound, provider_finished_at=now,
                ai_slot_released_at=now, execution_state=state, lease_owner=None,
                lease_until=None, **extra,
            )
            await self._change_job(session, row, now, state)

    async def reserve_asset(
        self, claim: Claim, *, actor: str, name: str, bucket: str, format_: Literal["glb", "urdf"],
    ) -> StagedAsset:
        """Persist a stable identity and canonical object key before a caller collects files."""
        if format_ not in {"glb", "urdf"}:
            raise ValueError("Unsupported generated asset format.")
        async with self.db.transaction() as session:
            row, now = await self._fenced(session, claim, "collecting")
            staged = (await session.execute(select(
                assets.c.id, assets.c.format, assets.c.bucket, assets.c.model_key,
            ).where(assets.c.execution_id == row.id))).one_or_none()
            if staged is not None:
                if staged.format != format_ or staged.bucket != bucket:
                    raise QueueConflict("Reserved asset storage identity cannot change.")
                return StagedAsset(staged.id, staged.bucket, staged.model_key)
            asset = uuid4()
            filename = "model.glb" if format_ == "glb" else "robot.zip"
            key = f"robotic_workshop/workspaces/{row.workspace_id}/assets/{asset}/{filename}"
            await session.execute(insert(assets).values(
                id=asset, workspace_id=row.workspace_id, created_by=actor, source="ai", kind="single",
                state="staging", execution_id=row.id, name=name, bucket=bucket, format=format_,
                model_key=key,
                preview_status="absent", created_at=now, updated_at=now,
            ))
            return StagedAsset(asset, bucket, key)

    async def delivery_succeeded(self, claim: Claim, asset_id: UUID, delivery: Delivery):
        """Publish the complete result and its execution atomically, with a current fence."""
        async with self.db.transaction() as session:
            row, now = await self._fenced(session, claim, "collecting")
            if not valid_delivery(row.workspace_id, asset_id, delivery):
                raise QueueConflict("Invalid generated delivery metadata.")
            changed = await session.scalar(update(assets).where(
                assets.c.id == asset_id, assets.c.workspace_id == row.workspace_id,
                assets.c.execution_id == row.id, assets.c.state == "staging",
            ).values(
                state="pending_review", size_bytes=delivery.size_bytes, checksum=delivery.checksum,
                preview_keys=delivery.preview_keys, preview_status="ready", updated_at=now,
            ).returning(assets.c.id))
            if changed is None:
                raise QueueConflict("Delivery requires an existing staged asset for this attempt.")
            await self._change_attempt(
                session, row, execution_state="delivered", finished_at=now, due_at=None,
                lease_owner=None, lease_until=None,
            )
            await self._change_job(session, row, now, "delivered")

    async def delivery_retry(self, claim: Claim, *, retryable: bool):
        """The collector may retry the same files without re-admitting AI."""
        async with self.db.transaction() as session:
            config = await self._config(session)
            row, now = await self._fenced(session, claim, "collecting")
            retry = row.step_retry_count + 1
            if retryable and retry <= config.max_fetch_retries:
                delay = min(30 * (2 ** min(retry - 1, 4)), 300)
                await self._park(session, row, "collecting", now, delay, step_retry_count=retry)
            else:
                await self._change_attempt(
                    session, row, execution_state="delivery_failed", finished_at=now, due_at=None,
                    lease_owner=None, lease_until=None, error_code="delivery_failed",
                )
                await self._change_job(session, row, now, "delivery_failed")

    async def retry(
        self, *, workspace_id: UUID, job_id: UUID, expected_attempt: int,
    ):
        """One manual retry or recollect, on the same visible job; no network traffic."""
        async with self.db.transaction() as session:
            row = (await session.execute(select(attempts).where(
                attempts.c.workspace_id == workspace_id, attempts.c.job_id == job_id,
                attempts.c.attempt_no == expected_attempt,
            ).with_for_update())).mappings().one_or_none()
            if row is None:
                raise QueueConflict("Generation attempt is unavailable.")
            await self._require_current_job(session, row)
            now = await self._now(session)
            if row.execution_state == "delivery_failed":
                await self._change_attempt(
                    session, row, execution_state="collecting", finished_at=None, due_at=now,
                    step_retry_count=0, error_code=None,
                )
                await self._change_job(session, row, now, "collecting")
                return expected_attempt
            if (row.execution_state not in {"failed", "canceled"} or
                    (row.ai_slot_acquired_at is not None and row.ai_slot_released_at is None)):
                raise QueueConflict("Generation attempt is not eligible for retry.")
            next_attempt = expected_attempt + 1
            await session.execute(insert(attempts).values(
                id=uuid4(), job_id=job_id, workspace_id=workspace_id, attempt_no=next_attempt,
                provider_request_id=uuid4(), execution_state="waiting_admission", due_at=now,
            ))
            await self._change_job(
                session, row, now, "queued", current_attempt_no=next_attempt,
            )
            return next_attempt

    @staticmethod
    async def _now(session):
        return await session.scalar(select(func.clock_timestamp()))

    @staticmethod
    async def _config(session, *, lock=False):
        stmt = select(runtime).where(runtime.c.config_id == "generation")
        if lock:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).mappings().one()

    @staticmethod
    async def _next(session, states):
        return (await session.execute(select(attempts).where(
            attempts.c.execution_state.in_(states), attempts.c.due_at <= func.clock_timestamp(),
            (attempts.c.lease_until.is_(None) | (attempts.c.lease_until <= func.clock_timestamp())),
        ).order_by(attempts.c.due_at, attempts.c.id).limit(1).with_for_update(
            skip_locked=True,
        ))).mappings().one_or_none()

    async def _lease(self, session, row, state, owner, config, *, admission=False):
        job = await self._require_current_job(session, row)
        now = await self._now(session)
        fence = row.fence + 1
        extra = (
            {"ai_slot_owner": owner, "ai_slot_acquired_at": now, "started_at": now}
            if admission else {}
        )
        await self._change_attempt(
            session, row, execution_state=state, lease_owner=owner, fence=fence,
            lease_until=now + timedelta(seconds=config.lease_seconds), **extra,
        )
        if admission:
            await self._change_job(session, row, now, "ai_running")
        elif state == "reconcile" and row.execution_state == "submitting":
            await self._change_job(session, row, now, "needs_reconcile")
        return Claim(
            row.id, row.workspace_id, row.job_id, row.attempt_no, row.provider_request_id,
            row.provider_job_id, state, owner, fence, config.heartbeat_seconds,
            job.source_type, job.created_by, job.input_payload,
        )

    async def _fenced(self, session, claim, *expected):
        row = (await session.execute(select(attempts).where(
            attempts.c.id == claim.execution_id, attempts.c.workspace_id == claim.workspace_id,
            attempts.c.job_id == claim.job_id, attempts.c.attempt_no == claim.attempt_no,
        ).with_for_update())).mappings().one_or_none()
        if (row is None or row.fence != claim.fence or row.lease_owner != claim.owner
                or row.execution_state != claim.state or (expected and row.execution_state not in expected)):
            raise StaleClaim("Generation execution lease is stale.")
        await self._require_current_job(session, row)
        now = await self._now(session)
        if row.lease_until is None or row.lease_until <= now:
            raise StaleClaim("Generation execution lease has expired.")
        return row, now

    @staticmethod
    async def _require_current_job(session, row):
        current = (await session.execute(select(
            jobs.c.current_attempt_no, jobs.c.source_type, jobs.c.created_by, jobs.c.input_payload,
        ).where(
            jobs.c.id == row.job_id, jobs.c.workspace_id == row.workspace_id,
        ).with_for_update())).one_or_none()
        if current is None or current.current_attempt_no != row.attempt_no:
            raise StaleClaim("Generation attempt has been superseded.")
        return current

    @staticmethod
    async def _change_attempt(session, row, **changes):
        await session.execute(update(attempts).where(attempts.c.id == row.id).values(**changes))

    @staticmethod
    async def _change_job(session, row, now, phase, **changes):
        await session.execute(update(jobs).where(
            jobs.c.id == row.job_id, jobs.c.workspace_id == row.workspace_id,
        ).values(phase=phase, updated_at=now, **changes))

    async def _park(self, session, row, state, now, delay, **changes):
        await self._change_attempt(
            session, row, execution_state=state, lease_owner=None, lease_until=None,
            due_at=now + timedelta(seconds=delay), **changes,
        )

    @staticmethod
    def _bound_provider(current, received):
        if current is not None and received is not None and current != received:
            raise QueueConflict("Upstream task does not match the current execution.")
        return current if current is not None else received


def _check_remote_id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > _PROVIDER_ID_LIMIT:
        raise ValueError("Invalid upstream task identifier.")
