"""Global team query/read-only policy management, never roster CRUD."""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from workshop_api.ap_paths import WORKBENCH
from workshop_api.platform.identity import recheck_admin

_LOG = logging.getLogger(__name__)
_FIELDS = "team_id,team_name,members,read_only,created_at,updated_at,updated_by"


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
    teamId: str
    expectedUpdatedAt: str
    expectedReadOnly: bool
    readOnly: bool

    @field_validator("teamId")
    @classmethod
    def canonical_id(cls,value):
        if not 1<=len(value)<=128 or value!=value.strip() or not value.isprintable():
            raise ValueError("Invalid team ID.")
        return value

    @field_validator("expectedUpdatedAt")
    @classmethod
    def canonical_timestamp(cls, value):
        try:
            parsed = datetime.fromisoformat(value.replace("Z","+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset().total_seconds()!=0:
                raise ValueError
            if value not in (parsed.isoformat(),parsed.isoformat().replace("+00:00","Z")):
                raise ValueError
        except (ValueError, OverflowError):
            raise ValueError("Expected canonical UTC timestamp.") from None
        return value


def _timestamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00","Z") if value is not None else None


def _dto(row):
    members = sorted(row["members"],key=lambda member:member["nt"])
    return {
        "teamId":row["team_id"],"teamName":row["team_name"],
        "members":members,
        "readOnly":row["read_only"], "createdAt":_timestamp(row["created_at"]),
        "updatedAt":_timestamp(row["updated_at"]), "updatedBy":row["updated_by"],
    }


def _success(data):
    return {"code":0,"message":"Success","data":data}


def create_team_router(db, identity):
    router = APIRouter(prefix=WORKBENCH+"/team")

    @router.post("/list")
    async def list_teams(body: ListTeams, request: Request):
        actor=await identity.resolve(request)
        async with db.transaction() as session:
            await recheck_admin(session,actor)
            rows=(await session.execute(text(f"""WITH matched AS (
              SELECT {_FIELDS} FROM workbench.team_workspaces
              WHERE (:keyword='' OR strpos(lower(team_id),lower(:keyword))>0
                 OR strpos(lower(team_name),lower(:keyword))>0
                 OR EXISTS(SELECT 1 FROM jsonb_array_elements(members) AS item(member)
                           WHERE strpos(lower(member->>'nt'),lower(:keyword))>0))
            ), page_rows AS (
              SELECT * FROM matched ORDER BY team_id COLLATE "C" LIMIT :limit OFFSET :offset
            )
            SELECT total.n AS total,p.* FROM (SELECT count(*) AS n FROM matched) total
            LEFT JOIN page_rows p ON TRUE ORDER BY p.team_id COLLATE "C" """),
              {"keyword":body.keyword,"limit":body.pageSize,
               "offset":(body.page-1)*body.pageSize})).mappings().all()
            return _success({"items":[_dto(r) for r in rows if r["team_id"] is not None],
                             "total":int(rows[0]["total"]),"page":body.page,"pageSize":body.pageSize})

    @router.post("/set-readonly")
    async def set_readonly(body: SetReadOnly, request: Request):
        actor=await identity.resolve(request)
        expected=datetime.fromisoformat(body.expectedUpdatedAt.replace("Z","+00:00"))
        async with db.transaction() as session:
            await recheck_admin(session,actor,write=True)
            current=(await session.execute(text(f"""SELECT {_FIELDS} FROM workbench.team_workspaces
                WHERE team_id=:id FOR UPDATE"""),{"id":body.teamId})).mappings().one_or_none()
            if current is None:
                raise HTTPException(404,"Team not found.")
            if current["updated_at"]!=expected or current["read_only"]!=body.expectedReadOnly:
                raise HTTPException(409,"Team state has changed. Refresh the list.")
            if current["read_only"]==body.readOnly:
                return _success(_dto(current))
            row=(await session.execute(text(f"""UPDATE workbench.team_workspaces
              SET read_only=:read_only,updated_by=:actor,
                  updated_at=GREATEST(clock_timestamp(),updated_at+interval '1 microsecond')
              WHERE team_id=:id AND updated_at=:expected_time AND read_only=:expected RETURNING {_FIELDS}"""),
              {"id":current["team_id"],"expected_time":expected,"expected":body.expectedReadOnly,
               "read_only":body.readOnly,"actor":actor.nt})).mappings().one_or_none()
            if row is None:
                raise HTTPException(409,"Team state has changed. Refresh the list.")
            result=_dto(row)
        _LOG.info("workbench_team_readonly_updated actor=%s workspace=%s read_only=%s",
                  actor.nt,result["teamId"],result["readOnly"])
        return _success(result)

    return router
