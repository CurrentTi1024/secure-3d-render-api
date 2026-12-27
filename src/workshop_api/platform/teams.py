"""Global team query and read-only policy management, backed by existing roster rows.

No public team creation, deletion, name or membership editing is provided.
"""
import logging
from datetime import timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from workshop_api.ap_paths import WORKBENCH
from workshop_api.platform.identity import recheck_admin

_LOG = logging.getLogger(__name__)
_MAX_REVISION = 2**53 - 1
_FIELDS = "id,official_team_id,team_name,member_nt,roster_revision,read_only,is_active,roster_updated_at"


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ListTeams(Body):
    keyword: str = Field(default="", max_length=128)
    page: int = Field(default=1, ge=1, le=100000)
    pageSize: int = Field(default=20, ge=1, le=100)

    @field_validator("keyword")
    @classmethod
    def safe_keyword(cls, value):
        if not all(ch.isprintable() for ch in value):
            raise ValueError("Invalid keyword.")
        return value.strip()


class SetReadOnly(Body):
    id: str
    expectedRevision: int = Field(ge=0, le=_MAX_REVISION)
    expectedReadOnly: bool
    readOnly: bool

    @field_validator("id")
    @classmethod
    def canonical_id(cls, value):
        try:
            parsed = UUID(value)
            if parsed.int == 0 or str(parsed) != value:
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError("Invalid workspace ID.") from None
        return value


def _dto(row):
    if row["roster_revision"] > _MAX_REVISION:
        raise HTTPException(409, "Team revision exceeds the supported range. Contact an administrator.")
    return {
        "id": str(row["id"]),
        "teamId": row["official_team_id"],
        "teamName": row["team_name"],
        "memberNt": sorted(row["member_nt"]),
        "revision": row["roster_revision"],
        "readOnly": row["read_only"],
        "isActive": row["is_active"],
        "updatedAt": row["roster_updated_at"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _success(data):
    return {"code": 0, "message": "Success", "data": data}


def create_team_router(db, identity):
    router = APIRouter(prefix=WORKBENCH + "/team")

    @router.post("/list")
    async def list_teams(body: ListTeams, request: Request):
        actor = await identity.resolve(request)
        async with db.transaction() as session:
            await recheck_admin(session, actor)
            # Count and page from one PostgreSQL snapshot, including empty pages.
            rows = (await session.execute(text(f"""WITH matched AS (
                SELECT {_FIELDS} FROM workbench.team_workspaces
                WHERE is_active AND (:keyword='' OR strpos(lower(official_team_id),lower(:keyword))>0
                 OR strpos(lower(team_name),lower(:keyword))>0
                 OR EXISTS(SELECT 1 FROM unnest(member_nt) AS member WHERE strpos(lower(member),lower(:keyword))>0))
            ), page_rows AS (
                SELECT * FROM matched ORDER BY official_team_id COLLATE "C",id LIMIT :limit OFFSET :offset
            )
            SELECT total.n AS total,p.* FROM (SELECT count(*) AS n FROM matched) total
            LEFT JOIN page_rows p ON TRUE ORDER BY p.official_team_id COLLATE "C",p.id"""),
                {"keyword": body.keyword, "limit": body.pageSize,
                 "offset": (body.page-1)*body.pageSize})).mappings().all()
            return _success({
                "items": [_dto(r) for r in rows if r["id"] is not None],
                "total": int(rows[0]["total"]), "page": body.page, "pageSize": body.pageSize,
            })

    @router.post("/set-readonly")
    async def set_readonly(body: SetReadOnly, request: Request):
        actor = await identity.resolve(request)
        async with db.transaction() as session:
            # Live role check and policy→role→roster order. Both local admin roles
            # may change team policy even while the site/team is frozen.
            await recheck_admin(session, actor, write=True)
            current = (await session.execute(text(f"""SELECT {_FIELDS} FROM workbench.team_workspaces
                WHERE id=:id FOR UPDATE"""), {"id": UUID(body.id)})).mappings().one_or_none()
            if current is None or not current["is_active"]:
                raise HTTPException(404, "Active team not found.")
            if (current["roster_revision"] != body.expectedRevision
                    or current["read_only"] != body.expectedReadOnly):
                raise HTTPException(409, "Team roster or read-only state has changed. Refresh the list.")
            if current["read_only"] == body.readOnly:
                return _success(_dto(current))
            row = (await session.execute(text(f"""UPDATE workbench.team_workspaces
                SET read_only=:read_only
                WHERE id=:id AND roster_revision=:revision AND read_only=:expected AND is_active RETURNING {_FIELDS}"""),
                {"id": current["id"], "revision": body.expectedRevision,
                 "read_only": body.readOnly, "expected": body.expectedReadOnly})).mappings().one_or_none()
            if row is None:
                raise HTTPException(409, "Team revision has changed. Refresh the list.")
            result = _dto(row)
        _LOG.info("workbench_team_readonly_updated actor=%s workspace=%s revision=%s read_only=%s",
                  actor.nt, result["id"], result["revision"], result["readOnly"])
        return _success(result)

    return router
