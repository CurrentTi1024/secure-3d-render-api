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
from test_assembly_render_pg import RenderStub
from test_generation_queue_pg import change, prepare
from test_normalized_assembly_create_pg import ImmutableStub
from test_normalized_assembly_pg import instance, seed

from workshop_api.assembly_sources import ScopedAssemblySources, TeamGeometryStore
from workshop_api.atomic_s3 import S3Limits, sdk_client
from workshop_api.db import AsyncDatabase
from workshop_api.normalized_assembly import NormalizedAssembly
from workshop_api.robot_library_upload import VIEWS
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope
from workshop_api.routes.normalized_assemblies import assembly_editor_router
from workshop_api.team_import import TeamImportS3Store, import_prefix

pytest_plugins = ("test_postgresql_expand",)


class RenderWithFrame(RenderStub):
    def call(self, action, files, **options):
        if action == "frame":
            if options["points"]:
                return {"distance": 42, "rawModel": "not public"}
            return {"view": "front", "selected": options["selected"], "rawModel": "not public"}
        return super().call(action, files, **options)


def test_imported_opaque_assembly_sources_and_opt_in_http(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, team = (uuid4() for _ in range(4))
    seed(dsn, workspace, team, model, foreign, robot)
    native = b"synthetic archived URDF original"
    checksum = hashlib.sha256(native).hexdigest()
    prefix = import_prefix(workspace, model)
    change(dsn, """
        UPDATE assets SET kind='assembly',format='zip',model_key=%s,checksum=%s,size_bytes=%s
        WHERE id=%s
    """, prefix + "/model.zip", checksum, len(native), model)
    metadata = json.dumps({
        "format": "zip", "dimensions_mm": [1,2,3], "render_model": "render.glb", "rig": {
            "links": ["flange"], "controls": [{
                "name": "axis", "type": "revolute", "lower": -1, "upper": 1, "default": 0,
            }],
        },
    }).encode()
    storage_manifest = json.dumps({
        "format": "zip", "model": checksum, "previews": {v: "c"*64 for v in VIEWS},
        "render_artifacts": {"render.glb": "d"*64,
                             "render-metadata.json": hashlib.sha256(metadata).hexdigest()},
    }).encode()

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        def client():
            return sdk_client(endpoint="http://127.0.0.1:1", access_key="test-access", secret_key="test-secret",
                              region="us-east-1", limits=S3Limits(), allow_loopback_http=True)
        imported, standard = client(), client()
        team_store, import_store = TeamGeometryStore(standard, bucket="private-test"), TeamImportS3Store(
            imported, bucket="private-test",
        )
        frames, assembly_store = RenderWithFrame(), ImmutableStub()
        repo = NormalizedAssembly(db, bucket="private-test")
        selected = VerifiedEditor("event", "actor", "team", frozenset({"team"}))

        async def verified():
            return selected

        async def bound(*, workspace_id, actor_id):
            async def auth(candidate):
                return candidate == workspace_id == workspace and selected is not None and (
                    actor_id == selected.actor_id and "team" in selected.editable_team_ids
                )
            return ScopedAssemblySources(
                db, workspace_id=workspace_id, authorize=auth, team_store=team_store, catalog_store=None,
                import_store=import_store,
            )

        app = create_app()
        assert not any(r.path.startswith("/api/assemblies/") for r in app.routes)
        app.include_router(assembly_editor_router(
            repo, editor_scope=generation_editor_scope(db, verified), source_factory=bound,
            render_client=frames, store=assembly_store,
        ))
        manifest = {"schemaVersion": 1, "instances": [instance("robot", model, joints={"axis": 0.5})]}
        base = "/api/assemblies/v1"
        def reads(stub, metadata_only=False):
            for name, blob, media in [
                ("manifest.json", storage_manifest, "application/json"),
                ("render-metadata.json", metadata, "application/json"),
                ("manifest.json", storage_manifest, "application/json"),
                ("model.zip", native, "application/zip"),
            ][:2 if metadata_only else 4]:
                stub.add_response("get_object", {
                    "ResponseMetadata": {"HTTPStatusCode": 200}, "ContentType": media,
                    "ContentLength": len(blob), "Body": StreamingBody(io.BytesIO(blob), len(blob)),
                }, expected_params={"Bucket": "private-test", "Key": f"{prefix}/{name}"})

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as web:
                with Stubber(imported) as stub, Stubber(standard):
                    denied = await web.post(base + "/preview?teamId=second", json={"manifest": manifest})
                    assert denied.json()["code"] == 403
                    selected = None
                    assert (await web.post(base + "/preview", json={"manifest": manifest})).status_code == 401
                    selected = VerifiedEditor("event", "actor", "team", frozenset({"team"}))
                    reads(stub, metadata_only=True)
                    source = await web.post(base + "/source", json={
                        "source": "workspace", "assetId": str(model),
                    })
                    assert source.json()["data"] == {
                        "assetId": str(model), "source": "workspace", "dimensions_mm": [1,2,3],
                        "links": ["flange"], "controls": [{
                            "name": "axis", "type": "revolute", "lower": -1, "upper": 1, "default": 0,
                        }],
                    }
                    not_owned = await web.post(base + "/source", json={
                        "source": "workspace", "assetId": str(foreign),
                    })
                    assert not_owned.json()["code"] == 404
                    reads(stub)
                    result = await web.post(base + "/preview", json={"manifest": manifest})
                    assert set(result.json()["data"]["views"]) == set(VIEWS)
                    actual = frames.used[0]
                    assert set(actual[1].values()) == {native}
                    assert actual[2]["rigs"] == [f"workspace-{model.hex}"]
                    reads(stub)
                    picked = await web.post(base + "/frame", json={
                        "manifest": manifest, "selected": "robot", "frameSeq": 19, "view": "front",
                    })
                    assert picked.json()["data"] == {"selected": "robot", "view": "front", "frameSeq": 19}
                    reads(stub)
                    measure = await web.post(base + "/frame", json={
                        "manifest": manifest, "frameSeq": 20, "points": [[0.1, 0.2], [0.5, 0.6]],
                    })
                    assert measure.json()["data"] == {"distance": 42, "frameSeq": 20}
                    reads(stub)
                    request_id = uuid4()
                    saved = await web.post(base + "/save", json={
                        "manifest": manifest, "requestId": str(request_id), "modelName": "Station",
                    })
                    assert saved.json()["data"] == {
                        "assetId": str(request_id), "assetState": "saved", "previewStatus": "ready",
                    }
                    # Saved canonical JSON is not an opaque geometry source.
                    invalid = await web.post(base + "/preview", json={"manifest": {
                        "schemaVersion": 1, "instances": [instance("cannot-nest", request_id)],
                    }})
                    assert invalid.json()["code"] == 422
                    assert len(assembly_store.objects) == 8
                    stub.assert_no_pending_responses()
        finally:
            await team_store.aclose()
            await import_store.aclose()
            await db.dispose()

    asyncio.run(run())
