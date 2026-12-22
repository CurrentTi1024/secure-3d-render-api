# ruff: noqa: E402
import asyncio
import hashlib
import io
import struct

import pytest

pytest.importorskip("boto3")

from botocore.response import StreamingBody
from botocore.stub import Stubber
from test_generated_delivery import glb
from test_generation_queue_pg import change, prepare
from test_generation_real_storage import real_bucket  # noqa: F401
from test_generation_review import delivered

from workshop_api.asset_overwrite import AssetOverwrite, OverwriteConflict
from workshop_api.asset_replace import AssetGLBReplacement, ConditionalGLBStore
from workshop_api.atomic_s3 import S3Limits, sdk_client
from workshop_api.db import AsyncDatabase
from workshop_api.generation_queue import GenerationQueue
from workshop_api.generation_review import GenerationReview

pytest_plugins = ("test_postgresql_expand",)
MEDIA = "model/gltf-binary"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def variants():
    old = glb()
    # Move one vertex while preserving the static GLB layout.
    new = bytearray(old)
    length = struct.unpack_from("<I", old, 12)[0]
    struct.pack_into("<f", new, 28+length+12, 1.5)
    return old, bytes(new)


async def reserved(db, dsn, workspace, old, new, etag, bucket):
    from uuid import uuid4
    job, asset = await delivered(GenerationQueue(db), workspace, dsn)
    await GenerationReview(db).decide(
        workspace_id=workspace, job_id=job, expected_attempt=1, action="save",
    )
    change(dsn, "UPDATE assets SET checksum=%s,size_bytes=%s,bucket=%s WHERE id=%s",
           digest(old), len(old), bucket, asset.id)
    op = uuid4()
    req = dict(workspace_id=workspace, asset_id=asset.id, operation_id=op, actor_id="actor")
    repo = AssetOverwrite(db)
    await repo.prepare(**req, current_checksum=digest(old), proposed_checksum=digest(new), previous_etag=etag)
    return req, asset.model_key


def view(dsn, asset_id):
    return change(dsn, "SELECT checksum, size_bytes, model_key, preview_status FROM assets WHERE id=%s", asset_id)[0]


def sdk():
    return sdk_client(endpoint="http://127.0.0.1:1", access_key="test-access",
                      secret_key="test-secret", region="us-east-1", limits=S3Limits(),
                      allow_loopback_http=True)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_single_if_match_and_only_readback_reconciliation(db_urls, ambiguous):
    dsn, url, workspace = prepare(db_urls)
    old, new = variants()

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        client = sdk()
        etag = '"original-1"'
        bucket = "private-team"
        store = ConditionalGLBStore(client, bucket=bucket, enable_verified_if_match=True)

        def read(stub, key, raw, tag):
            stub.add_response("get_object", {
                "ETag": tag, "ResponseMetadata": {"HTTPStatusCode": 200},
                "ContentType": MEDIA, "ContentLength": len(raw),
                "Body": StreamingBody(io.BytesIO(raw), len(raw)),
            }, expected_params={"Bucket": bucket, "Key": key})
        try:
            req, key = await reserved(db, dsn, workspace, old, new, etag, bucket)
            a = AssetGLBReplacement(db, store)
            with Stubber(client) as stub:
                read(stub, key, old, etag)
                params = {"Bucket": bucket, "Key": key, "Body": new, "ContentType": MEDIA,
                          "ContentLength": len(new), "IfMatch": etag}
                if ambiguous:
                    stub.add_client_error("put_object", "RequestTimeout", http_status_code=504,
                                          expected_params=params)
                    assert (await a.write(**req, data=new)).state == "needs_reconcile"
                    assert (await a.write(**req, data=new)).state == "needs_reconcile"
                    assert view(dsn, req["asset_id"]) == (digest(old), len(old), key, "stale")
                    read(stub, key, old, etag)
                    assert (await a.reconcile(**req)).state == "needs_reconcile"
                    with pytest.raises(OverwriteConflict):
                        await AssetOverwrite(db).cancel_prepared(**req)
                    read(stub, key, new, '"new-1"')
                    assert (await a.reconcile(**req)).state == "done"
                else:
                    stub.add_response("put_object", {"ResponseMetadata":{"HTTPStatusCode":200}},
                                      expected_params=params)
                    read(stub, key, new, '"new-1"')
                    replies = await asyncio.gather(*(a.write(**req, data=new) for _ in range(2)))
                    assert {reply.state for reply in replies} <= {"done", "writing"}
                assert (await a.write(**req, data=new)).state == "done"
                assert view(dsn, req["asset_id"]) == (digest(new), len(new), key, "stale")
                stub.assert_no_pending_responses()
        finally:
            await store.aclose()
            await db.dispose()

    asyncio.run(run())


def test_replacement_is_capability_gated():
    client = sdk()
    try:
        with pytest.raises(ValueError, match="capability"):
            ConditionalGLBStore(client, bucket="private-team")
    finally:
        client.close()


def test_actual_minio_if_match_replaces_same_glb_key(db_urls, real_bucket):  # noqa: F811
    dsn, url, workspace = prepare(db_urls)
    admin, bucket, options = real_bucket
    old, new = variants()

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        store = ConditionalGLBStore(sdk_client(**options), bucket=bucket, enable_verified_if_match=True)
        try:
            # S3 ETag must be observed from the actual current object before reserving.
            job, asset = await delivered(GenerationQueue(db), workspace, dsn)
            await GenerationReview(db).decide(
                workspace_id=workspace, job_id=job, expected_attempt=1, action="save",
            )
            change(dsn, "UPDATE assets SET checksum=%s,size_bytes=%s,bucket=%s WHERE id=%s",
                   digest(old), len(old), bucket, asset.id)
            response = admin.put_object(Bucket=bucket, Key=asset.model_key, Body=old, ContentType=MEDIA,
                                        IfNoneMatch="*")
            from uuid import uuid4
            req = dict(workspace_id=workspace, asset_id=asset.id, operation_id=uuid4(), actor_id="actor")
            await AssetOverwrite(db).prepare(**req, current_checksum=digest(old), proposed_checksum=digest(new),
                                             previous_etag=response["ETag"])
            result = await AssetGLBReplacement(db, store).write(**req, data=new)
            assert result.state == "done"
            final = admin.get_object(Bucket=bucket, Key=asset.model_key)["Body"]
            try:
                assert final.read() == new
            finally:
                final.close()
            assert view(dsn, asset.id) == (digest(new), len(new), asset.model_key, "stale")
            assert [item["Key"] for item in admin.list_objects_v2(Bucket=bucket)["Contents"]] == [
                asset.model_key
            ]
        finally:
            await store.aclose()
            await db.dispose()

    asyncio.run(run())
