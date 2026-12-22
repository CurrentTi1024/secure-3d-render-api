"""Native synthetic imports through staged HTTP, PostgreSQL, Render and controlled S3."""

import asyncio
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from test_generation_queue_pg import change
from test_postgresql_expand import alembic
from test_robot_library_import import render_client  # noqa: F401
from test_robot_library_s3 import MemorySDK
from test_stage_app_pg import ORIGIN

from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.robot_library_upload import RobotStorageConflict
from workshop_api.routes.generation_reads import VerifiedReader, generation_read_workspace
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope
from workshop_api.routes.saved_assets import saved_assets_router
from workshop_api.routes.team_import import create_team_import_router
from workshop_api.stage_app import create_stage_app
from workshop_api.team_import import TeamImportS3Store, TeamModelImporter, import_prefix

pytest_plugins = ("test_postgresql_expand",)


def test_team_import_storage_does_not_accept_other_workshop_namespaces():
    async def run():
        sdk = MemorySDK()
        store = TeamImportS3Store(sdk, bucket="private-team-assets")
        try:
            for path in (
                f"robotic_workshop/workspaces/{uuid4()}/assets/{uuid4()}/model.glb",
                f"robotic_workshop/robot_library/vendor/category/{uuid4()}/model.glb",
                f"robotic_workshop/workspaces/{uuid4()}/assets/{uuid4()}/import/../model.glb",
            ):
                with pytest.raises(RobotStorageConflict):
                    await store.create_or_same(bucket="private-team-assets", key=path, data=b"body",
                                               content_type="model/gltf-binary")
            assert not sdk.objects
            await store.assert_ready()
            assert list(sdk.objects) == [("private-team-assets",
                                         "robotic_workshop/workspaces/_import-readiness/v1.json")]
        finally:
            assert await store.aclose()

    asyncio.run(run())


def test_team_import_native_scope_retry_and_opaque_assembly(db_urls, render_client):  # noqa: F811
    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    adapter, fixtures = render_client
    team_a, team_b = uuid4(), uuid4()
    for ident, name in ((team_a, "a"), (team_b, "b")):
        change(dsn, "INSERT INTO team_workspaces VALUES (%s, 'contest', %s, now())", ident, name)
    db = AsyncDatabase(url, DatabaseProfile(pool_size=2, max_overflow=0), allow_local_plaintext=True)

    class RecoveringSDK(MemorySDK):
        interrupted = True

        def put_object(self, **kwargs):
            if self.interrupted and kwargs["Key"].endswith("/right.png"):
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 503},
                                   "Error": {"Code": "ServiceUnavailable"}}, "PutObject")
            return super().put_object(**kwargs)

    active_team, signed_in = "a", False

    async def reader():
        return (VerifiedReader("contest", active_team, frozenset({active_team}))
                if signed_in else None)

    async def editor():
        return (VerifiedEditor("contest", "owner", active_team, frozenset({active_team}))
                if signed_in else None)

    sdk = RecoveringSDK()
    bucket = "private-team-assets"
    private = TeamImportS3Store(sdk, bucket=bucket)
    service = TeamModelImporter(db, bucket=bucket, storage=private, validator=adapter)
    reading = generation_read_workspace(db, reader)
    editing = generation_editor_scope(db, editor)
    routers = (create_team_import_router(db, service, private, reading, editing),
               saved_assets_router(db, reading, editing))
    app = create_stage_app(db, origin=ORIGIN, verified_reader=reader, verified_editor=editor,
                           additional_routers=routers, enable_team_import=True)
    base = "/api/assets/v1/"
    request_id, single_id = uuid4(), uuid4()
    original = (fixtures / "fixture.7z").read_bytes()

    try:
        with TestClient(app, headers={"x-workshop": "1", "origin": ORIGIN}) as web:
            def upload(code=0, status=200, ident=request_id, kind="assembly", team=None,
                       name="機台組裝.7z", content=original):
                endpoint = base + "import" + (f"?teamId={team}" if team else "")
                response = web.post(endpoint, data={"request_id": str(ident), "kind": kind,
                                                    "model_name": name},
                                    files={"model": ("任意檔名.7z", content)})
                assert response.status_code == status, response.text
                assert response.json()["code"] == code, response.text
                return response.json()["data"]

            def models(kind):
                return web.post(base + "list", json={"kind": kind}).json()["data"]["items"]

            upload(401, 401)
            signed_in = True
            upload(403, team="b")
            upload(422, name="ASSEMBLY-fixed")
            upload(422, name="bad:path")
            upload(503, 503)
            assert not models("assembly")
            assert change(dsn, "SELECT state,preview_status FROM assets WHERE id=%s", request_id) == [
                ("staging", "absent")
            ]
            prefix = import_prefix(team_a, request_id)
            assert sdk.objects[bucket, f"{prefix}/model.7z"][0] == original
            sdk.interrupted = False
            saved = upload()
            assert saved["modelName"] == "ASSEMBLY-機台組裝" and saved["kind"] == "assembly"
            assert saved["source"] == "upload" and saved["format"] == "7z"
            assert [item["id"] for item in models("assembly")] == [str(request_id)]
            assert upload() == saved
            upload(409, kind="single")
            single = upload(ident=single_id, kind="single", name="Machine",
                            content=(fixtures / "fixture.glb").read_bytes())
            assert single["modelName"] == "SINGLE-Machine"
            assert [item["id"] for item in models("single")] == [str(single_id)]
            args = {"assetId": str(request_id), "view": "right"}
            png = web.post(base + "import-preview", json=args)
            assert png.headers["content-type"] == "image/png"
            assert png.content == sdk.objects[bucket, f"{prefix}/previews/right.png"][0]
            active_team = "b"
            assert not models("assembly")
            assert web.post(base + "import-preview", json=args).json()["code"] == 404
            upload(409)
            active_team = "a"
            assert web.post(base + "delete", json={"assetId": str(request_id)}).json()["code"] == 0
            assert web.post(base + "import-preview", json=args).json()["code"] == 404
            upload(409)
            assert sdk.objects[bucket, f"{prefix}/model.7z"][0] == original
    finally:
        assert asyncio.run(private.aclose())
