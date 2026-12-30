"""Real PG + MinIO admin collection and soft-delete retention."""

import asyncio
import hashlib
import io
import json
import os
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest
import trimesh
from minio import Minio
from PIL import Image
from sqlalchemy import text
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app
from workshop_api.db import WorkbenchDatabase
from workshop_api.object_store import WorkbenchObjectStore
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.platform.roles import create_role_router
from workshop_api.platform.teams import create_team_router


def test_real_pg_minio_admin_collection(dsn):
    endpoint = os.getenv("WORKSHOP_V23_TEST_S3_ENDPOINT")
    if not endpoint:
        pytest.skip("Disposable MinIO required.")
    parsed = urlsplit(endpoint)
    assert (
        parsed.hostname in {"127.0.0.1", "::1"}
        and parsed.scheme == "http"
        and not parsed.path.strip("/")
    )
    user = os.environ["WORKSHOP_V23_TEST_S3_USER"]
    password = os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"]
    bucket = "workbench-122-" + uuid4().hex
    client = Minio(parsed.netloc, access_key=user, secret_key=password, secure=False)
    client.make_bucket(bucket)
    keys = []
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        asset = uuid4()
        store = WorkbenchObjectStore.configure(
            endpoint=endpoint,
            bucket=bucket,
            access_key=user,
            secret_key=password,
            region="us-east-1",
            allow_loopback_http=True,
        )
        model = trimesh.creation.box().export(file_type="glb")
        png = io.BytesIO()
        Image.new("RGB", (512, 360), (25, 45, 70)).save(png, format="PNG")

        async def desc(name, data, media):
            key = f"robotic_workshop/3d_workbench/TEAM1/assets/{asset}/{name}"
            keys.append(key)
            etag = await store.put_bytes(bucket, key, data, media)
            return dict(
                key=key,
                bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                contentType=media,
                etag=etag,
            )

        manifest = {
            "model": await desc("model.glb", model, "model/gltf-binary"),
            "views": {
                v: await desc(v + ".png", png.getvalue(), "image/png")
                for v in ("front", "back", "left", "right", "top", "bottom", "iso")
            },
            "extras": [],
            "dependencies": [],
        }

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
                VALUES(:id,'SINGLE-test','upload','single','glb',:bucket,CAST(:m AS jsonb),'saved','someone-else','seed')"""),
                {"id": asset, "m": json.dumps(manifest), "bucket": bucket},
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
                create_metadata_router(db, identity, store),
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
                    assert zipped.read("model.glb") == model
                    assert "export-status.json" not in zipped.namelist()
                # A missing display-only preview does not render the original
                # model inaccessible to an authorized collector.
                missing_iso = manifest["views"]["iso"]["key"]
                await store.delete(bucket, missing_iso)
                partial = await call(
                    c, "admin", "asset/download",
                    {"assetId": str(asset), "expectedRevision": 1}, "TEAM1",
                )
                assert partial.headers["content-type"] == "application/zip"
                with ZipFile(io.BytesIO(partial.content)) as zipped:
                    assert zipped.read("model.glb") == model
                    assert "previews/iso.png" not in zipped.namelist()
                    assert json.loads(zipped.read("export-status.json"))["unavailablePreviews"] == ["previews/iso.png"]
                await store.put_bytes(bucket, missing_iso, png.getvalue(), "image/png")
                assert (await call(c, "admin", "role/list", {})).json()["data"]["items"][0][
                    "nt"
                ] == "admin"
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
        for descriptor in [manifest["model"], *manifest["views"].values()]:
            await store.verify(
                bucket,
                descriptor["key"],
                descriptor["sha256"],
                descriptor["bytes"],
                descriptor["contentType"],
            )
        await store.aclose()

    try:
        asyncio.run(scenario())
    finally:
        for key in keys:
            client.remove_object(bucket, key)
        client.remove_bucket(bucket)
