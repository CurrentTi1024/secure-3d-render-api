# ruff: noqa: E402
import asyncio
import hashlib
import io
import json
from uuid import uuid4

import httpx
import pytest
from PIL import Image

pytest.importorskip("boto3")

from botocore.response import StreamingBody
from botocore.stub import Stubber
from test_generation_queue_pg import change, prepare

from workshop_api.assembly_saved_preview import S3SavedAssemblyPreviewReader
from workshop_api.atomic_s3 import S3Limits, sdk_client
from workshop_api.db import AsyncDatabase
from workshop_api.generated_delivery import VIEWS
from workshop_api.routes.generation_reads import VerifiedReader, generation_read_workspace
from workshop_api.routes.saved_assembly_preview import saved_assembly_preview_router

pytest_plugins = ("test_postgresql_expand",)


def test_saved_png_checks_published_coordinates_and_manifest_digest(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url, workspace = prepare(db_urls)
    other, ident = uuid4(), uuid4()
    change(dsn, "INSERT INTO team_workspaces VALUES (%s,'event','other',now())", other)
    root = f"robotic_workshop/workspaces/{workspace}/assets/{ident}"
    keys = {view: f"{root}/assembly-previews/{view}.png" for view in VIEWS}
    with io.BytesIO() as buf:
        Image.new("RGBA", (512,360), "blue").save(buf, "PNG")
        png = buf.getvalue()
    preview = {"contentType": "image/png", "size": len(png), "sha256": hashlib.sha256(png).hexdigest()}
    manifest = {"assembly":"a"*64, "sources":"b"*64, "views": {v: preview for v in VIEWS}}
    change(dsn, """
        INSERT INTO assets (id,workspace_id,created_by,source,kind,state,name,bucket,model_key,
          format,checksum,preview_keys,preview_status,created_at,updated_at)
        VALUES (%s,%s,'actor','assembly','assembly','saved','ASSEMBLY-Fixture','private-test',%s,
           'assembly_json',%s,%s::jsonb,'ready',now(),now())
    """, ident, workspace, root+"/assembly.json", "a"*64, json.dumps(keys))

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        client = sdk_client(
            endpoint="http://127.0.0.1:1", access_key="test-access", secret_key="test-secret",
            region="us-east-1", limits=S3Limits(), allow_loopback_http=True,
        )
        reader = S3SavedAssemblyPreviewReader(client, bucket="private-test")
        selected = VerifiedReader("event", "team", frozenset({"team"}))
        async def identity():
            return selected

        app = create_app()
        assert not any(r.path == "/api/assemblies/v1/saved-preview" for r in app.routes)
        app.include_router(saved_assembly_preview_router(
            db, generation_read_workspace(db, identity), reader,
        ))

        def add(stub, key, data, media):
            stub.add_response("get_object", {
                "ResponseMetadata": {"HTTPStatusCode": 200}, "ContentType": media,
                "ContentLength": len(data), "Body": StreamingBody(io.BytesIO(data), len(data)),
            }, expected_params={"Bucket": "private-test", "Key": key})

        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as web:
                path = "/api/assemblies/v1/saved-preview"
                body = {"assetId": str(ident), "view": "front"}
                with Stubber(client) as stub:
                    assert (await web.post(path+"?teamId=other", json=body)).json()["code"] == 403
                    selected = VerifiedReader("event", "other", frozenset({"other"}))
                    assert (await web.post(path, json=body)).json()["code"] == 404
                    selected = VerifiedReader("event", "team", frozenset({"team"}))
                    add(stub, root+"/assembly-preview-manifest.json", json.dumps(manifest).encode(),
                        "application/json")
                    add(stub, keys["front"], png, "image/png")
                    result = await web.post(path, json=body)
                    assert result.content == png and result.headers["content-type"] == "image/png"
                    assert result.headers["cache-control"] == "private, no-store"
                    invalid = manifest | {"assembly":"c"*64}
                    add(stub, root+"/assembly-preview-manifest.json", json.dumps(invalid).encode(),
                        "application/json")
                    assert (await web.post(path, json=body)).json()["code"] == 502
                    change(dsn, "UPDATE assets SET deleted_at=now() WHERE id=%s", ident)
                    assert (await web.post(path, json=body)).json()["code"] == 404
                    stub.assert_no_pending_responses()
        finally:
            await reader.aclose()
            await db.dispose()

    asyncio.run(run())
