"""Opt-in read routes for the staged generation queue; no implicit authentication."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select, tuple_

from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import assets, generation_jobs, job_execution_logs, team_workspaces

Source = Literal["image_video", "text"]
Phase = Literal[
    "queued", "ai_running", "needs_reconcile", "collecting", "delivered",
    "delivery_failed", "failed", "canceled",
]


@dataclass(frozen=True)
class VerifiedReader:
    """Must be returned by the trusted identity adapter, never parsed from request fields."""

    event_id: str
    default_team_id: str | None
    member_team_ids: frozenset[str]
    event_admin: bool = False


class ReadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Cursor(ReadBody):
    createdAt: AwareDatetime
    id: UUID


class ListBody(ReadBody):
    sourceType: Source | None = None
    phase: Phase | None = None
    search: Annotated[str, Field(max_length=160)] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 24
    cursor: Cursor | None = None


class StatusBody(ReadBody):
    jobId: UUID


j, e, a, w = generation_jobs.c, job_execution_logs.c, assets.c, team_workspaces.c
name = func.coalesce(a.name, j.input_payload["modelName"].astext, j.input_payload["name"].astext)
jobs_with_result = generation_jobs.join(
    job_execution_logs,
    and_(j.id == e.job_id, j.workspace_id == e.workspace_id, j.current_attempt_no == e.attempt_no),
).outerjoin(
    assets,
    and_(a.execution_id == e.id, a.workspace_id == j.workspace_id,
         a.deleted_at.is_(None), a.state != "staging"),
)
view = select(j.id, j.source_type, j.phase, name.label("model_name"), j.created_at,
              j.updated_at, j.current_attempt_no, a.id.label("asset_id"), a.state.label("asset_state")
              ).select_from(jobs_with_result)


def _job(row):
    return dict(id=row.id, sourceType=row.source_type, phase=row.phase, modelName=row.model_name,
                createdAt=row.created_at, updatedAt=row.updated_at,
                assetId=row.asset_id, assetState=row.asset_state, attemptNo=row.current_attempt_no)


def _ok(data):
    return JSONResponse(jsonable_encoder({"code": 0, "message": "Success", "data": data}))


def generation_read_workspace(
    db: AsyncDatabase, verified_identity: Callable[..., Awaitable[VerifiedReader | None]]
):
    async def workspace(
        identity: VerifiedReader | None = Depends(verified_identity),
        team_id: str | None = Query(None, alias="teamId", min_length=1, max_length=128),
    ) -> UUID:
        if not isinstance(identity, VerifiedReader) or not identity.event_id:
            raise HTTPException(401, "Authentication required.")
        team = identity.default_team_id if team_id is None else team_id
        if not team or (team not in identity.member_team_ids and not (
            team_id is not None and identity.event_admin
        )):
            raise HTTPException(403, "Team access is not permitted.")
        async with db.transaction() as conn:
            result = await conn.scalar(select(w.id).where(
                w.event_id == identity.event_id, w.official_team_id == team))
        if result is None:
            raise HTTPException(404, "Team workspace not found.")
        return result

    return workspace


def generation_read_router(
    db: AsyncDatabase, verified_identity: Callable[..., Awaitable[VerifiedReader | None]]
) -> APIRouter:
    router = APIRouter(prefix="/api/generation/v1")
    workspace = generation_read_workspace(db, verified_identity)

    @router.post("/list")
    async def list_jobs(body: ListBody, scope: UUID = Depends(workspace)):
        stmt = view.where(j.workspace_id == scope)
        if body.sourceType is not None:
            stmt = stmt.where(j.source_type == body.sourceType)
        if body.phase is not None:
            stmt = stmt.where(j.phase == body.phase)
        if body.search and body.search.strip():
            stmt = stmt.where(name.icontains(body.search.strip(), autoescape=True))
        if body.cursor is not None:
            stmt = stmt.where(tuple_(j.created_at, j.id) < (body.cursor.createdAt, body.cursor.id))
        async with db.transaction() as conn:
            rows = (await conn.execute(
                stmt.order_by(j.created_at.desc(), j.id.desc()).limit(body.limit + 1)
            )).all()
        cursor = None
        if len(rows) > body.limit:
            last = rows[body.limit - 1]
            cursor = {"createdAt": last.created_at, "id": last.id}
        return _ok({"items": [_job(row) for row in rows[:body.limit]], "nextCursor": cursor})

    @router.post("/status")
    async def status(body: StatusBody, scope: UUID = Depends(workspace)):
        async with db.transaction() as conn:
            row = (await conn.execute(
                view.where(j.workspace_id == scope, j.id == body.jobId)
            )).one_or_none()
        if row is None:
            raise HTTPException(404, "Generation job not found.")
        return _ok(_job(row))

    @router.post("/summary")
    async def summary(body: ReadBody, scope: UUID = Depends(workspace)):
        pending = select(func.count()).select_from(assets).where(
            a.workspace_id == scope, a.state == "pending_review", a.deleted_at.is_(None)
        ).scalar_subquery()
        active = select(func.count()).select_from(generation_jobs).where(
            j.workspace_id == scope,
            j.phase.in_(("queued", "ai_running", "needs_reconcile", "collecting")),
        ).scalar_subquery()
        async with db.transaction() as conn:
            row = (await conn.execute(select(pending, active))).one()
        return _ok({"pendingReview": row[0], "active": row[1]})

    return router
