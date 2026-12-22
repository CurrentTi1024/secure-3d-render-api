"""Team-scoped review of a current, delivered generation result."""

from dataclasses import dataclass
from math import isfinite
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, func, select, update

from .db import AsyncDatabase
from .db_schema import assets
from .db_schema import generation_jobs as jobs
from .db_schema import job_execution_logs as executions


class ResultUnavailable(Exception):
    """No current delivered result in this workspace."""


class ResultConflict(Exception):
    """A result was already reviewed, or doesn't accept the requested change."""


@dataclass(frozen=True)
class ReviewReceipt:
    asset_id: UUID
    state: Literal["saved", "discarded"]
    scale_xyz: tuple[float, float, float]


class GenerationReview:
    def __init__(self, db: AsyncDatabase):
        self.db = db

    async def decide(
        self, *, workspace_id: UUID, job_id: UUID, expected_attempt: int,
        action: Literal["save", "discard"],
        scale_xyz: tuple[float, float, float] | None = None,
    ) -> ReviewReceipt:
        """The caller must resolve entitlement before supplying the workspace UUID."""
        if type(expected_attempt) is not int or not 1 <= expected_attempt <= 2**31 - 1:
            raise ValueError("A valid expected attempt is required.")
        if action not in ("save", "discard") or (action == "discard" and scale_xyz is not None):
            raise ValueError("Invalid generation review decision.")
        scale = _validated_scale(scale_xyz)
        state = "saved" if action == "save" else "discarded"

        async with self.db.transaction() as session:
            # A delivered attempt is terminal. Lock only the mutable asset so the second
            # transaction observes and checks the first decision before touching anything.
            row = (await session.execute(
                select(assets.c.id, assets.c.state, assets.c.scale_xyz, assets.c.format)
                .select_from(assets.join(executions, and_(
                    assets.c.execution_id == executions.c.id,
                    assets.c.workspace_id == executions.c.workspace_id,
                )).join(jobs, and_(
                    executions.c.job_id == jobs.c.id,
                    executions.c.workspace_id == jobs.c.workspace_id,
                    executions.c.attempt_no == jobs.c.current_attempt_no,
                )))
                .where(
                    jobs.c.workspace_id == workspace_id, jobs.c.id == job_id,
                    jobs.c.phase == "delivered", executions.c.execution_state == "delivered",
                    jobs.c.current_attempt_no == expected_attempt, assets.c.source == "ai",
                    assets.c.deleted_at.is_(None),
                )
                .with_for_update(of=assets)
            )).one_or_none()
            if row is None:
                raise ResultUnavailable("The current generation result is unavailable.")
            if scale != (1.0, 1.0, 1.0) and row.format != "glb":
                raise ResultConflict("This result does not support dimensional calibration.")
            if row.state == "pending_review":
                values = {"state": state, "updated_at": func.clock_timestamp()}
                if state == "saved":
                    values["scale_xyz"] = list(scale)
                    if len(set(scale)) > 1:
                        # Original six result images are retained; nonuniform scale changes
                        # proportions, so they cannot represent the saved calibrated model.
                        values["preview_status"] = "stale"
                await session.execute(update(assets).where(
                    assets.c.id == row.id, assets.c.workspace_id == workspace_id,
                ).values(**values))
            elif row.state != state or tuple(row.scale_xyz) != scale:
                raise ResultConflict("This generation result has already been reviewed.")
            return ReviewReceipt(row.id, state, scale)


def _validated_scale(value):
    if value is None:
        return (1.0, 1.0, 1.0)
    if not isinstance(value, (tuple, list)) or len(value) != 3 or any(
        type(x) not in (int, float) or not 0.000001 <= x <= 1000000 or not isfinite(x)
        for x in value
    ):
        raise ValueError("Provide three positive finite scale factors between 0.000001 and 1000000.")
    return tuple(map(float, value))
