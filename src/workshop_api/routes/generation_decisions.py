"""Opt-in write route; the main app deliberately does not mount it."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, FiniteFloat

from workshop_api.db import AsyncDatabase
from workshop_api.generation_review import GenerationReview, ResultConflict, ResultUnavailable
from workshop_api.routes.generation_reads import ReadBody, _ok

Factor = Annotated[FiniteFloat, Field(strict=True, ge=0.000001, le=1000000)]


class DecisionBody(ReadBody):
    jobId: UUID
    expectedAttempt: Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
    action: Literal["save", "discard"]
    scaleXYZ: tuple[Factor, Factor, Factor] | None = None


def generation_review_router(
    db: AsyncDatabase, editor_scope: Callable[..., Awaitable[tuple[UUID, str]]],
) -> APIRouter:
    """Caller must supply the shared, trusted editor-workspace dependency."""
    router = APIRouter(prefix="/api/generation/v1")
    review = GenerationReview(db)

    @router.post("/decision")
    async def decision(body: DecisionBody, scope: tuple[UUID, str] = Depends(editor_scope)):
        workspace_id, _actor = scope
        try:
            receipt = await review.decide(
                workspace_id=workspace_id, job_id=body.jobId, expected_attempt=body.expectedAttempt,
                action=body.action, scale_xyz=body.scaleXYZ,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except ResultUnavailable as exc:
            raise HTTPException(404, str(exc)) from None
        except ResultConflict as exc:
            raise HTTPException(409, str(exc)) from None
        return _ok({
            "assetId": receipt.asset_id, "assetState": receipt.state,
            "scaleXYZ": receipt.scale_xyz,
        })

    return router
