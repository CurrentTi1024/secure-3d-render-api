"""Active HTTP boundary on actual PG; synthetic SSO and storage."""

import asyncio
import hashlib
import io
import json
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import httpx
from sqlalchemy import text
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app
from workshop_api.db import WorkbenchDatabase
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.platform.roles import create_role_router
from workshop_api.platform.teams import create_team_router


def test_team_scope_delete_and_admin_collection(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        asset = uuid4()
        objects = {}

        def desc(key, data, media):
            objects[key] = SimpleNamespace(data=data, content_type=media)
            return dict(
                key=key,
                bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                contentType=media,
                etag="synthetic",
            )

        manifest = {
            "model": desc("fixture/model.glb", b"synthetic-model", "model/gltf-binary"),
            "views": {
                v: desc(f"fixture/{v}.png", v.encode(), "image/png")
                for v in ("front", "back", "left", "right", "top", "bottom", "iso")
            },
            "extras": [],
            "dependencies": [],
        }

        class Store:
            bucket = "fixture-bucket"

            async def get(self, bucket, key, limit):
                assert bucket == self.bucket and len(objects[key].data) <= limit
                return objects[key]

        async def verify(token):
            return (
                OfficialClaims(token, f"fixture:{token}")
                if token in {"member", "outsider", "admin"}
                else None
            )

        async with db.transaction() as s:
            await s.execute(
                text("""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
               VALUES ('TEAM1','A','[{"nt":"member","username":"Member"}]','seed'),
               ('TEAM2','B','[{"nt":"outsider","username":"Outside"}]','seed')""")
            )
            await s.execute(
                text(
                    "INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES ('admin','admin',0,'seed')"
                )
            )
            await s.execute(
                text("""INSERT INTO workbench.assets(id,name,source,kind,format,bucket,file_manifest,state,created_by,updated_by)
                VALUES(:id,'SINGLE-test','upload','single','glb','fixture-bucket',CAST(:m AS jsonb),'saved','someone-else','seed')"""),
                {"id": asset, "m": json.dumps(manifest)},
            )
            await s.execute(
                text(
                    "INSERT INTO workbench.team_assets(team_id,asset_id,updated_by) VALUES ('TEAM1',:id,'seed')"
                ),
                {"id": asset},
            )
        identity = OfficialIdentityAdapter(db, verify)
        app = create_workbench_app(
            db,
            origin="https://workbench.invalid",
            identity=identity,
            routers=[
                create_metadata_router(db, identity, Store()),
                create_team_router(db, identity),
                create_role_router(db, identity),
            ],
        )

        async def call(client, actor, route, body, team=None):
            headers = {"Authorization": f"Bearer {actor}"}
            if team:
                headers["X-Team-Id"] = team
            return await client.post("/api/workbench/v1/" + route, json=body, headers=headers)

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://workbench.invalid"
            ) as c:
                context = (await call(c, "member", "access/context", {})).json()["data"]
                assert context["activeTeamId"] == "TEAM1" and "activeWorkspaceId" not in context
                assert context["features"] == {"surfaceCut":False,"multiImageGeneration":True,"multiImageMaxImages":16,"multiImageMaxBytes":104857600}
                body = {"assetId": str(asset), "requestId": str(uuid4()), "expectedRevision": 0}
                assert (await call(c, "outsider", "asset/delete", body)).json()["code"] == 404
                assert (await call(c, "outsider", "asset/delete", body, "TEAM1")).json()[
                    "code"
                ] == 403
                result = (await call(c, "member", "asset/delete", body)).json()
                assert result["code"] == 0 and result["data"]["revision"] == 1
                assert (await call(c, "member", "asset/delete", body)).json() == result
                assert (await call(c, "member", "asset/list", {"scope": "single"})).json()[
                    "data"
                ]["total"] == 0
                assert (
                    await call(
                        c, "member", "asset/list", {"scope": "single", "includeDeleted": True}
                    )
                ).json()["code"] == 403
                item = (
                    await call(
                        c,
                        "admin",
                        "asset/list",
                        {"scope": "single", "includeDeleted": True},
                        "TEAM1",
                    )
                ).json()["data"]["items"][0]
                assert item["isDeleted"] and item["updatedBy"] == "member"
                assert (
                    await call(
                        c,
                        "member",
                        "asset/download",
                        {"assetId": str(asset), "expectedRevision": 1},
                    )
                ).json()["code"] == 403
                reply = await call(
                    c,
                    "admin",
                    "asset/download",
                    {"assetId": str(asset), "expectedRevision": 1},
                    "TEAM1",
                )
                assert reply.headers["content-type"] == "application/zip"
                with ZipFile(io.BytesIO(reply.content)) as zipped:
                    assert zipped.read("model.glb") == b"synthetic-model"
                admin_context = (await call(c, "admin", "access/context", {})).json()["data"]
                assert (admin_context["role"], admin_context["priority"], admin_context["isSuperAdmin"]) == ("admin", 0, True)
                assert context["role"] is None and context["priority"] is None
                roles = (await call(c, "admin", "role/list", {})).json()["data"]["items"]
                assert (roles[0]["nt"], roles[0]["role"], roles[0]["priority"]) == ("admin", "admin", 0)
                created = (await call(c, "admin", "role/create", {"nt": "outsider"})).json()["data"]
                assert (created["role"], created["priority"]) == ("admin", 1)
                ordinary = (await call(c, "outsider", "access/context", {})).json()["data"]
                assert ordinary["isAdmin"] and not ordinary["isSuperAdmin"] and ordinary["priority"] == 1
                assert (await call(c, "outsider", "role/list", {})).json()["code"] == 403
                assert (await call(c, "outsider", "role/create", {"nt": "member"})).json()["code"] == 403
                assert (await call(c, "admin", "role/delete", {"nt": "admin", "expectedCreatedAt": roles[0]["createdAt"]})).json()["code"] == 403
                assert (await call(c, "admin", "role/delete", {"nt": "outsider", "expectedCreatedAt": created["createdAt"]})).json()["code"] == 0
                revoked = (await call(c, "outsider", "access/context", {})).json()["data"]
                assert not revoked["isAdmin"] and revoked["role"] is None and revoked["priority"] is None
                assert {
                    x["teamId"]
                    for x in (await call(c, "admin", "team/list", {})).json()["data"]["items"]
                } == {"TEAM1", "TEAM2"}
            async with db.transaction() as s:
                record = (
                    (
                        await s.execute(
                            text(
                                "SELECT is_deleted,state,file_manifest,revision,updated_by FROM workbench.assets WHERE id=:id"
                            ),
                            {"id": asset},
                        )
                    )
                    .mappings()
                    .one()
                )
                assert (
                    record["is_deleted"]
                    and record["state"] == "saved"
                    and record["file_manifest"] == manifest
                )
                assert record["revision"] == 1 and record["updated_by"] == "member"
                assert await s.scalar(text("SELECT count(*) FROM workbench.file_ops")) == 0

    asyncio.run(scenario())
