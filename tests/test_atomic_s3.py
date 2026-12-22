# ruff: noqa: E402
"""Real boto3 service-model stubs; optional real loopback S3/MinIO."""
import asyncio
import io
import os
from threading import Event
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

pytest.importorskip("boto3")

from botocore.exceptions import ReadTimeoutError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from test_generated_delivery import glb, view_streams

from workshop_api.atomic_s3 import (
    S3AtomicObjectStore,
    S3Limits,
    StorageIncompatible,
    StorageRetry,
    sdk_client,
)
from workshop_api.generated_delivery import (
    Blob,
    ObjectDigestConflict,
    prepare,
    publish_prepared,
)
from workshop_api.generation_queue import StagedAsset

BUCKET = "private-generated"
KEY = f"robotic_workshop/workspaces/{uuid4()}/assets/{uuid4()}/model.glb"
MODEL = Blob.of(glb(), "model/gltf-binary")
PUT = dict(Bucket=BUCKET, Key=KEY, Body=MODEL.data, IfNoneMatch="*",
           ContentType=MODEL.content_type, ContentLength=len(MODEL.data))
GET = dict(Bucket=BUCKET, Key=KEY)
LOCAL = dict(access_key="isolated-access", secret_key="isolated-secret", region="us-east-1",
             limits=S3Limits(), allow_loopback_http=True)


@pytest.fixture
def client():
    return sdk_client(endpoint="http://127.0.0.1:1", **LOCAL)


def run_once(client, expected=None):
    async def verify():
        store = S3AtomicObjectStore(client, bucket=BUCKET)
        try:
            if expected:
                with pytest.raises(expected):
                    await store.create_or_same(bucket=BUCKET, key=KEY, blob=MODEL)
            else:
                await store.create_or_same(bucket=BUCKET, key=KEY, blob=MODEL)
        finally:
            assert await store.aclose()
    asyncio.run(verify())


def test_sdk_transport_policy_and_supported_if_none_match(client):
    assert "IfNoneMatch" in client.meta.service_model.operation_model("PutObject").input_shape.members
    config = client.meta.config
    assert config.signature_version == "s3v4" and config.proxies == {}
    assert config.retries["total_max_attempts"] == 1
    assert config.max_pool_connections == 2 and config.connect_timeout == 3 and config.read_timeout == 5
    client.close()
    for endpoint in ("http://test.invalid", "https://test.invalid/bucket", "https://test.invalid/?x=1"):
        with pytest.raises(ValueError):
            sdk_client(endpoint=endpoint, **LOCAL)


def test_write_always_conditional(client):
    with Stubber(client) as s3:
        s3.add_response("put_object", {"ResponseMetadata": {"HTTPStatusCode": 200}}, expected_params=PUT)
        run_once(client)
        s3.assert_no_pending_responses()


@pytest.mark.parametrize("kind", ["same", "different", "wrong-size", "truncated"])
def test_412_verifies_actual_bytes_and_closes_body(client, kind):
    raw = {
        "same": MODEL.data, "different": b"x" + MODEL.data[1:],
        "wrong-size": MODEL.data, "truncated": MODEL.data[:-4],
    }[kind]
    size = 128 * 1024**2 if kind == "wrong-size" else len(MODEL.data)
    class Tracked(io.BytesIO):
        def __init__(self, data):
            super().__init__(data)
            self.requests = []

        def read(self, amount=-1):
            self.requests.append(amount)
            return super().read(amount)

    source = Tracked(raw)
    with Stubber(client) as s3:
        s3.add_client_error("put_object", "PreconditionFailed", http_status_code=412, expected_params=PUT)
        s3.add_response("get_object", {
            "ResponseMetadata": {"HTTPStatusCode": 200}, "ContentLength": size,
            "Body": StreamingBody(source, size), "Metadata": {"sha256": MODEL.sha256},
        }, expected_params=GET)
        run_once(client, expected={
            "same": None, "different": ObjectDigestConflict,
            "wrong-size": ObjectDigestConflict, "truncated": StorageRetry,
        }[kind])
        assert source.closed
        assert all(0 < n <= 64 * 1024 for n in source.requests)
        assert bool(source.requests) == (kind != "wrong-size")
        s3.assert_no_pending_responses()


@pytest.mark.parametrize("status,code,expected", [
    (409, "ConditionalRequestConflict", StorageRetry), (503, "ServiceUnavailable", StorageRetry),
    (501, "NotImplemented", StorageIncompatible), (403, "AccessDenied", StorageIncompatible),
    (400, "UnsupportedHeader", StorageIncompatible), (412, "Unrelated", StorageIncompatible),
])
def test_sdk_error_never_falls_back(client, status, code, expected):
    with Stubber(client) as s3:
        s3.add_client_error("put_object", code, http_status_code=status, expected_params=PUT)
        run_once(client, expected)
        s3.assert_no_pending_responses()


def test_disappearing_conflict_object_is_uncertain_and_never_replaced(client):
    with Stubber(client) as s3:
        s3.add_client_error("put_object", "PreconditionFailed", http_status_code=412, expected_params=PUT)
        s3.add_client_error("get_object", "NoSuchKey", http_status_code=404, expected_params=GET)
        run_once(client, StorageRetry)
        s3.assert_no_pending_responses()


def test_invalid_scope_type_and_digest_are_checked_before_transport(client):
    async def verify():
        store = S3AtomicObjectStore(client, bucket=BUCKET)
        try:
            for bucket, key, blob in [
                ("another-bucket", KEY, MODEL), (BUCKET, "outside/prefix", MODEL),
                (BUCKET, KEY, Blob.of(b"data", "text/plain")),
                (BUCKET, KEY, Blob(b"incorrect", MODEL.content_type, MODEL.sha256)),
            ]:
                with pytest.raises(StorageIncompatible):
                    await store.create_or_same(bucket=bucket, key=key, blob=blob)
        finally:
            assert await store.aclose()
    with Stubber(client) as s3:
        asyncio.run(verify())
        s3.assert_no_pending_responses()


def test_ambiguous_success_retries_same_conditional_write_and_reuses_existing_bytes():
    class Fake:
        def __init__(self):
            self.calls = 0

        def put_object(self, **kwargs):
            from botocore.exceptions import ClientError
            assert kwargs == PUT
            self.calls += 1
            if self.calls == 1:
                raise ReadTimeoutError(endpoint_url="https://test.invalid")
            raise ClientError({
                "ResponseMetadata": {"HTTPStatusCode": 412}, "Error": {"Code": "PreconditionFailed"},
            }, "PutObject")

        def get_object(self, **kwargs):
            assert kwargs == GET
            return dict(ResponseMetadata={"HTTPStatusCode": 200},
                        ContentLength=len(MODEL.data), Body=io.BytesIO(MODEL.data))

        def close(self):
            pass

    async def verify():
        client = Fake()
        store = S3AtomicObjectStore(client, bucket=BUCKET)
        try:
            with pytest.raises(StorageRetry):
                await store.create_or_same(bucket=BUCKET, key=KEY, blob=MODEL)
            await store.create_or_same(bucket=BUCKET, key=KEY, blob=MODEL)
            assert client.calls == 2
        finally:
            assert await store.aclose()
    asyncio.run(verify())


@pytest.mark.parametrize("abandon", ["caller-cancel", "deadline"])
def test_abandoned_sdk_call_keeps_its_bounded_slot_until_it_really_returns(abandon):
    class Blocking:
        def __init__(self):
            self.ready, self.release, self.calls = Event(), Event(), 0

        def put_object(self, **kwargs):
            assert kwargs == PUT
            self.calls += 1
            self.ready.set()
            assert self.release.wait(5)
            return {"ResponseMetadata": {"HTTPStatusCode": 200}}

        def close(self):
            pass

    async def verify():
        client = Blocking()
        store = S3AtomicObjectStore(client, bucket=BUCKET, limits=S3Limits(
            slots=1, queue_seconds=0.03, operation_seconds=0.08, shutdown_seconds=0.01,
        ))
        try:
            running = asyncio.create_task(store.create_or_same(bucket=BUCKET, key=KEY, blob=MODEL))
            assert await asyncio.to_thread(client.ready.wait, 1)
            if abandon == "caller-cancel":
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await running
            else:
                with pytest.raises(StorageRetry, match="deadline expired"):
                    await running
            with pytest.raises(StorageRetry, match="concurrency is full"):
                await store.create_or_same(bucket=BUCKET, key=KEY, blob=MODEL)
            assert client.calls == 1 and not await store.aclose()
        finally:
            client.release.set()
            async with asyncio.timeout(1):
                while not await store.aclose():
                    await asyncio.sleep(0.01)
    asyncio.run(verify())


def test_live_loopback_manifest_race_resume_and_winner_bytes():
    endpoint = os.getenv("WORKSHOP_ATOMIC_STORE_TEST_ENDPOINT")
    if not endpoint:
        pytest.skip("Set WORKSHOP_ATOMIC_STORE_TEST_ENDPOINT for disposable MinIO.")
    if urlsplit(endpoint).hostname not in {"127.0.0.1", "::1"}:
        pytest.fail("Live tests refuse non-loopback S3 endpoints.")
    options = dict(
        LOCAL, endpoint=endpoint, access_key=os.environ["WORKSHOP_ATOMIC_STORE_TEST_ACCESS_KEY"],
        secret_key=os.environ["WORKSHOP_ATOMIC_STORE_TEST_SECRET_KEY"],
        ca_file=os.getenv("WORKSHOP_ATOMIC_STORE_TEST_CA"),
    )
    bucket, asset_id = f"workshop-atomic-test-{uuid4().hex}", uuid4()
    asset = StagedAsset(asset_id, bucket, f"robotic_workshop/workspaces/{uuid4()}/assets/{asset_id}/model.glb")
    admin = sdk_client(**options)
    admin.create_bucket(Bucket=bucket)

    async def verify():
        stores = [S3AtomicObjectStore(sdk_client(**options), bucket=bucket) for _ in range(2)]
        variants = [prepare("glb", io.BytesIO(glb()), view_streams(color=color)) for color in ("red", "blue")]
        try:
            outcomes = await asyncio.gather(*(
                publish_prepared(store, asset, result) for store, result in zip(stores, variants)
            ), return_exceptions=True)
            win, receipt = next((i, x) for i, x in enumerate(outcomes) if not isinstance(x, Exception))
            loser = 1 - win
            if isinstance(outcomes[loser], StorageRetry):
                with pytest.raises(ObjectDigestConflict):
                    await publish_prepared(stores[loser], asset, variants[loser])
            else:
                assert isinstance(outcomes[loser], ObjectDigestConflict), outcomes
            assert await publish_prepared(stores[loser], asset, variants[win]) == receipt
            assert len(admin.list_objects_v2(Bucket=bucket)["Contents"]) == 8
            body = admin.get_object(Bucket=bucket, Key=receipt.preview_keys["front"])["Body"]
            try:
                assert body.read() == variants[win].previews[0][2].data
            finally:
                body.close()
        finally:
            assert all(await asyncio.gather(*(store.aclose() for store in stores)))
    try:
        asyncio.run(verify())
    finally:
        for entry in admin.list_objects_v2(Bucket=bucket).get("Contents", []):
            admin.delete_object(Bucket=bucket, Key=entry["Key"])
        admin.delete_bucket(Bucket=bucket)
        admin.close()


@pytest.mark.parametrize("kind", ["matched", "wrong-digest", "wrong-content-type", "oversize"])
def test_assembly_reads_back_bounded_bytes_even_after_successful_put(client, kind):
    key = KEY.rsplit("/", 1)[0] + "/assembly.json"
    blob = Blob.of(b'{"schemaVersion":1}', "application/json")
    raw = blob.data if kind != "wrong-digest" else b"x" + blob.data[1:]
    media = blob.content_type if kind != "wrong-content-type" else "text/plain"
    size = len(blob.data) if kind != "oversize" else 512 * 1024 + 1
    source = io.BytesIO(raw)

    async def exercise():
        storage = S3AtomicObjectStore(client, bucket=BUCKET)
        try:
            if kind == "matched":
                await storage.create_or_same(bucket=BUCKET, key=key, blob=blob)
            else:
                with pytest.raises(ObjectDigestConflict):
                    await storage.create_or_same(bucket=BUCKET, key=key, blob=blob)
        finally:
            await storage.aclose()

    with Stubber(client) as s3:
        s3.add_response("put_object", {"ResponseMetadata": {"HTTPStatusCode": 200}}, expected_params={
            "Bucket": BUCKET, "Key": key, "Body": blob.data, "IfNoneMatch": "*",
            "ContentType": blob.content_type, "ContentLength": len(blob.data),
        })
        s3.add_response("get_object", {
            "ResponseMetadata": {"HTTPStatusCode": 200}, "ContentLength": size, "ContentType": media,
            "Body": StreamingBody(source, size),
        }, expected_params={"Bucket": BUCKET, "Key": key})
        asyncio.run(exercise())
        assert source.closed
        s3.assert_no_pending_responses()
