"""Production API middleware + authoritative PG roster eligibility."""
import asyncio
from uuid import uuid4

import httpx
from sqlalchemy import text
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn

from workshop_api.app import create_v23_app, identity_dependency
from workshop_api.db import V23Database
from workshop_api.generation_routes import generation_v23_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router


def test_real_pg_default_eligibility_and_direct_api_gate(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        a, b, c, inactive = [uuid4() for _ in range(4)]
        claims = {
            "member": OfficialClaims("member", False, ("C",), "C"),
            "no-team": OfficialClaims("no-team", False, ("A",), "A"),
            "inactive": OfficialClaims("inactive", False),
            "admin": OfficialClaims("admin", True),
            "own-admin": OfficialClaims("own-admin", True),
        }

        async def verify(token):
            return claims.get(token)

        identity = OfficialIdentityAdapter(db, verify)
        routes = [create_metadata_router(db, identity),
                  generation_v23_router(None, identity_dependency(identity))]
        app = create_v23_app(db, origin="http://127.0.0.1", identity=identity, routers=routes)
        try:
            async with db.transaction() as s:
                for wid, tid, name, members, active in (
                    (b, "B", "First display", ["member", "own-admin"], True),
                    (a, "A", "Last display", ["member"], True),
                    (c, "C", "Private", [], True),
                    (inactive, "0", "Inactive", ["inactive", "member"], False),
                ):
                    await s.execute(
                        text("""INSERT INTO workshop.team_workspaces
                        (id,official_team_id,team_name,member_nt,is_active,roster_revision)
                        VALUES(:id,:tid,:name,:members,:active,1)"""),
                        dict(id=wid, tid=tid, name=name, members=members, active=active),
                    )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as client:
                async def post(path, actor, body=None, selection=None, expected=None, code=0):
                    headers = {"Authorization": "Bearer " + actor}
                    if selection:
                        headers["X-Workspace-Id"] = str(selection)
                    if expected:
                        headers["X-Expected-Workspace-Id"] = str(expected)
                    res = await client.post("/api/v1/" + path, json=body or {}, headers=headers)
                    assert res.status_code == 200 and res.json()["code"] == code, (path, res.text[:250])
                    return res.json()["data"]

                member = await post("access/context", "member")
                assert member["activeWorkspaceId"] == str(a)
                assert [r["id"] for r in member["workspaces"]] == [str(a), str(b)]
                assert (await post("access/context", "member", selection=b))["activeWorkspaceId"] == str(b)
                await post("access/context", "member", selection=c, code=403)
                await post("access/context", "member", selection=inactive, code=403)
                assert (await post("access/context", "admin"))["activeWorkspaceId"] == str(a)
                assert (await post("access/context", "own-admin"))["activeWorkspaceId"] == str(b)
                admin = await post("access/context", "admin", selection=c)
                assert admin["permissions"] == dict(canRead=True, canEdit=True, canSubmitRegistration=False)
                assert len(admin["workspaces"]) == 3
                assert (await post("asset/list", "member", {"scope":"library"}))["items"] == []
                assert (await post("config/query", "member", {"group":"vendor"}))["items"] is not None
                for actor in ("no-team", "inactive"):
                    context = await post("access/context", actor)
                    assert context["workspaces"] == [] and context["activeWorkspaceId"] is None
                    assert await post("access/context", actor, selection=a) == context
                    assert context["permissions"] == dict(canRead=False, canEdit=False, canSubmitRegistration=False)
                    assert not context["libraryAdmin"] and not context["features"]["surfaceCut"]
                    for path, body in (
                        ("asset/list", {"scope":"library"}),
                        ("asset/list", {"scope":"single"}),
                        ("asset/detail", {"assetId":str(a),"source":"library"}),
                        ("asset/preview", {"assetId":str(a),"source":"library","view":"iso"}),
                        ("config/query", {"group":"vendor"}),
                        ("job/list", {}),
                        ("job/text-create", {}),
                        ("editor/frame", {}),
                        ("asset/import", {}),
                        ("library/upload", {}),
                    ):
                        await post(path, actor, body, code=403)
                # When current default is removed, guarded pending operations must
                # fail instead of silently targeting the newly chosen team.
                async with db.transaction() as s:
                    await s.execute(text("UPDATE workshop.team_workspaces SET is_active=false WHERE id=:id"), {"id": a})
                await post("access/context", "member", expected=a, code=409)
                assert (await post("access/context", "member"))["activeWorkspaceId"] == str(b)
                async with db.transaction() as s:
                    await s.execute(text("UPDATE workshop.team_workspaces SET is_active=false"))
                context = await post("access/context", "admin")
                assert not context["permissions"]["canRead"] and not context["libraryAdmin"]
                await post("asset/list", "admin", {"scope":"library"}, code=403)
        finally:
            await db.dispose()

    asyncio.run(scenario())
