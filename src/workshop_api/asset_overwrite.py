"""Database-only reservation for a future conditional stable-key overwrite."""

import re
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from .db import AsyncDatabase
from .db_schema import asset_write_ops as operations
from .db_schema import assets

_DIGEST = re.compile(r"[a-f0-9]{64}")
_ETAG = re.compile(r'"[A-Za-z0-9._:-]{1,128}"')
ACTIVE_OVERWRITES = ("prepared", "writing", "needs_reconcile")


class AssetUnavailable(Exception):
    """The current saved asset is unavailable within this workspace."""


class OverwriteConflict(Exception):
    """The write request is stale or another operation holds the asset."""


@dataclass(frozen=True)
class Reservation:
    operation_id: UUID
    asset_id: UUID
    state: str


class AssetOverwrite:
    def __init__(self, db: AsyncDatabase):
        self.db = db

    async def prepare(
        self, *, workspace_id: UUID, asset_id: UUID, operation_id: UUID,
        actor_id: str, current_checksum: str, proposed_checksum: str, previous_etag: str,
    ) -> Reservation:
        """Caller supplies verified editor scope and ETag of the exact current private object.

        This method never claims/logs an upload, and a reservation is not permission
        to write without a trusted conditional object-store implementation.
        """
        if (not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 256
                or not all(isinstance(x, str) and _DIGEST.fullmatch(x)
                           for x in (current_checksum, proposed_checksum))
                or current_checksum == proposed_checksum
                or not isinstance(previous_etag, str) or not _ETAG.fullmatch(previous_etag)):
            raise ValueError("Invalid stable overwrite preconditions.")

        async with self.db.transaction() as session:
            a = assets.c
            op = operations.c
            row = (await session.execute(select(a.id, a.checksum, a.format, a.kind).where(
                a.id == asset_id, a.workspace_id == workspace_id, a.state == "saved",
                a.deleted_at.is_(None),
            ).with_for_update(of=assets))).one_or_none()
            if row is None:
                raise AssetUnavailable("Saved asset not found.")
            if row.kind != "single" or row.format != "glb" or row.checksum != current_checksum:
                raise OverwriteConflict("Asset is not eligible for this overwrite.")

            old = (await session.execute(select(
                op.id, op.state, op.requested_by, op.expected_checksum, op.previous_etag,
            ).where(op.id == operation_id, op.asset_id == asset_id))).one_or_none()
            if old is not None:
                if (old.requested_by != actor_id or old.expected_checksum != proposed_checksum
                        or old.previous_etag != previous_etag):
                    raise OverwriteConflict("Overwrite identifier is already in use.")
                return Reservation(old.id, asset_id, old.state)

            if await has_active_overwrite(session, asset_id):
                raise OverwriteConflict("An overwrite must finish or be reconciled first.")

            added = await session.scalar(insert(operations).values(
                id=operation_id, asset_id=asset_id, requested_by=actor_id, state="prepared",
                expected_checksum=proposed_checksum, previous_etag=previous_etag,
                created_at=func.clock_timestamp(),
            ).on_conflict_do_nothing().returning(op.id))
            if added is None:
                # Also covers ID reuse on another asset without disclosing that asset.
                raise OverwriteConflict("Overwrite identifier is already in use.")
            return Reservation(added, asset_id, "prepared")

    async def cancel_prepared(
        self, *, workspace_id: UUID, asset_id: UUID, operation_id: UUID, actor_id: str,
    ) -> Reservation:
        """Cancel only an untouched reservation. Never infer ambiguous I/O failed."""
        async with self.db.transaction() as session:
            a = assets.c
            op = operations.c
            row = await session.scalar(select(a.id).where(
                a.id == asset_id, a.workspace_id == workspace_id, a.state == "saved",
                a.deleted_at.is_(None),
            ).with_for_update(of=assets))
            if row is None:
                raise AssetUnavailable("Saved asset not found.")
            current = (await session.execute(select(op.id, op.state, op.staging_key).where(
                op.id == operation_id, op.asset_id == asset_id, op.requested_by == actor_id,
            ).with_for_update(of=operations))).one_or_none()
            if current is None:
                raise OverwriteConflict("Overwrite reservation is unavailable.")
            if current.state == "failed" and current.staging_key is None:
                return Reservation(operation_id, asset_id, "failed")
            if current.state != "prepared" or current.staging_key is not None:
                raise OverwriteConflict("Overwrite requires reconciliation before release.")
            await session.execute(operations.update().where(op.id == current.id).values(
                state="failed", finished_at=func.clock_timestamp(),
            ))
            return Reservation(operation_id, asset_id, "failed")


async def has_active_overwrite(session, asset_id: UUID) -> bool:
    """Caller must hold the asset row lock before checking."""
    op = operations.c
    return await session.scalar(select(op.id).where(
        op.asset_id == asset_id, op.state.in_(ACTIVE_OVERWRITES),
    ).limit(1)) is not None
