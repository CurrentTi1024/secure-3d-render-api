# ruff: noqa: E402
"""Opt-in single-process integration: real PG + real loopback S3 with a stub AI provider."""

import asyncio
import hashlib
import io
import json
import os
import sys
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

pytest.importorskip("boto3")

from test_generated_delivery import glb, view_streams
from test_generation_queue_pg import change, due, inspect, submit
from test_generation_queue_pg import prepare as pg_setup
from test_generation_worker_pg import Provider, database

from workshop_api.atomic_s3 import S3AtomicObjectStore, S3Limits, sdk_client
from workshop_api.generated_delivery import VIEWS, prepare, publish_prepared
from workshop_api.generation_queue import GenerationQueue
from workshop_api.generation_worker import (
    DeliveryPlan,
    GenerationWorker,
    TerminalOutcome,
    VerifiedTerminal,
)

pytest_plugins = ("test_postgresql_expand",)


@pytest.fixture
def real_bucket():
    endpoint = os.getenv("WORKSHOP_ATOMIC_STORE_TEST_ENDPOINT")
    if not endpoint or not os.getenv("WORKSHOP_PHASE1_TEST_DSN"):
        pytest.skip("Both disposable loopback PostgreSQL and MinIO are required in the same test run.")
    if urlsplit(endpoint).hostname not in {"127.0.0.1", "::1"}:
        pytest.fail("Real-storage integration refuses non-loopback S3 endpoints.")
    access_key = os.getenv("WORKSHOP_ATOMIC_STORE_TEST_ACCESS_KEY")
    secret_key = os.getenv("WORKSHOP_ATOMIC_STORE_TEST_SECRET_KEY")
    if not access_key or not secret_key:
        pytest.fail("Explicit disposable loopback S3 credentials are required.")
    bucket = f"workshop-generation-e2e-{uuid4().hex}"
    options = dict(
        endpoint=endpoint, access_key=access_key, secret_key=secret_key, region="us-east-1",
        limits=S3Limits(), allow_loopback_http=True, ca_file=os.getenv("WORKSHOP_ATOMIC_STORE_TEST_CA"),
    )
    admin = sdk_client(**options)
    try:
        admin.create_bucket(Bucket=bucket)
        try:
            yield admin, bucket, options
        finally:
            for obj in admin.list_objects_v2(Bucket=bucket).get("Contents", []):
                admin.delete_object(Bucket=bucket, Key=obj["Key"])
            admin.delete_bucket(Bucket=bucket)
    finally:
        admin.close()


class LoseOneAck:
    """Allow real conditional PUT to commit; raise once before reporting success."""

    def __init__(self, store):
        self.store = store
        self._armed = True

    async def create_or_same(self, *, bucket, key, blob):
        await self.store.create_or_same(bucket=bucket, key=key, blob=blob)
        if self._armed and key.endswith("/previews/back.jpeg"):
            self._armed = False
            raise OSError("Synthetic lost acknowledgement after real back-view storage")


def snapshot(admin, bucket):
    objects = {}
    for entry in admin.list_objects_v2(Bucket=bucket).get("Contents", []):
        response = admin.get_object(Bucket=bucket, Key=entry["Key"])
        stream = response["Body"]
        try:
            assert 0 < response["ContentLength"] <= 64 * 1024
            raw = stream.read(response["ContentLength"])
            assert len(raw) == response["ContentLength"] and stream.read(1) == b""
            objects[entry["Key"]] = (response["ContentType"], raw)
        finally:
            stream.close()
    return objects


@pytest.mark.parametrize("changed_result", [False, True], ids=["same-resume", "different-quarantined"])
def test_stub_ai_worker_real_pg_real_minio(db_urls, real_bucket, monkeypatch, changed_result):
    # The runner test must work without importing a web app, Render client or Render service.
    for name in ("workshop_api.main", "workshop_api.render_client", "workshop_render"):
        monkeypatch.setitem(sys.modules, name, None)

    dsn, url, workspace = pg_setup(db_urls)
    admin, bucket, options = real_bucket
    actual_put_statuses = []
    actual_preconditions = []

    class Collector:
        def __init__(self, store):
            self.storage = LoseOneAck(store)
            self.color = "red"
            self.reservations = []

        async def inspect(self, claim):
            assert inspect(dsn, claim)[0] == "collecting"
            assert inspect(dsn, claim)[3] is not None, "AI slot must be released before storage."
            return DeliveryPlan("synthetic robot", "glb")

        async def collect(self, claim, asset):
            self.reservations.append(asset)
            validated = prepare("glb", io.BytesIO(glb()), view_streams(color=self.color))
            return await publish_prepared(self.storage, asset, validated)

    async def exercise():
        db, client = database(url), sdk_client(**options)

        def observe_put(parsed, **_kwargs):
            actual_put_statuses.append(parsed["ResponseMetadata"]["HTTPStatusCode"])

        def observe_params(params, **_kwargs):
            actual_preconditions.append(params.get("IfNoneMatch"))

        client.meta.events.register("after-call.s3.PutObject", observe_put)
        client.meta.events.register("before-parameter-build.s3.PutObject", observe_params)
        store = S3AtomicObjectStore(client, bucket=bucket)
        queue, provider, collector = GenerationQueue(db), Provider(), Collector(store)
        runner = GenerationWorker(queue, provider, collector, owner="integration-pod", bucket=bucket)
        try:
            client_request = uuid4()
            job = await submit(queue, workspace, client_request)
            assert await submit(queue, workspace, client_request) == job
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("queued",)]
            assert await runner.step_once()
            c = provider.sent[0]
            assert inspect(dsn, c)[0] == "running" and inspect(dsn, c)[3] is None  # ACK only.
            assert not snapshot(admin, bucket)
            provider.observation = VerifiedTerminal(
                c.provider_request_id, "stub-task", TerminalOutcome.SUCCEEDED,
            )
            due(dsn, c)
            assert await runner.step_once()
            assert inspect(dsn, c)[0] == "collecting" and inspect(dsn, c)[3] is not None
            assert change(dsn, "SELECT count(*) FROM assets") == [(0,)]
            assert not snapshot(admin, bucket)

            assert await runner.step_once()  # Real partial write, then lost acknowledgement.
            prior = snapshot(admin, bucket)
            assert len(prior) == 4 and actual_put_statuses == [200] * 4
            assert change(dsn, "SELECT state,preview_keys FROM assets") == [("staging", {})]
            assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("collecting",)]
            assert inspect(dsn, c)[6] == 1

            if changed_result:
                collector.color = "blue"
            due(dsn, c)
            assert await runner.step_once()
            assert len(provider.sent) == 1 and change(dsn, "SELECT count(*) FROM generation_jobs") == [(1,)]
            assert collector.reservations[0] == collector.reservations[1]
            final = snapshot(admin, bucket)
            assert all(final[k] == v for k, v in prior.items())
            if changed_result:
                assert final == prior and actual_put_statuses == [200] * 4 + [412]
                assert change(dsn, "SELECT state,preview_keys FROM assets") == [("staging", {})]
                assert change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job) == [("delivery_failed",)]
            else:
                assert len(final) == 8 and actual_put_statuses == [200] * 4 + [412] * 4 + [200] * 4
                phase, = change(dsn, "SELECT phase FROM generation_jobs WHERE id=%s", job)[0]
                assert phase == "delivered"
                state, checksum, keys = change(dsn, "SELECT state,checksum,preview_keys FROM assets")[0]
                assert state == "pending_review" and set(keys) == set(VIEWS)
                asset = collector.reservations[0]
                manifest_key = asset.model_key.rsplit("/", 1)[0] + "/delivery-manifest.json"
                manifest = json.loads(final[manifest_key][1])
                assert manifest["format"] == "glb" and len(manifest["objects"]) == 7
                root = manifest_key.rsplit("/", 1)[0]
                assert set(final) == {manifest_key, asset.model_key, *keys.values()}
                for name, expected in manifest["objects"].items():
                    media, data = final[f"{root}/{name}"]
                    assert (media, len(data), hashlib.sha256(data).hexdigest()) == (
                        expected["type"], expected["size"], expected["sha256"],
                    )
                assert final[asset.model_key][1] == glb()
                assert hashlib.sha256(final[asset.model_key][1]).hexdigest() == checksum
                assert {v: final[keys[v]][1] for v in VIEWS} == {
                    view: stream.read() for view, stream in view_streams().items()
                }
            assert actual_preconditions == ["*"] * len(actual_put_statuses)
        finally:
            assert await store.aclose()
            await db.dispose()

    asyncio.run(exercise())
