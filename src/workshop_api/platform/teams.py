"""Global team query/read-only policy management, never roster CRUD."""
import logging
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from workshop_api.ap_paths import WORKBENCH
from workshop_api.platform.identity import recheck_admin

_LOG = logging.getLogger(__name__)
_FIELDS = "id,official_team_id,team_name,members,read_only,create_time,update_time,update_nt"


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
    expectedUpdateTime: str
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

    @field_validator("expectedUpdateTime")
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
        "id":str(row["id"]), "teamId":row["official_team_id"],"teamName":row["team_name"],
        "members":members, "memberNt":[member["nt"] for member in members],
        "readOnly":row["read_only"], "createTime":_timestamp(row["create_time"]),
        "updateTime":_timestamp(row["update_time"]), "updateNt":row["update_nt"],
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
              WHERE (:keyword='' OR strpos(lower(official_team_id),lower(:keyword))>0
                 OR strpos(lower(team_name),lower(:keyword))>0
                 OR EXISTS(SELECT 1 FROM jsonb_array_elements(members) AS item(member)
                           WHERE strpos(lower(member->>'nt'),lower(:keyword))>0))
            ), page_rows AS (
              SELECT * FROM matched ORDER BY official_team_id COLLATE "C",id LIMIT :limit OFFSET :offset
            )
            SELECT total.n AS total,p.* FROM (SELECT count(*) AS n FROM matched) total
            LEFT JOIN page_rows p ON TRUE ORDER BY p.official_team_id COLLATE "C",p.id"""),
              {"keyword":body.keyword,"limit":body.pageSize,
               "offset":(body.page-1)*body.pageSize})).mappings().all()
            return _success({"items":[_dto(r) for r in rows if r["id"] is not None],
                             "total":int(rows[0]["total"]),"page":body.page,"pageSize":body.pageSize})

    @router.post("/set-readonly")
    async def set_readonly(body: SetReadOnly, request: Request):
        actor=await identity.resolve(request)
        expected=datetime.fromisoformat(body.expectedUpdateTime.replace("Z","+00:00"))
        async with db.transaction() as session:
            await recheck_admin(session,actor,write=True)
            current=(await session.execute(text(f"""SELECT {_FIELDS} FROM workbench.team_workspaces
                WHERE id=:id FOR UPDATE"""),{"id":UUID(body.id)})).mappings().one_or_none()
            if current is None:
                raise HTTPException(404,"Team not found.")
            if current["update_time"]!=expected or current["read_only"]!=body.expectedReadOnly:
                raise HTTPException(409,"Team state has changed. Refresh the list.")
            if current["read_only"]==body.readOnly:
                return _success(_dto(current))
            row=(await session.execute(text(f"""UPDATE workbench.team_workspaces
              SET read_only=:read_only,update_nt=:actor,
                  update_time=GREATEST(clock_timestamp(),update_time+interval '1 microsecond')
              WHERE id=:id AND update_time=:expected_time AND read_only=:expected RETURNING {_FIELDS}"""),
              {"id":current["id"],"expected_time":expected,"expected":body.expectedReadOnly,
               "read_only":body.readOnly,"actor":actor.nt})).mappings().one_or_none()
            if row is None:
                raise HTTPException(409,"Team state has changed. Refresh the list.")
            result=_dto(row)
        _LOG.info("workbench_team_readonly_updated actor=%s workspace=%s read_only=%s",
                  actor.nt,result["id"],result["readOnly"])
        return _success(result)

    return router
