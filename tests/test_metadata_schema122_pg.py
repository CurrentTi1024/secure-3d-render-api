"""Actual PostgreSQL metadata typed configuration and runtime concurrency gates."""

import asyncio
from uuid import uuid4

import httpx
from sqlalchemy import text
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app
from workshop_api.db import WorkbenchDatabase
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router


def test_config_runtime_typed_cas(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)

        async def verify(token):
            return (
                OfficialClaims(token, f"fixture:{token}")
                if token in {"admin", "member"}
                else None
            )

        async with db.transaction() as tx:
            await tx.execute(
                text("""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                VALUES ('TEAM1','fixture','[{"nt":"member","username":"Member"}]','seed')""")
            )
            await tx.execute(
                text(
                    "INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES ('admin','admin',0,'seed')"
                )
            )
        identity = OfficialIdentityAdapter(db, verify)
        app = create_workbench_app(
            db,
            origin="https://workbench.invalid",
            identity=identity,
            routers=[create_metadata_router(db, identity)],
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://workbench.invalid"
            ) as c:

                async def call(route, body, actor="admin"):
                    response = await c.post(
                        "/api/workbench/v1/" + route,
                        json=body,
                        headers={"Authorization": f"Bearer {actor}", "X-Team-Id": "TEAM1"},
                    )
                    return response.json()

                create = {
                    "group": "vendor",
                    "key": "new-fixture-vendor",
                    "value": "Fixture Vendor",
                    "sortOrder": 10,
                    "active": True,
                    "requestId": str(uuid4()),
                }
                result = await call("config/upsert", create)
                assert result["code"] == 0, result
                original = result["data"]
                assert (
                    original["value"] == "Fixture Vendor"
                    and original["id"] == create["requestId"]
                )
                assert (await call("config/upsert", create))["data"] == original
                assert (await call("config/upsert", {**create, "value": "Different"}))[
                    "code"
                ] == 409
                assert (
                    await call(
                        "config/upsert", {**create, "requestId": str(uuid4()), "value": True}
                    )
                )["code"] == 422
                assert (
                    await call(
                        "config/upsert", {**create, "requestId": str(uuid4())}, actor="member"
                    )
                )["code"] == 403
                assert (
                    await call(
                        "config/query",
                        {"group": "vendor", "keyword": "Fixture Vendor"},
                        actor="member",
                    )
                )["data"]["items"][0]["id"] == original["id"]
                update = {
                    **create,
                    "id": original["id"],
                    "value": "Renamed Vendor",
                    "expectedUpdatedAt": original["updatedAt"],
                    "requestId": str(uuid4()),
                }
                updated = (await call("config/upsert", update))["data"]
                assert updated["displayName"] == "Renamed Vendor"
                assert (await call("config/upsert", update))["code"] == 409
                assert (
                    await call(
                        "config/delete",
                        {
                            "id": original["id"],
                            "expectedUpdatedAt": updated["updatedAt"],
                            "requestId": str(uuid4()),
                        },
                    )
                )["code"] == 0
                assert (
                    await call(
                        "config/query",
                        {"group": "vendor", "keyword": "Renamed Vendor"},
                        actor="member",
                    )
                )["data"]["total"] == 0
                runtime = (await call("runtime/query", {}))["data"]["items"]
                image = next(r for r in runtime if r["scope"] == "image_video")
                rbody = {
                    "scope": "image_video",
                    "expectedUpdatedAt": image["updatedAt"],
                    "changes": {"maxActive": 2, "workerMaxActive": 1},
                    "requestId": str(uuid4()),
                }
                out = await call("runtime/update", rbody)
                assert out["code"] == 0 and out["data"]["maxActive"] == 2
                assert (await call("runtime/update", rbody))["code"] == 409
                assert (await call("runtime/update", {**rbody, "scope": "text"}))["code"] == 422
                assert (
                    await call("runtime/update", {**rbody, "changes": {"maxActive": True}})
                )["code"] == 422
        await db.dispose()

    asyncio.run(scenario())
