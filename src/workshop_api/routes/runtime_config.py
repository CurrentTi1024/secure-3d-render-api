"""Stage-only administration of safely hot-updatable AI admission settings."""

from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import func, select, update

from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import RUNTIME_RANGES
from workshop_api.db_schema import job_runtime_config as config
from workshop_api.routes.common_config import Params, _success, config_identity_dependencies


def _range_field(name: str):
    low, high = RUNTIME_RANGES[name]
    return Field(default=None, ge=low, le=high, strict=True)


class Limits(Params):
    worker_concurrency: int | None = _range_field("worker_concurrency")
    worker_global_concurrency: int | None = _range_field("worker_global_concurrency")
    admission_limit: int | None = _range_field("admission_limit")
    admission_window_seconds: int | None = _range_field("admission_window_seconds")


def create_runtime_config_router(
    db: AsyncDatabase, verified_identity: Callable[..., object],
) -> APIRouter:
    router = APIRouter(prefix="/api/job-runtime/v1")
    _, administrator = config_identity_dependencies(verified_identity)
    singleton = config.c.config_id == "generation"

    @router.post("/read")
    async def read(_: Params, admin=Depends(administrator)):
        async with db.engine.connect() as conn:
            row = (await conn.execute(select(config).where(singleton))).mappings().one_or_none()
        if row is None:
            raise HTTPException(503, "Generation runtime configuration is unavailable.")
        return _success(dict(row))

    @router.post("/update")
    async def change(body: Limits, admin=Depends(administrator)):
        values = body.model_dump(exclude_unset=True)
        if not values or any(value is None for value in values.values()):
            raise HTTPException(422, "Provide at least one non-null admission setting.")
        # UPDATE locks the singleton against the worker's FOR UPDATE admission
        # decision; updating only supplied columns avoids lost disjoint updates.
        stmt = (update(config).where(singleton)
                .values(updated_by=admin.subject, updated_at=func.clock_timestamp(), **values)
                .returning(*config.c))
        async with db.engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            raise HTTPException(503, "Generation runtime configuration is unavailable.")
        return _success(dict(row))

    return router
