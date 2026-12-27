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
    alembic(dsn,"upgrade","head")

    async def scenario():
        db=V23Database(dsn,allow_local_plaintext=True)
        a,b,empty=(uuid4() for _ in range(3))

        async def verified(token):
            return OfficialClaims(token,"id-"+token)

        identity=OfficialIdentityAdapter(db,verified)
        try:
            await db.check_schema()
            async with db.transaction() as s:
                await s.execute(text("""INSERT INTO workbench.user_roles(nt,role,update_nt)
                    VALUES('super',0,'fixture'),('admin',1,'fixture')"""))
            app=create_v23_app(db,origin="http://127.0.0.1",identity=identity,
                routers=[create_metadata_router(db,identity),create_team_router(db,identity)])
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1") as client:
                async def post(path,body=None,*,token="admin",code=0):
                    response=await client.post(WORKBENCH+path,json={} if body is None else body,
                        headers={"Authorization":"Bearer "+token,"X-Role":"0"})
                    envelope=response.json()
                    assert response.status_code==200 and envelope["code"]==code,(path,response.status_code,envelope)
                    assert isinstance(envelope["message"],str)
                    if code:
                        assert envelope["data"] is None
                    return envelope["data"]

                for token in ("admin","super"):
                    assert (await post("/access/context",token=token))["workspaces"]==[]
                    result=await post("/team/list",token=token)
                    assert result["items"]==[] and result["total"]==0
                await post("/team/list",token="outsider",code=403)
                async with db.transaction() as s:
                    await s.execute(text("""INSERT INTO workbench.team_workspaces
                       (id,official_team_id,team_name,members,update_nt)
                       VALUES(:a,'Team-A','Fixture Team Alpha',
                           jsonb_build_array(jsonb_build_object('nt','member','username','Tester'),
                                             jsonb_build_object('nt','other','username',NULL)),'fixture'),
                         (:b,'Team-B','Fixture Team Beta','[]','fixture'),
                         (:empty,'Team-C','Retained empty team','[]','fixture')"""),{"a":a,"b":b,"empty":empty})
                first_page=await post("/team/list",{"keyword":"Fixture Team","page":1,"pageSize":1})
                second_page=await post("/team/list",{"keyword":"Fixture Team","page":2,"pageSize":1},token="super")
                assert first_page["total"]==second_page["total"]==2
                assert first_page["page"]==1 and second_page["page"]==2
                assert first_page["pageSize"]==second_page["pageSize"]==1
                assert {first_page["items"][0]["id"],second_page["items"][0]["id"]}=={str(a),str(b)}
                retained=await post("/team/list",{"keyword":"Team-C"})
                assert retained["total"]==1 and retained["items"][0]["members"]==[]
                assert (await post("/team/list",{"keyword":"nothing"}))["total"]==0
                assert (await post("/team/list",{"keyword":"%"}))["total"]==0
                assert (await post("/team/list",{"keyword":"MEMBER"}))["total"]==1
                beyond=await post("/team/list",{"page":99,"pageSize":1})
                assert beyond["items"]==[] and beyond["total"]==3
                for invalid in ({"page":0},{"pageSize":101},{"page":True},{"keyword":"invalid\x00"}):
                    await post("/team/list",invalid,code=422)
                result=await post("/team/list",{"keyword":"Team-A"})
                assert result["total"]==1
                team=result["items"][0]
                assert set(team)=={"id","teamId","teamName","memberNt","members","readOnly","createTime","updateTime","updateNt"}
                assert UUID(team["id"])==a and team["teamId"]=="Team-A"
                assert team["teamName"]=="Fixture Team Alpha" and team["readOnly"] is False
                assert set(team["memberNt"])=={"member","other"}
                assert team["members"]==[{"nt":"member","username":"Tester"},{"nt":"other","username":None}]
                assert team["createTime"] and team["updateTime"] and team["updateNt"]=="fixture"
                member=await post("/access/context",token="member")
                assert member["activeWorkspaceId"]==str(a) and member["permissions"]["canEdit"]
                freeze={"id":str(a),"expectedUpdateTime":team["updateTime"],"expectedReadOnly":False,"readOnly":True}
                await post("/team/set-readonly",freeze,token="member",code=403)
                await post("/team/set-readonly",{**freeze,"id":str(uuid4())},code=404)
                for invalid in (
                    {**freeze,"readOnly":"true"},{**freeze,"expectedReadOnly":"false"},
                    {**freeze,"expectedUpdateTime":"not-timestamp"},{**freeze,"id":"wrong"},
                    {**freeze,"memberNt":["intruder"]},{**freeze,"teamName":"Unrequested"},
                ):
                    await post("/team/set-readonly",invalid,code=422)
                for path in ("/team/create","/team/update","/team/delete"):
                    response=await client.post(WORKBENCH+path,json={},headers={"Authorization":"Bearer super"})
                    assert response.status_code==404
                current=await post("/team/set-readonly",freeze)
                assert current["readOnly"] is True and current["createTime"]==team["createTime"]
                assert current["updateNt"]=="admin" and current["updateTime"]>team["updateTime"]
                assert current["teamName"]==team["teamName"] and current["members"]==team["members"]
                member=await post("/access/context",token="member")
                assert member["permissions"]["canRead"] and not member["permissions"]["canEdit"]
                await post("/team/set-readonly",freeze,code=409)
                no_op=await post("/team/set-readonly",{**freeze,"expectedUpdateTime":current["updateTime"],
                    "expectedReadOnly":True},token="super")
                assert no_op==current
                # Two valid admins racing the same timestamp must not both mutate.
                unfreeze={"id":str(a),"expectedUpdateTime":current["updateTime"],"expectedReadOnly":True,"readOnly":False}
                async def race(token):
                    return await client.post(WORKBENCH+"/team/set-readonly",json=unfreeze,
                        headers={"Authorization":"Bearer "+token})
                results=await asyncio.gather(race("admin"),race("super"))
                assert sorted(r.json()["code"] for r in results)==[0,409]
                latest=next(r.json()["data"] for r in results if r.json()["code"]==0)
                assert latest["readOnly"] is False and latest["updateTime"]>current["updateTime"]
                assert latest["updateNt"] in ("admin","super")
                assert (await post("/access/context",token="member"))["permissions"]["canEdit"]
                # A reviewed external roster metadata change updates the same CAS timestamp.
                async with db.transaction() as s:
                    await s.execute(text("""UPDATE workbench.team_workspaces
                        SET update_time=clock_timestamp(),update_nt='roster' WHERE id=:id"""),{"id":a})
                await post("/team/set-readonly",{**freeze,"expectedUpdateTime":latest["updateTime"]},code=409)
                assert (await post("/team/list",{"keyword":"Team-A"}))["items"][0]["readOnly"] is False
                second=(await post("/team/list",{"keyword":"Team-B"}))["items"][0]
                updated=await post("/team/set-readonly",{"id":str(b),"expectedUpdateTime":second["updateTime"],
                    "expectedReadOnly":False,"readOnly":True},token="super")
                assert updated["members"]==[] and updated["memberNt"]==[]
                assert updated["updateNt"]=="super" and updated["readOnly"] is True
                with psycopg.connect(dsn) as conn:
                    assert conn.execute("""SELECT official_team_id,team_name,members,read_only
                        FROM workbench.team_workspaces WHERE id=%s""",(a,)).fetchone()==(
                            "Team-A","Fixture Team Alpha",[{"nt":"member","username":"Tester"},{"nt":"other","username":None}],False)
        finally:
            await db.dispose()
    asyncio.run(scenario())
