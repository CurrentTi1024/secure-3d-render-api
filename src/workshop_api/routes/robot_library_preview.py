"""Opt-in binary PNG response for the authenticated published Robot Library."""

from collections.abc import Callable
from typing import Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select

from workshop_api.db import AsyncDatabase
from workshop_api.robot_library_read import _assets, _catalog, _category, _vendor
from workshop_api.robot_library_upload import (
    _MIME,
    _SLUG,
    VIEWS,
    RobotStorageConflict,
    RobotStorageUnavailable,
)
from workshop_api.routes.common_config import Params, config_identity_dependencies

View = Literal["front", "back", "left", "right", "top", "bottom"]


class PublishedPreviewStorage(Protocol):
    async def read_published_preview(self, *, bucket: str, model_key: str, source_checksum: str,
                                     view: str) -> bytes: ...


class PreviewRequest(Params):
    assetId: UUID
    view: View


def create_robot_library_preview_router(
    db: AsyncDatabase, storage: PublishedPreviewStorage, verified_identity: Callable[..., object],
) -> APIRouter:
    router = APIRouter(prefix="/api/robot-library/v1")
    reader, _ = config_identity_dependencies(verified_identity)

    def not_found():
        return HTTPException(404, "Robot Library preview not found.")

    async def coordinates(ident):
        cols = _assets.c
        stmt = (select(cols.bucket, cols.model_key, cols.checksum, cols.format, cols.preview_keys,
                       cols.updated_at, _vendor.c.config_key, _category.c.config_key)
                .select_from(_catalog).where(cols.id == ident, cols.status == "published"))
        async with db.engine.connect() as conn:
            row = (await conn.execute(stmt)).one_or_none()
        if row is None:
            raise not_found()
        bucket, model_key, checksum, fmt, keys, stamp, vendor, category = row
        if fmt not in _MIME or not all(_SLUG.fullmatch(slug) for slug in (vendor, category)):
            raise not_found()
        prefix = f"robotic_workshop/robot_library/{vendor}/{category}/{ident}"
        if (model_key != f"{prefix}/model.{fmt}"
                or keys != {name: f"{prefix}/previews/{name}.png" for name in VIEWS}):
            raise not_found()
        return bucket, model_key, checksum, stamp

    @router.post("/preview", response_class=Response, responses={200: {"content": {"image/png": {}}}})
    async def preview(body: PreviewRequest, _identity=Depends(reader)):
        selected = await coordinates(body.assetId)
        bucket, model_key, checksum, _stamp = selected
        try:
            data = await storage.read_published_preview(
                bucket=bucket, model_key=model_key, source_checksum=checksum, view=body.view,
            )
        except RobotStorageConflict:
            raise HTTPException(502, "Stored Robot Library preview could not be verified.") from None
        except RobotStorageUnavailable:
            raise HTTPException(503, "Robot Library preview is temporarily unavailable.") from None
        if await coordinates(body.assetId) != selected:
            raise not_found()
        return Response(data, media_type="image/png", headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        })

    return router
