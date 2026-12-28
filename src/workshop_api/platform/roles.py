"""Local role administration; only existing super administrators may manage priority 1 administrators."""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import text

from workshop_api.access_policy import global_read_only
from workshop_api.ap_paths import WORKBENCH

_LOG = logging.getLogger(__name__)


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Target(Empty):
    nt: str

    @field_validator("nt")
    @classmethod
    def valid_nt(cls, value):
        if not 1 <= len(value) <= 128 or value.strip() != value or not value.isprintable():
            raise ValueError("Invalid NT.")
        return value.lower()


class Delete(Target):
    expectedCreatedAt: str

    @field_validator("expectedCreatedAt")
    @classmethod
    def valid_time(cls, value):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
                raise ValueError
        except (ValueError, OverflowError):
            raise ValueError("Expected UTC timestamp.") from None
        if value not in (parsed.isoformat(), parsed.isoformat().replace("+00:00", "Z")):
            raise ValueError("Expected canonical UTC timestamp.")
        return value


def _timestamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _dto(row):
    return {"nt": row["nt"], "role": row["role"], "priority": row["priority"], "updatedBy": row["updated_by"],
            "createdAt": _timestamp(row["created_at"]), "updatedAt": _timestamp(row["updated_at"])}


def success(data):
    return {"code": 0, "message": "Success", "data": data}


async def _superadmin(db_session, actor):
    if not actor.is_super_admin or actor.admin_role_create_time is None:
        raise HTTPException(403, "Super administrator access is required.")
    await global_read_only(db_session, lock=True)
    if not await db_session.scalar(text("""SELECT nt FROM workbench.user_roles
        WHERE nt=lower(:nt) AND role='admin' AND priority=0 AND created_at=:created FOR SHARE"""),
        {"nt": actor.nt, "created": actor.admin_role_create_time}):
        raise HTTPException(403, "Super administrator authorization has changed.")


def create_role_router(db, identity):
    router = APIRouter(prefix=WORKBENCH + "/role")

    @router.post("/list")
    async def role_list(body: Empty, request: Request):
        actor = await identity.resolve(request)
        async with db.transaction() as session:
            await _superadmin(session, actor)
            rows = (await session.execute(text("""SELECT nt,role,priority,updated_by,created_at,updated_at
                FROM workbench.user_roles WHERE role='admin' AND priority IN (0,1) ORDER BY priority,nt COLLATE "C" """))).mappings().all()
            return success({"items": [_dto(row) for row in rows]})

    @router.post("/create")
    async def role_create(body: Target, request: Request):
        actor = await identity.resolve(request)
        async with db.transaction() as session:
            await _superadmin(session, actor)
            row = (await session.execute(text("""WITH t AS (SELECT clock_timestamp() AS created)
                INSERT INTO workbench.user_roles(nt,role,priority,updated_by,created_at,updated_at)
                SELECT lower(:nt),'admin',1,lower(:actor),t.created,t.created FROM t
                ON CONFLICT(nt) DO NOTHING RETURNING nt,role,priority,updated_by,created_at,updated_at"""),
                {"nt": body.nt, "actor": actor.nt})).mappings().one_or_none()
            if row is None:
                raise HTTPException(409, "This user already has an administrator role.")
            data = _dto(row)
        _LOG.info("workbench_role_created actor=%s target=%s", actor.nt, body.nt)
        return success(data)

    @router.post("/delete")
    async def role_delete(body: Delete, request: Request):
        actor = await identity.resolve(request)
        expected = datetime.fromisoformat(body.expectedCreatedAt.replace("Z", "+00:00"))
        async with db.transaction() as session:
            await _superadmin(session, actor)
            # Never wait for an unrelated super-admin's lock; no API may remove priority 0.
            if body.nt == actor.nt:
                raise HTTPException(403, "Super administrator role cannot be removed by API.")
            row = (await session.execute(text("""SELECT role,priority,created_at FROM workbench.user_roles
                WHERE nt=lower(:nt)"""), {"nt": body.nt})).mappings().one_or_none()
            if row is None:
                raise HTTPException(404, "Administrator role not found.")
            if row["role"] != "admin" or row["priority"] != 1:
                raise HTTPException(403, "Super administrator role cannot be removed by API.")
            removed = await session.scalar(text("""DELETE FROM workbench.user_roles
                WHERE nt=lower(:nt) AND role='admin' AND priority=1 AND created_at=:created RETURNING nt"""),
                {"nt": body.nt, "created": expected})
            if removed is None:
                raise HTTPException(409, "Administrator role has changed. Refresh the list.")
        _LOG.info("workbench_role_deleted actor=%s target=%s", actor.nt, body.nt)
        return success({"nt": body.nt, "deleted": True})

    return router
