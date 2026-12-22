"""Opt-in, metadata-only routes for normalized saved models."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, Field
from sqlalchemy import func, select, tuple_

from workshop_api.asset_overwrite import has_active_overwrite
from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import assets
from workshop_api.routes.generation_reads import ReadBody, _ok

a = assets.c
details = select(
    a.id, a.name, a.kind, a.source, a.format, a.size_bytes, a.preview_status,
    a.scale_xyz, a.created_at, a.updated_at,
)


class AssetCursor(ReadBody):
    updatedAt: AwareDatetime
    id: UUID


class AssetListBody(ReadBody):
    kind: Literal["single", "assembly"] | None = None
    search: Annotated[str, Field(max_length=160)] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 24
    cursor: AssetCursor | None = None


class AssetBody(ReadBody):
    assetId: UUID


def _present(row):
    return {
        "id": row.id, "modelName": row.name, "kind": row.kind, "source": row.source,
        "format": row.format, "sizeBytes": row.size_bytes, "previewStatus": row.preview_status,
        "scaleXYZ": row.scale_xyz, "createdAt": row.created_at, "updatedAt": row.updated_at,
    }


def saved_assets_router(
    db: AsyncDatabase,
    reader_scope: Callable[..., Awaitable[UUID]],
    editor_scope: Callable[..., Awaitable[tuple[UUID, str]]],
) -> APIRouter:
    """Use the common trusted identity adapters; never trust a supplied workspace UUID."""
    router = APIRouter(prefix="/api/assets/v1")

    def saved(scope):
        return a.workspace_id == scope, a.state == "saved"

    @router.post("/list")
    async def list_assets(body: AssetListBody, scope: UUID = Depends(reader_scope)):
        stmt = details.where(*saved(scope), a.deleted_at.is_(None))
        if body.kind is not None:
            stmt = stmt.where(a.kind == body.kind)
        if body.search and body.search.strip():
            stmt = stmt.where(a.name.icontains(body.search.strip(), autoescape=True))
        if body.cursor is not None:
            stmt = stmt.where(tuple_(a.updated_at, a.id) < (body.cursor.updatedAt, body.cursor.id))
        async with db.transaction() as session:
            rows = (await session.execute(
                stmt.order_by(a.updated_at.desc(), a.id.desc()).limit(body.limit + 1)
            )).all()
        cursor = None
        if len(rows) > body.limit:
            tail = rows[body.limit - 1]
            cursor = {"updatedAt": tail.updated_at, "id": tail.id}
        return _ok({"items": [_present(row) for row in rows[:body.limit]], "nextCursor": cursor})

    @router.post("/status")
    async def status(body: AssetBody, scope: UUID = Depends(reader_scope)):
        async with db.transaction() as session:
            row = (await session.execute(details.where(
                *saved(scope), a.id == body.assetId, a.deleted_at.is_(None),
            ))).one_or_none()
        if row is None:
            raise HTTPException(404, "Saved asset not found.")
        return _ok(_present(row))

    @router.post("/delete")
    async def delete(body: AssetBody, scope: tuple[UUID, str] = Depends(editor_scope)):
        workspace, _actor = scope
        async with db.transaction() as session:
            row = (await session.execute(select(a.id, a.deleted_at).where(
                *saved(workspace), a.id == body.assetId,
            ).with_for_update(of=assets))).one_or_none()
            if row is None:
                raise HTTPException(404, "Saved asset not found.")
            if row.deleted_at is None:
                if await has_active_overwrite(session, row.id):
                    raise HTTPException(409, "An overwrite must finish or be reconciled before deletion.")
                now = await session.scalar(select(func.clock_timestamp()))
                await session.execute(assets.update().where(
                    *saved(workspace), a.id == row.id,
                ).values(deleted_at=now, updated_at=now))
        return _ok({"assetId": body.assetId, "deleted": True})

    return router
