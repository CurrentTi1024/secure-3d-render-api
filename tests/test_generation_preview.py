# ruff: noqa: E402
import asyncio
import io
from uuid import uuid4

import httpx
import pytest

pytest.importorskip("boto3")

from botocore.response import StreamingBody
from botocore.stub import Stubber
from fastapi import FastAPI
from psycopg.types.json import Jsonb
from test_atomic_s3 import BUCKET, LOCAL
from test_generated_delivery import view_streams
from test_generation_queue_pg import change, prepare
from test_generation_worker_pg import database

from workshop_api.atomic_s3 import StorageIncompatible, sdk_client
from workshop_api.generated_preview import PreviewMissing, S3PreviewReader
from workshop_api.routes.generation_preview import generation_preview_router

pytest_plugins = ("test_postgresql_expand",)


def key(team, asset):
    return f"robotic_workshop/workspaces/{team}/assets/{asset}/previews/front.png"


@pytest.mark.parametrize("reason", ["valid", "mime", "invalid-bytes", "oversize", "missing"])
def test_sdk_reader_validates_exact_response(reason):
    async def exercise():
        client = sdk_client(endpoint="http://127.0.0.1:9000", **LOCAL)
        reader = S3PreviewReader(client, bucket=BUCKET)
        path = key(uuid4(), uuid4())
        params = dict(Bucket=BUCKET, Key=path)
        png = view_streams()["front"].getvalue()
        data = b"not an image" if reason == "invalid-bytes" else png
        stream = io.BytesIO(data)
        with Stubber(client) as stub:
            if reason == "missing":
                stub.add_client_error("get_object", "NoSuchKey", http_status_code=404,
                                      expected_params=params)
            else:
                stub.add_response("get_object", {
                    "Body": StreamingBody(stream, len(data)),
                    "ContentLength": 5 * 1024**2 if reason == "oversize" else len(data),
                    "ContentType": "image/jpeg" if reason == "mime" else "image/png",
                    "ResponseMetadata": {"HTTPStatusCode": 200},
                }, params)
            try:
                if reason == "valid":
                    assert await reader.read(bucket=BUCKET, key=path) == (png, "image/png")
                else:
                    expected = PreviewMissing if reason == "missing" else StorageIncompatible
                    with pytest.raises(expected):
                        await reader.read(bucket=BUCKET, key=path)
                stub.assert_no_pending_responses()
            finally:
                assert await reader.aclose()
        if reason != "missing":
            assert stream.closed

    asyncio.run(exercise())


def test_pg_http_scope_and_post_read_delete_check(db_urls):
    dsn, url, scope = prepare(db_urls)
    asset, other = uuid4(), uuid4()
    path = key(scope, asset)
    change(dsn, "INSERT INTO team_workspaces VALUES (%s,'event','other',now())", other)
    change(dsn, """INSERT INTO assets
        (id, workspace_id, created_by, source, kind, state, name, bucket, model_key,
         format, preview_keys, preview_status, created_at, updated_at)
        VALUES (%s,%s,'member','upload','single','saved','sample',%s,%s,'glb',%s,'ready',now(),now())
    """, asset, scope, BUCKET, path.rsplit("/previews/", 1)[0] + "/model.glb",
           Jsonb({"front": path}))

    async def exercise():
        db = database(url)
        authorized_team = scope
        invalidate = False
        calls = []
        sample = view_streams()["front"].getvalue()

        class Reader:
            async def read(self, *, bucket, key):
                calls.append((bucket, key))
                if invalidate:
                    change(dsn, "UPDATE assets SET deleted_at=now() WHERE id=%s", asset)
                return sample, "image/png"

        async def workspace():
            return authorized_team

        app = FastAPI()
        app.include_router(generation_preview_router(db, workspace, Reader()))
        endpoint = "/api/generation/v1/preview"
        body = {"assetId": str(asset), "view": "front"}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test") as client:
                res = await client.post(endpoint, json=body)
                assert (res.status_code, res.content) == (200, sample)
                assert res.headers["cache-control"] == "private, no-store"
                assert res.headers["x-content-type-options"] == "nosniff"
                assert calls == [(BUCKET, path)]
                assert (await client.post(endpoint, json={**body, "view": "../back"})).status_code == 422
                assert (await client.post(endpoint, json={**body, "key": path})).status_code == 422
                assert (await client.get(endpoint)).status_code == 405
                authorized_team = other
                assert (await client.post(endpoint, json=body)).status_code == 404
                authorized_team = scope
                change(dsn, "UPDATE assets SET preview_keys=%s WHERE id=%s",
                       Jsonb({"front": key(other, asset)}), asset)
                assert (await client.post(endpoint, json=body)).status_code == 404
                assert len(calls) == 1
                change(dsn, "UPDATE assets SET preview_keys=%s WHERE id=%s", Jsonb({"front": path}), asset)
                invalidate = True
                assert (await client.post(endpoint, json=body)).status_code == 404
                assert (await client.post(endpoint, json=body)).status_code == 404
                assert len(calls) == 2
        finally:
            await db.dispose()

    asyncio.run(exercise())
