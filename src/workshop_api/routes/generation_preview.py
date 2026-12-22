"""Opt-in binary image endpoint; caller supplies verified workspace dependency."""
from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from workshop_api.atomic_s3 import StorageIncompatible, StorageRetry
from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import assets
from workshop_api.generated_preview import PreviewMissing, PreviewReader, View


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assetId: UUID
    view: View


def generation_preview_router(
    db: AsyncDatabase, workspace: Callable[..., Awaitable[UUID]], reader: PreviewReader,
) -> APIRouter:
    router = APIRouter(prefix="/api/generation/v1")

    async def coordinates(scope: UUID, asset: UUID, view: View) -> tuple[str, str]:
        a = assets.c
        async with db.transaction() as session:
            row = (await session.execute(select(a.bucket, a.preview_keys[view].astext).where(
                a.workspace_id == scope, a.id == asset, a.deleted_at.is_(None),
                a.state.in_(("pending_review", "saved")), a.preview_status == "ready",
            ))).one_or_none()
        prefix = f"robotic_workshop/workspaces/{scope}/assets/{asset}/previews/{view}"
        if row is None or row[1] not in {f"{prefix}.png", f"{prefix}.jpeg"}:
            raise HTTPException(404, "Generation preview not found.")
        return (row[0], row[1])

    @router.post(
        "/preview", response_class=Response,
        responses={200: {"content": {"image/png": {}, "image/jpeg": {}}}},
    )
    async def get_preview(body: PreviewRequest, scope: UUID = Depends(workspace)):
        selected = await coordinates(scope, body.assetId, body.view)
        try:
            payload, media = await reader.read(bucket=selected[0], key=selected[1])
        except PreviewMissing:
            raise HTTPException(404, "Generation preview not found.") from None
        except StorageIncompatible:
            raise HTTPException(502, "Stored generation preview is invalid.") from None
        except StorageRetry:
            raise HTTPException(503, "Generation preview is temporarily unavailable.") from None
        if await coordinates(scope, body.assetId, body.view) != selected:
            raise HTTPException(404, "Generation preview not found.")
        return Response(payload, media_type=media, headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
