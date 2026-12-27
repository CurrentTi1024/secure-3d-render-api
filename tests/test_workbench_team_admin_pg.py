"""Real PostgreSQL checks for global team listing and read-only administration."""

import asyncio
from uuid import UUID, uuid4

import httpx
import psycopg
from sqlalchemy import text
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn

from workshop_api.ap_paths import WORKBENCH
from workshop_api.app import create_v23_app
from workshop_api.db import V23Database
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.platform.teams import create_team_router


def test_team_listing_and_readonly_admin_authority_and_cas(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        a,b,hidden = (uuid4() for _ in range(3))

        async def verified(token):
            return OfficialClaims(token, "id-" + token)

        identity = OfficialIdentityAdapter(db, verified)
        try:
            await db.check_schema()
            async with db.transaction() as s:
                await s.execute(text("""INSERT INTO workbench.user_roles(nt,role,update_nt)
                    VALUES ('super',0,'fixture'),('admin',1,'fixture')"""))
                for wid,team,name,members,active in (
                    (a,"Team-A","Fixture Team Alpha",["member","other"],True),
                    (b,"Team-B","Fixture Team Beta",[],True),
                    (hidden,"Team-C","Fixture Team Inactive",["ineligible"],False),
                ):
                    await s.execute(text("""INSERT INTO workbench.team_workspaces
                        (id,official_team_id,team_name,member_nt,roster_revision,is_active)
                        VALUES(:id,:team,:name,:members,1,:active)"""),
                        dict(id=wid,team=team,name=name,members=members,active=active))
            app = create_v23_app(
                db, origin="http://127.0.0.1", identity=identity,
                routers=[create_metadata_router(db, identity), create_team_router(db, identity)],
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as client:
                async def post(path, body=None, *, token="admin", code=0):
                    response=await client.post(
                        WORKBENCH+path,json={} if body is None else body,
                        headers={"Authorization":"Bearer "+token,"X-Role":"0"},
                    )
                    envelope=response.json()
                    assert response.status_code==200 and envelope["code"]==code,(
                        path,response.status_code,envelope,
                    )
                    assert isinstance(envelope["message"],str)
                    if code:
                        assert envelope["data"] is None
                    return envelope["data"]

                # The administrators own no team membership; manage teams globally.
                assert (await post("/access/context"))["isAdmin"]
                await post("/team/list",token="outsider",code=403)
                await post("/team/set-readonly",{"id":str(a),"expectedRevision":1,"expectedReadOnly":False,"readOnly":True},
                           token="member",code=403)
                first_page=await post("/team/list",{"keyword":"Fixture Team","page":1,"pageSize":1})
                second_page=await post("/team/list",{"keyword":"Fixture Team","page":2,"pageSize":1},token="super")
                assert first_page["total"]==second_page["total"]==2
                assert first_page["page"]==1 and second_page["page"]==2
                assert first_page["pageSize"]==second_page["pageSize"]==1
                assert {first_page["items"][0]["id"],second_page["items"][0]["id"]}=={str(a),str(b)}
                assert (await post("/team/list",{"keyword":"Team-C"}))["total"]==0
                assert (await post("/team/list",{"keyword":"nothing"}))["total"]==0
                assert (await post("/team/list",{"keyword":"%"}))["total"]==0
                assert (await post("/team/list",{"keyword":"MEMBER"}))["total"]==1
                beyond=await post("/team/list",{"page":99,"pageSize":1})
                assert beyond["items"]==[] and beyond["total"]==2
                for invalid in ({"page":0},{"pageSize":101},{"page":True},{"keyword":"invalid\x00"}):
                    await post("/team/list",invalid,code=422)
                for unknown in (hidden,uuid4()):
                    await post("/team/set-readonly",{
                        "id":str(unknown),"expectedRevision":1,"expectedReadOnly":False,"readOnly":True,
                    },code=404)
                result=await post("/team/list",{"keyword":"Team-A"})
                assert result["total"]==1
                team=result["items"][0]
                assert set(team)=={
                    "id","teamId","teamName","memberNt","revision","readOnly","isActive","updatedAt",
                }
                assert UUID(team["id"])==a and team["teamId"]=="Team-A"
                assert team["teamName"]=="Fixture Team Alpha"
                assert set(team["memberNt"])=={"member","other"}
                assert team["revision"]==1 and team["readOnly"] is False and team["isActive"] is True
                assert team["updatedAt"]
                member=await post("/access/context",token="member")
                assert member["activeWorkspaceId"]==str(a) and member["permissions"]["canEdit"]
                for bad in (
                    {"id":str(a),"expectedRevision":1,"expectedReadOnly":False,"readOnly":"true"},
                    {"id":str(a),"expectedRevision":1,"expectedReadOnly":"false","readOnly":True},
                    {"id":str(a),"expectedRevision":1,"readOnly":True},
                    {"id":str(a),"expectedRevision":-1,"expectedReadOnly":False,"readOnly":True},
                    {"id":"wrong","expectedRevision":1,"expectedReadOnly":False,"readOnly":True},
                    {"id":str(a),"expectedRevision":1,"expectedReadOnly":False,"readOnly":True,"memberNt":["intruder"]},
                    {"id":str(a),"expectedRevision":1,"expectedReadOnly":False,"readOnly":True,"teamName":"Unrequested"},
                ):
                    await post("/team/set-readonly",bad,code=422)
                # No team create, rename, membership editing or deletion routes are registered.
                for path in ("/team/create","/team/update","/team/delete"):
                    response=await client.post(
                        WORKBENCH+path,json={},headers={"Authorization":"Bearer super"},
                    )
                    assert response.status_code==404
                freeze={"id":str(a),"expectedRevision":1,"expectedReadOnly":False,"readOnly":True}
                current=await post("/team/set-readonly",freeze)
                assert current["revision"]==1 and current["readOnly"] is True
                assert current["updatedAt"]==team["updatedAt"]
                assert current["teamName"]==team["teamName"] and current["memberNt"]==team["memberNt"]
                member=await post("/access/context",token="member")
                assert member["permissions"]["canRead"] and not member["permissions"]["canEdit"]
                await post("/team/set-readonly",freeze,code=409)
                # Current revision + identical requested value is a true no-op.
                no_op=await post("/team/set-readonly",{**freeze,"expectedReadOnly":True},token="super")
                assert no_op==current

                # Both authorized admin classes can toggle read-only; one stale concurrent
                # compare-and-set fails even when both send the same desired state.
                unfreeze={"id":str(a),"expectedRevision":1,"expectedReadOnly":True,"readOnly":False}
                async def race(token):
                    return await client.post(
                        WORKBENCH+"/team/set-readonly",json=unfreeze,
                        headers={"Authorization":"Bearer "+token},
                    )
                results=await asyncio.gather(race("admin"),race("super"))
                assert sorted(r.json()["code"] for r in results)==[0,409]
                latest=next(r.json()["data"] for r in results if r.json()["code"]==0)
                assert latest["revision"]==1 and latest["readOnly"] is False
                assert latest["updatedAt"]==team["updatedAt"]
                assert (await post("/access/context",token="member"))["permissions"]["canEdit"]
                # A later authoritative roster import may advance the roster revision.
                # A stale expectedRevision must not overwrite the current readOnly state.
                async with db.transaction() as s:
                    await s.execute(text("UPDATE workbench.team_workspaces SET roster_revision=2 WHERE id=:id"),{"id":a})
                await post("/team/set-readonly",freeze,code=409)
                assert (await post("/team/list",{"keyword":"Team-A"}))["items"][0]["readOnly"] is False
                # Superadmin can independently toggle another team, without changing roster.
                updated=await post("/team/set-readonly",{
                    "id":str(b),"expectedRevision":1,"expectedReadOnly":False,"readOnly":True,
                },token="super")
                assert updated["revision"]==1 and updated["memberNt"]==[] and updated["readOnly"] is True
                with psycopg.connect(dsn) as conn:
                    assert conn.execute(
                        """SELECT official_team_id,team_name,member_nt,roster_revision,read_only,is_active
                           FROM workbench.team_workspaces WHERE id=%s""",(a,),
                    ).fetchone()==("Team-A","Fixture Team Alpha",["member","other"],2,False,True)
                    assert conn.execute(
                        "SELECT is_active,member_nt FROM workbench.team_workspaces WHERE id=%s",(hidden,),
                    ).fetchone()==(False,["ineligible"])
                # A global administrator must still be able to list an empty roster,
                # not be gated by absent workspace membership or selection.
                async with db.transaction() as s:
                    await s.execute(text("UPDATE workbench.team_workspaces SET is_active=false"))
                for token in ("admin","super"):
                    assert (await post("/access/context",token=token))["workspaces"]==[]
                    empty=await post("/team/list",token=token)
                    assert empty["items"]==[] and empty["total"]==0
        finally:
            await db.dispose()
    asyncio.run(scenario())
