"""Current immutable asset storage contract, conditional writes and bounded IO."""

import asyncio
import hashlib
import io
import os

import pytest
from botocore.exceptions import ClientError

from workshop_api.object_store import WorkbenchObjectStore


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.closed = False

    def put_object(self, *, Bucket, Key, Body, ContentLength, ContentType, IfNoneMatch):
        assert IfNoneMatch == "*"
        if Key in self.objects:
            raise ClientError(
                {
                    "Error": {"Code": "PreconditionFailed"},
                    "ResponseMetadata": {"HTTPStatusCode": 412},
                },
                "PutObject",
            )
        data = Body.read()
        assert len(data) == ContentLength
        self.objects[Key] = (data, ContentType)
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "GetObject",
            )
        data, content_type = self.objects[Key]
        return {
            "Body": io.BytesIO(data),
            "ContentLength": len(data),
            "ContentType": content_type,
            "ETag": '"opaque-etag"',
        }

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)
        return {"ResponseMetadata": {"HTTPStatusCode": 204}}

    def close(self):
        self.closed = True


async def exercise_store(store):
    key = "robotic_workshop/3d_workbench/T001/assets/a/candidate/model.glb"
    bucket = store.bucket
    value = b"test immutable bytes"
    media = "model/gltf-binary"
    digest = hashlib.sha256(value).hexdigest()
    etag = await store.put_file(bucket, key, io.BytesIO(value), media, digest, len(value))
    assert await store.put_bytes(bucket, key, value, media) == etag
    assert await store.verify(bucket, key, digest, len(value), media) == etag
    assert (await store.get(bucket, key, 1024)).data == value
    with pytest.raises(ValueError):
        await store.put_bytes(bucket, key, b"changed", media)
    with pytest.raises(ValueError):
        await store.verify(bucket, key, "0" * 64, len(value), media)
    with pytest.raises(ValueError):
        await store.verify(bucket, key, digest, len(value), "image/png")
    with pytest.raises(ValueError):
        await store.get("wrong-bucket", key, 1024)
    with pytest.raises(ValueError):
        await store.get(bucket, "robotic_workshop/t/../secret", 1024)
    with pytest.raises(ValueError):
        await store.get(bucket, key, 32 * 1024**2 + 1)
    await store.delete(bucket, key)
    with pytest.raises(FileNotFoundError):
        await store.get(bucket, key, 1024)
    # Multi-photo archives can exceed get()'s 32MiB memory ceiling. The
    # actual production reader must spool and verify these bytes instead.
    large_key = "robotic_workshop/3d_workbench/T001/assets/a/candidate/source.zip"
    large = b"0123456789abcdef" * (33 * 1024**2 // 16)
    large_sha = hashlib.sha256(large).hexdigest()
    await store.put_file(bucket, large_key, io.BytesIO(large), "application/zip", large_sha, len(large))
    try:
        with pytest.raises(ValueError):
            await store.get(bucket, large_key, len(large))
        with await store.open_verified_file(bucket, large_key, large_sha, len(large), "application/zip") as spool:
            h = hashlib.sha256()
            for chunk in iter(lambda: spool.read(65536), b""):
                h.update(chunk)
            assert h.hexdigest() == large_sha
        with pytest.raises(ValueError):
            await store.open_verified_file(bucket, large_key, "0" * 64, len(large), "application/zip")
    finally:
        await store.delete(bucket, large_key)
    assert await store.aclose()


def test_store_conditional_integrity():
    asyncio.run(exercise_store(WorkbenchObjectStore(FakeS3(), bucket="test-bucket")))


@pytest.mark.skipif(
    not os.getenv("WORKSHOP_V23_TEST_S3_ENDPOINT"),
    reason="Explicit disposable local S3 test endpoint required.",
)
def test_actual_disposable_store():
    from urllib.parse import urlsplit
    from uuid import uuid4

    from workshop_api.object_store import S3Limits, sdk_client

    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1", "localhost")
    config = dict(
        endpoint=endpoint,
        access_key=os.environ["WORKSHOP_V23_TEST_S3_USER"],
        secret_key=os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        region="us-east-1",
        allow_loopback_http=True,
    )
    bucket = "workbench-test-" + uuid4().hex
    client = sdk_client(**config, limits=S3Limits())
    client.create_bucket(Bucket=bucket)
    try:
        asyncio.run(exercise_store(WorkbenchObjectStore.configure(**config, bucket=bucket)))
    finally:
        # This test may remove only the bucket it generated, never a configured existing bucket.
        client.delete_object(
            Bucket=bucket, Key="robotic_workshop/3d_workbench/T001/assets/a/candidate/model.glb"
        )
        client.delete_object(Bucket=bucket, Key="robotic_workshop/3d_workbench/T001/assets/a/candidate/source.zip")
        client.delete_bucket(Bucket=bucket)
        client.close()


def test_timed_out_put_owns_stream_until_sdk_drains():
    import tempfile
    from threading import Event

    from workshop_api.object_store import S3Limits

    entered, release, stored = Event(), Event(), Event()

    class SlowS3(FakeS3):
        def put_object(self, **kw):
            # Prove the SDK owns the stream before forcing a timeout; otherwise
            # overloaded CI may expire before the executor even enters the PUT.
            entered.set()
            assert release.wait(5), "Timed out waiting for test release"
            result = super().put_object(**kw)
            stored.set()
            return result

    async def run():
        fake = SlowS3()
        limits = S3Limits(slots=1, operation_seconds=1, queue_seconds=2, shutdown_seconds=3)
        store = WorkbenchObjectStore(fake, bucket="test-bucket", limits=limits)
        key = "robotic_workshop/3d_workbench/T001/assets/test/timed/model.glb"
        value = b"late immutable test"
        caller = None
        try:
            with tempfile.SpooledTemporaryFile(max_size=1) as upload:
                upload.write(value)
                upload.seek(0)
                caller = asyncio.create_task(
                    store.put_file(
                        store.bucket,
                        key,
                        upload,
                        "model/gltf-binary",
                        hashlib.sha256(value).hexdigest(),
                        len(value),
                    )
                )
                assert await asyncio.to_thread(entered.wait, 3)
                with pytest.raises(OSError, match="not confirmed"):
                    await caller
            assert upload.closed
            # SDK has not consumed the original; release only after caller timeout
            # and original closure. Duplicated spool must survive until SDK drains.
            release.set()
            assert await asyncio.to_thread(stored.wait, 5)
            assert fake.objects[key][0] == value
            # Late conditional PUT is not a published asset. Exact readback is safe.
            assert await store.verify(
                store.bucket,
                key,
                hashlib.sha256(value).hexdigest(),
                len(value),
                "model/gltf-binary",
            )
        finally:
            release.set()
            if caller is not None:
                await asyncio.gather(caller, return_exceptions=True)
            assert await store.aclose()

    asyncio.run(run())
