# ruff: noqa: E402
import asyncio
import hashlib
import io
import json
from uuid import uuid4

import httpx
import pytest

pytest.importorskip("boto3")

from botocore.response import StreamingBody
from botocore.stub import Stubber
from test_generation_queue_pg import change, prepare
from test_normalized_assembly_pg import instance, scene, seed

from workshop_api.assembly_sources import ScopedAssemblySources, TeamGeometryStore
from workshop_api.atomic_s3 import S3Limits, sdk_client
from workshop_api.db import AsyncDatabase
from workshop_api.generated_delivery import VIEWS
from workshop_api.normalized_assembly import NormalizedAssembly, RigProfile
from workshop_api.robot_library_s3 import RobotLibraryS3Store
from workshop_api.routes.assembly_open import assembly_open_router
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope

pytest_plugins = ("test_postgresql_expand",)


def test_open_canonical_scoped_and_retains_unlisted_and_deleted_sources(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    from workshop_api.main import create_app

    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, other, ident = (uuid4() for _ in range(5))
    seed(dsn, workspace, other, model, foreign, robot)
    bucket = "private-test"
    model_base = f"robotic_workshop/robot_library/acme/arm/{robot}"
    change(dsn, "UPDATE robot_library_assets SET model_key=%s WHERE id=%s", model_base+"/model.urdf", robot)
    manifest = scene(
        instance("arm", robot, "library", joints={"axis": 0.5}),
        instance("part", model, parentId="arm", linkId="flange", positionMm=[2, 5, 8]),
    )
    metadata = json.dumps({
        "format": "urdf", "render_model": "render.glb", "rig": {
            "links": ["flange"], "controls": [
                {"name": "axis", "type": "revolute", "lower": -1, "upper": 1, "default": 0},
            ],
        },
    }).encode()
    record = json.dumps({
        "format": "urdf", "model": "b"*64, "previews": {v: "c"*64 for v in VIEWS},
        "render_artifacts": {"render.glb": "d"*64,
                             "render-metadata.json": hashlib.sha256(metadata).hexdigest()},
    }).encode()

    def client():
        return sdk_client(endpoint="http://127.0.0.1:1", access_key="test-access",
                          secret_key="test-secret", region="us-east-1", limits=S3Limits(),
                          allow_loopback_http=True)

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        team_client, catalog_client = client(), client()
        team, catalog = TeamGeometryStore(team_client, bucket=bucket), RobotLibraryS3Store(
            catalog_client, bucket=bucket,
        )
        repo = NormalizedAssembly(db, bucket=bucket)
        selected = VerifiedEditor("event", "actor", "team", frozenset({"team"}))

        async def verified():
            return selected

        async def source_factory(*, workspace_id, actor_id):
            async def auth(candidate):
                return candidate == workspace_id == workspace and actor_id == "actor"
            return ScopedAssemblySources(
                db, workspace_id=workspace_id, authorize=auth, team_store=team, catalog_store=catalog,
            )

        def add(stub, path, raw, media="application/json"):
            source = io.BytesIO(raw)
            stub.add_response("get_object", {
                "ContentLength": len(raw), "ContentType": media,
                "ResponseMetadata": {"HTTPStatusCode": 200}, "Body": StreamingBody(source, len(raw)),
            }, expected_params={"Bucket": bucket, "Key": path})
            return source

        try:
            staged = await repo.reserve(
                workspace_id=workspace, actor_id="actor", assembly_id=ident, name="fixture",
                manifest=manifest, profiles={
                    ("library", robot): RigProfile("b"*64, frozenset({"flange"}), {"axis": (-1, 1)}),
                },
            )
            key = f"robotic_workshop/workspaces/{workspace}/assets/{ident}/assembly.json"
            change(dsn, "UPDATE assets SET state='saved' WHERE id=%s", ident)
            change(dsn, "UPDATE assets SET deleted_at=now() WHERE id=%s", model)
            change(dsn, "UPDATE robot_library_assets SET status='unlisted' WHERE id=%s", robot)
            app = create_app()
            assert not any(r.path == "/api/assemblies/v1/open" for r in app.routes)
            app.include_router(assembly_open_router(
                repo, editor_scope=generation_editor_scope(db, verified),
                source_factory=source_factory, manifest_reader=team,
            ))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as web:
                uri = "/api/assemblies/v1/open"
                body = {"assetId": str(ident)}
                with Stubber(team_client) as s3, Stubber(catalog_client) as lib:
                    assert (await web.post(uri+"?teamId=other", json=body)).json()["code"] == 403
                    selected = VerifiedEditor("event", "actor", "other", frozenset({"other"}))
                    assert (await web.post(uri, json=body)).json()["code"] in (403, 404)
                    selected = VerifiedEditor("event", "actor", "team", frozenset({"team"}))
                    raw = staged.manifest_bytes
                    corrupt = add(s3, key, b"X" + raw[1:])
                    assert (await web.post(uri, json=body)).json()["code"] == 404
                    assert corrupt.closed
                    add(s3, key, raw)
                    add(lib, model_base+"/manifest.json", record)
                    add(lib, model_base+"/render-metadata.json", metadata)
                    opened = (await web.post(uri, json=body)).json()["data"]
                    assert opened == {"assetId": str(ident), "manifest": manifest.model_dump(mode="json")}
                    change(dsn, "UPDATE assets SET deleted_at=now() WHERE id=%s", ident)
                    assert (await web.post(uri, json=body)).json()["code"] == 404
                    s3.assert_no_pending_responses()
                    lib.assert_no_pending_responses()
        finally:
            await team.aclose()
            await catalog.aclose()
            await db.dispose()

    asyncio.run(run())
