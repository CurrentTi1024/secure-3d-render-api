# ruff: noqa: E402
import asyncio
import hashlib
import io
import json
from uuid import uuid4

import pytest

pytest.importorskip("boto3")

from botocore.response import StreamingBody
from botocore.stub import Stubber
from test_generation_queue_pg import change, prepare
from test_normalized_assembly_pg import instance, scene, seed

from workshop_api.assembly_render import AssemblyPreviewError, RenderRef
from workshop_api.assembly_sources import ScopedAssemblySources, TeamGeometryStore
from workshop_api.atomic_s3 import S3Limits, sdk_client
from workshop_api.db import AsyncDatabase
from workshop_api.robot_library_s3 import RobotLibraryS3Store
from workshop_api.robot_library_upload import VIEWS

pytest_plugins = ("test_postgresql_expand",)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def test_private_sources_and_rig_bytes_scoped_before_after(db_urls):
    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, team = (uuid4() for _ in range(4))
    seed(dsn, workspace, team, model, foreign, robot)
    geometry = b"synthetic glb"
    native = b"original native URDF fixture"
    bucket = "private-test"
    key = f"robotic_workshop/workspaces/{workspace}/assets/{model}/model.glb"
    library = f"robotic_workshop/robot_library/acme/arm/{robot}"
    change(dsn, "UPDATE assets SET model_key=%s,size_bytes=%s,checksum=%s WHERE id=%s",
           key, len(geometry), digest(geometry), model)
    change(dsn, "UPDATE robot_library_assets SET model_key=%s,size_bytes=%s,checksum=%s WHERE id=%s",
           library+"/model.urdf", len(native), digest(native), robot)
    metadata = json.dumps({
        "format": "urdf", "render_model": "render.glb", "rig": {
            "links": ["flange"], "controls": [{
                "name": "axis", "type": "revolute", "lower": -1, "upper": 2, "default": 0,
            }],
        },
    }).encode()
    catalog_manifest = json.dumps({
        "format": "urdf", "model": digest(native), "previews": {v: "c"*64 for v in VIEWS},
        "render_artifacts": {"render.glb": "d"*64, "render-metadata.json": digest(metadata)},
    }).encode()

    def client():
        return sdk_client(endpoint="http://127.0.0.1:1", access_key="test-access",
                          secret_key="test-secret", region="us-east-1", limits=S3Limits(),
                          allow_loopback_http=True)

    def answer(stub, name, media, raw):
        stream = io.BytesIO(raw)
        stub.add_response("get_object", {
            "ResponseMetadata": {"HTTPStatusCode": 200},
            "ContentType": media, "ContentLength": len(raw), "Body": StreamingBody(stream, len(raw)),
        }, expected_params={"Bucket": bucket, "Key": name})
        return stream

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        team_s3, lib_s3 = client(), client()
        team_store, lib_store = TeamGeometryStore(team_s3, bucket=bucket), RobotLibraryS3Store(lib_s3, bucket=bucket)
        calls = 0
        revoke_at = None

        async def authorize(team_id):
            nonlocal calls
            calls += 1
            return team_id == workspace and calls != revoke_at

        reader = ScopedAssemblySources(db, workspace_id=workspace, authorize=authorize,
                                       team_store=team_store, catalog_store=lib_store)
        own = RenderRef("workspace", model, "glb", len(geometry), digest(geometry), (1, 1, 1))
        rig = RenderRef("library", robot, "urdf", len(native), digest(native), (1, 1, 1))
        try:
            with Stubber(team_s3) as s3, Stubber(lib_s3) as catalog:
                with pytest.raises(AssemblyPreviewError):
                    await reader.read(workspace_id=team, ref=own)
                with pytest.raises(AssemblyPreviewError):
                    await reader.read(workspace_id=workspace, ref=RenderRef(
                        "workspace", foreign, "glb", len(geometry), digest(geometry), (1, 1, 1),
                    ))
                body = answer(s3, key, "model/gltf-binary", geometry)
                assert await reader.read(workspace_id=workspace, ref=own) == geometry
                assert body.closed
                body = answer(s3, key, "model/gltf-binary", geometry)
                revoke_at = calls + 2
                with pytest.raises(AssemblyPreviewError):
                    await reader.read(workspace_id=workspace, ref=own)
                assert body.closed
                body = answer(s3, key, "model/gltf-binary", b"X"+geometry[1:])
                with pytest.raises(AssemblyPreviewError):
                    await reader.read(workspace_id=workspace, ref=own)
                assert body.closed
                answer(catalog, library+"/manifest.json", "application/json", catalog_manifest)
                answer(catalog, library+"/model.urdf", "application/xml", native)
                assert await reader.read(workspace_id=workspace, ref=rig) == native
                answer(catalog, library+"/manifest.json", "application/json", catalog_manifest)
                answer(catalog, library+"/render-metadata.json", "application/json", metadata)
                profiles = await reader.profiles_for(scene(
                    instance("arm", robot, "library", joints={"axis": 1}),
                ))
                assert profiles["library", robot].checksum == digest(native)
                assert profiles["library", robot].joint_limits == {"axis": (-1, 2)}
                change(dsn, "UPDATE robot_library_assets SET status='unlisted' WHERE id=%s", robot)
                with pytest.raises(AssemblyPreviewError):
                    await reader.read(workspace_id=workspace, ref=rig)
                s3.assert_no_pending_responses()
                catalog.assert_no_pending_responses()
        finally:
            await team_store.aclose()
            await lib_store.aclose()
            await db.dispose()

    asyncio.run(run())
