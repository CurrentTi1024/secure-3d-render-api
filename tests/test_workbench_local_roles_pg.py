"""Local PostgreSQL role and controlled cutover integration tests."""
import asyncio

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
from workshop_api.platform.roles import create_role_router


def test_role_cutover_requires_verified_backup_and_never_promotes(dsn, monkeypatch):
    alembic(dsn, "upgrade", "0011_admin_readonly_bypass")
    with psycopg.connect(dsn) as conn:
        conn.execute("""INSERT INTO workshop.workspace_role_grants(nt,role,granted_by,granted_at)
            VALUES ('old-admin','admin','test','2020-01-01T00:00:00Z')""")
        conn.execute("""INSERT INTO workshop.team_workspaces(official_team_id,team_name,member_nt,roster_revision)
            VALUES ('team-a','team-a',ARRAY['member'],1)""")
    result = alembic(dsn, "upgrade", "head", ok=False)
    assert result.returncode != 0 and "verify external backup" in result.stderr
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM workshop.workspace_role_grants").fetchone() == (1,)
        assert conn.execute("SELECT to_regnamespace('workbench')").fetchone() == (None,)
    monkeypatch.setenv("WORKBENCH_ROLE_CUTOVER_BACKUP_CONFIRMED", "1")
    monkeypatch.setenv("WORKBENCH_ROLE_CUTOVER_DRAIN_CONFIRMED", "1")
    monkeypatch.setenv("WORKBENCH_ROLE_CUTOVER_BACKUP_REF", "synthetic-test")
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT to_regnamespace('workshop')").fetchone() == (None,)
        assert conn.execute("SELECT count(*) FROM workbench.user_roles").fetchone() == (0,)
        assert conn.execute("SELECT official_team_id FROM workbench.team_workspaces").fetchone() == ("team-a",)
        assert conn.execute("SELECT workbench.valid_view_keys('{}'::jsonb,'m')").fetchone() == (False,)
    result = alembic(dsn, "downgrade", "0011_admin_readonly_bypass", ok=False)
    assert result.returncode != 0 and "irreversible" in result.stderr


def test_global_role_http_without_workspace_and_stale_regrant(dsn):
    alembic(dsn, "upgrade", "head")
    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        async def verified(token):
            return OfficialClaims(token, "id-"+token, "Name", "D1", "Department")
        identity = OfficialIdentityAdapter(db,verified)
        try:
            await db.check_schema()
            async with db.transaction() as s:
                await s.execute(text("""INSERT INTO workbench.user_roles(nt,role,update_nt)
                    VALUES ('super',0,'dba'),('admin',1,'dba')"""))
            app = create_v23_app(db, origin="http://127.0.0.1", identity=identity,
                              routers=[create_metadata_router(db,identity),create_role_router(db,identity)])
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://127.0.0.1") as client:
                async def post(path,token="super",body=None):
                    return await client.post(WORKBENCH+path, json={} if body is None else body,
                                             headers={"Authorization":"Bearer "+token,"x-role":"0"})
                c=(await post("/access/context")).json()["data"]
                assert c["isSuperAdmin"] is True and c["role"]==0 and c["workspaces"]==[]
                assert c["actorUserId"]=="id-super" and c["actorDepartmentId"]=="D1"
                assert (await post("/role/list","admin")).json()["code"]==403
                assert (await post("/role/list","member")).json()["code"]==403
                assert (await post("/role/create",body={"nt":"other","role":0})).json()["code"]==422
                assert len((await post("/role/list")).json()["data"]["items"])==2
                first=(await post("/role/create",body={"nt":"new"})).json()["data"]
                assert first["role"]==1 and first["updateNt"]=="super"
                assert (await post("/role/create",body={"nt":"new"})).json()["code"]==409
                assert (await post("/access/context","new")).json()["data"]["role"]==1
                assert (await post("/role/delete",body={"nt":"super","expectedCreateTime":first["createTime"]})).json()["code"]==403
                old={"nt":"new","expectedCreateTime":first["createTime"]}
                assert (await post("/role/delete",body=old)).json()["data"]["deleted"] is True
                newer=(await post("/role/create",body={"nt":"new"})).json()["data"]
                assert newer["createTime"]!=first["createTime"]
                assert (await post("/role/delete",body=old)).json()["code"]==409
                assert (await post("/role/delete",body={"nt":"new","expectedCreateTime":newer["createTime"]})).json()["code"]==0
                assert (await post("/access/context","new")).json()["data"]["role"] is None
                assert (await client.post("/api/v1/access/context",json={})).status_code==404
        finally:
            await db.dispose()
    asyncio.run(scenario())
