"""Opt-in POST catalog reading with linked vendor/category facets."""

from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import Field

from workshop_api.robot_library_read import RobotLibraryReader
from workshop_api.routes.common_config import Params, _success, config_identity_dependencies


class Search(Params):
    query: Annotated[str, Field(max_length=120, pattern=r"^[^\x00]*$")] = ""
    category_id: UUID | None = None
    vendor_ids: list[UUID] = Field(default_factory=list, max_length=32)
    after: UUID | None = None
    limit: int = Field(default=25, ge=1, le=100, strict=True)


def create_robot_library_read_router(
    service: RobotLibraryReader, verified_identity: Callable[..., object],
) -> APIRouter:
    router = APIRouter(prefix="/api/robot-library/v1")
    reader, _ = config_identity_dependencies(verified_identity)

    @router.post("/list")
    async def read_library(body: Search, _identity=Depends(reader)):
        return _success(await service.list_published(**body.model_dump()))

    return router
