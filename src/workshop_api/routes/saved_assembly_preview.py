"""Opt-in PNG-only gallery for saved native assemblies."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select

from ..assembly_saved_preview import SavedAssemblyPreviewReader
from ..atomic_s3 import StorageIncompatible, StorageRetry
from ..db import AsyncDatabase
from ..db_schema import assets
from ..generated_delivery import VIEWS
from ..generated_preview import PreviewMissing
from .generation_preview import PreviewRequest


def saved_assembly_preview_router(db: AsyncDatabase, workspace, reader: SavedAssemblyPreviewReader):
    router = APIRouter(prefix="/api/assemblies/v1")

    async def bound(scope, ident):
        a = assets.c
        root = f"robotic_workshop/workspaces/{scope}/assets/{ident}"
        async with db.transaction() as session:
            row = (await session.execute(select(a.bucket, a.checksum, a.preview_keys).where(
                a.workspace_id == scope, a.id == ident, a.source == "assembly",
                a.kind == "assembly", a.format == "assembly_json", a.state == "saved",
                a.deleted_at.is_(None), a.preview_status == "ready",
                a.model_key == f"{root}/assembly.json",
            ))).one_or_none()
        if row is None or row.preview_keys != {v: f"{root}/assembly-previews/{v}.png" for v in VIEWS}:
            raise HTTPException(404, "Saved assembly preview not found.")
        return row.bucket, row.checksum

    @router.post("/saved-preview", response_class=Response, responses={200: {"content": {"image/png": {}}}})
    async def get_preview(body: PreviewRequest, scope: UUID = Depends(workspace)):
        bucket, checksum = await bound(scope, body.assetId)
        try:
            png = await reader.read_saved(
                bucket=bucket, workspace_id=scope, asset_id=body.assetId, checksum=checksum, view=body.view,
            )
        except PreviewMissing:
            raise HTTPException(404, "Saved assembly preview not found.") from None
        except StorageIncompatible:
            raise HTTPException(502, "Saved assembly preview verification failed.") from None
        except StorageRetry:
            raise HTTPException(503, "Saved assembly preview storage is unavailable.") from None
        if await bound(scope, body.assetId) != (bucket, checksum):
            raise HTTPException(404, "Saved assembly preview not found.")
        return Response(png, media_type="image/png", headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })

    return router
