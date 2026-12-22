"""Unpublished admin upload routes; adapters must be injected explicitly."""

from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from workshop_api.robot_library_upload import (
    MAX_UPLOAD,
    RobotLibraryUploader,
    RobotStorageConflict,
    RobotStorageUnavailable,
)
from workshop_api.routes.common_config import (
    Params,
    _run,
    _success,
    config_identity_dependencies,
)


class ModelRef(Params):
    id: UUID


def create_robot_library_upload_router(
    service: RobotLibraryUploader, verified_identity: Callable[..., object],
) -> APIRouter:
    router = APIRouter(prefix="/api/robot-library-admin/v1")
    _, administrator = config_identity_dependencies(verified_identity)

    @router.post("/upload")
    async def upload_draft(
        request_id: Annotated[UUID, Form()], vendor_id: Annotated[UUID, Form()],
        category_id: Annotated[UUID, Form()], model_name: Annotated[str, Form(max_length=120)],
        model: Annotated[UploadFile, File()], admin=Depends(administrator),
        model_number: Annotated[str | None, Form(max_length=120)] = None,
        reference_url: Annotated[str | None, Form(max_length=2048)] = None,
    ):
        try:
            content = await model.read(MAX_UPLOAD + 1)
        finally:
            await model.close()
        try:
            result = await _run(service.upload_draft(
                admin, request_id=request_id, vendor=vendor_id, category=category_id,
                model_name=model_name, model_number=model_number, reference_url=reference_url,
                upload=content,
            ))
        except RobotStorageConflict as exc:
            raise HTTPException(409, "Stored data conflicts with this upload. Use a new upload ID.") from exc
        except RobotStorageUnavailable as exc:
            raise HTTPException(503, "Library storage is unavailable. Retry with the same upload ID.") from exc
        return _success(asdict(result))

    @router.post("/publish")
    async def publish(body: ModelRef, admin=Depends(administrator)):
        try:
            result = await _run(service.publish(admin, body.id))
        except RobotStorageConflict as exc:
            raise HTTPException(409, "Stored data conflicts with this upload. Do not publish it.") from exc
        except RobotStorageUnavailable as exc:
            raise HTTPException(503, "Private library storage could not be verified.") from exc
        return _success(asdict(result))

    @router.post("/unlist")
    async def unlist(body: ModelRef, admin=Depends(administrator)):
        return _success(asdict(await _run(service.unlist(admin, body.id))))

    return router
