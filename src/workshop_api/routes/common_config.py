"""Opt-in POST routes. The owner must inject a verified website identity adapter."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from workshop_api.common_config import (
    CommonConfigService,
    ConfigConflict,
    ConfigNotFound,
    VerifiedConfigAdmin,
)

Group = Literal["robot_library.vendor", "robot_library.category"]


@dataclass(frozen=True)
class VerifiedConfigPrincipal:
    subject: str
    global_admin: bool = False


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Search(Params):
    group: Group
    query: str = Field(default="", max_length=120)
    offset: int = Field(default=0, ge=0, le=10000, strict=True)
    limit: int = Field(default=25, ge=1, le=100, strict=True)
    include_hidden: bool = Field(default=False, strict=True)


class EditFields(Params):
    group: Group
    display_name: str = Field(min_length=1, max_length=120)
    sort_order: int = Field(default=0, ge=-10000, le=10000, strict=True)
    active: bool = Field(default=True, strict=True)


class Create(EditFields):
    key: str = Field(min_length=1, max_length=64)


class Update(EditFields):
    id: UUID
    # A full update must deliberately specify both mutable settings.
    sort_order: int = Field(ge=-10000, le=10000, strict=True)
    active: bool = Field(strict=True)


class Address(Params):
    group: Group
    id: UUID


def _success(data):
    return JSONResponse(jsonable_encoder({"code": 0, "message": "Success", "data": data}))


async def _run(awaitable):
    try:
        return await awaitable
    except ConfigNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ConfigConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def config_identity_dependencies(verified_identity: Callable[..., object]):
    def reader(identity=Depends(verified_identity)):
        if (not isinstance(identity, VerifiedConfigPrincipal)
                or not isinstance(identity.subject, str)
                or not identity.subject.strip() or len(identity.subject) > 256):
            raise HTTPException(401, "Verified identity is required.")
        return identity

    def administrator(identity=Depends(reader)):
        if identity.global_admin is not True:
            raise HTTPException(403, "Administrator access is required.")
        return VerifiedConfigAdmin(identity.subject)

    return reader, administrator


def create_common_config_router(
    service: CommonConfigService, verified_identity: Callable[..., object],
) -> APIRouter:
    router = APIRouter(prefix="/api/common-config/v1")

    reader, administrator = config_identity_dependencies(verified_identity)

    @router.post("/list")
    async def list_configs(body: Search, identity=Depends(reader)):
        admin = administrator(identity) if body.include_hidden else None
        rows, more = await _run(service.search(
            body.group, query=body.query, offset=body.offset, limit=body.limit, admin=admin,
            include_hidden=body.include_hidden,
        ))
        return _success({"items": rows, "next_offset": body.offset + body.limit if more else None})

    @router.post("/create")
    async def create_config(body: Create, admin=Depends(administrator)):
        ident = await _run(service.create(
            admin, body.group, key=body.key, display_name=body.display_name,
            sort_order=body.sort_order, active=body.active,
        ))
        return _success({"id": ident})

    @router.post("/update")
    async def update_config(body: Update, admin=Depends(administrator)):
        await _run(service.edit(
            admin, body.group, body.id, display_name=body.display_name,
            sort_order=body.sort_order, active=body.active,
        ))
        return _success({"id": body.id})

    @router.post("/delete")
    async def delete_config(body: Address, admin=Depends(administrator)):
        await _run(service.delete(admin, body.group, body.id))
        return _success({"id": body.id})

    @router.post("/restore")
    async def restore_config(body: Address, admin=Depends(administrator)):
        await _run(service.restore(admin, body.group, body.id))
        return _success({"id": body.id})

    return router
