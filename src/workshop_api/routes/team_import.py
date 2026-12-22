"""Private team upload and protected preview through explicit verified scope adapters."""

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from sqlalchemy import select

from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import assets
from workshop_api.robot_library_upload import (
    _MIME,
    MAX_UPLOAD,
    VIEWS,
    RobotStorageConflict,
    RobotStorageUnavailable,
)
from workshop_api.routes.common_config import _run, _success
from workshop_api.routes.robot_library_preview import PreviewRequest, PublishedPreviewStorage
from workshop_api.team_import import TeamModelImporter, import_prefix


def create_team_import_router(
    db: AsyncDatabase, service: TeamModelImporter, preview_storage: PublishedPreviewStorage,
    reader_scope: Callable[..., Awaitable[UUID]],
    editor_scope: Callable[..., Awaitable[tuple[UUID, str]]],
) -> APIRouter:
    router = APIRouter(prefix="/api/assets/v1")

    @router.post("/import")
    async def upload(
        request_id: Annotated[UUID, Form()], model_name: Annotated[str, Form(max_length=160)],
        kind: Annotated[Literal["single", "assembly"], Form()], model: Annotated[UploadFile, File()],
        scope: tuple[UUID, str] = Depends(editor_scope),
    ):
        try:
            content = await model.read(MAX_UPLOAD + 1)
        finally:
            await model.close()
        try:
            imported = await _run(service.upload(
                workspace=scope[0], actor=scope[1], request_id=request_id, suffix=model_name,
                kind=kind, data=content,
            ))
        except RobotStorageConflict as exc:
            raise HTTPException(409, "Stored data conflicts with this import. Use a new import ID.") from exc
        except RobotStorageUnavailable as exc:
            raise HTTPException(503, "Import storage is unavailable. Retry with the same import ID.") from exc
        return _success(asdict(imported))

    async def coordinates(workspace, ident):
        not_found = HTTPException(404, "Imported model preview not found.")
        c = assets.c
        async with db.engine.connect() as conn:
            row = (await conn.execute(select(
                c.bucket, c.model_key, c.checksum, c.format, c.preview_keys, c.updated_at,
            ).where(
                c.workspace_id == workspace, c.id == ident, c.source == "upload",
                c.state == "saved", c.deleted_at.is_(None), c.preview_status == "ready",
            ))).one_or_none()
        if row is None:
            raise not_found
        bucket, key, checksum, fmt, previews, stamp = row
        prefix = import_prefix(workspace, ident)
        if (fmt not in _MIME or key != f"{prefix}/model.{fmt}" or bucket != service.bucket
                or previews != {view: f"{prefix}/previews/{view}.png" for view in VIEWS}):
            raise not_found
        return bucket, key, checksum, stamp

    @router.post("/import-preview", response_class=Response,
                 responses={200: {"content": {"image/png": {}}}})
    async def preview(body: PreviewRequest, workspace: UUID = Depends(reader_scope)):
        selected = await coordinates(workspace, body.assetId)
        bucket, model_key, digest, _ = selected
        try:
            data = await preview_storage.read_published_preview(
                bucket=bucket, model_key=model_key, source_checksum=digest, view=body.view,
            )
        except RobotStorageConflict:
            raise HTTPException(502, "Stored import preview could not be verified.") from None
        except RobotStorageUnavailable:
            raise HTTPException(503, "Import preview is temporarily unavailable.") from None
        if await coordinates(workspace, body.assetId) != selected:
            raise HTTPException(404, "Imported model preview not found.")
        return Response(data, media_type="image/png", headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })

    return router
