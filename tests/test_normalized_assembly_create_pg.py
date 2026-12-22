"""Publication boundary for a private canonical assembly object."""
import asyncio
import hashlib
from uuid import uuid4

import pytest
from test_generation_queue_pg import change, prepare
from test_normalized_assembly_pg import instance, scene, seed

from workshop_api.db import AsyncDatabase
from workshop_api.generated_delivery import ObjectDigestConflict
from workshop_api.normalized_assembly import AssemblyError, NormalizedAssembly

pytest_plugins = ("test_postgresql_expand",)


def staged(dsn, ident):
    return change(dsn, """
        SELECT state, preview_status, preview_keys, checksum, model_key FROM assets WHERE id=%s
    """, ident)[0]


class ImmutableStub:
    def __init__(self):
        self.objects = {}
        self.after_write = None
        self.calls = 0

    async def create_or_same(self, *, bucket, key, blob):
        self.calls += 1
        index = (bucket, key)
        if index in self.objects and self.objects[index] != blob:
            raise ObjectDigestConflict("Existing object has different bytes.")
        self.objects[index] = blob
        if self.after_write:
            self.after_write()


def test_storage_first_retry_and_no_fake_previews(db_urls):
    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, team = (uuid4() for _ in range(4))
    seed(dsn, workspace, team, model, foreign, robot)
    ident = uuid4()

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        store = ImmutableStub()
        try:
            repo = NormalizedAssembly(db, bucket="private-test")
            req = dict(workspace_id=workspace, actor_id="actor", assembly_id=ident, name="station",
                       manifest=scene(instance("part", model)), store=store)

            def lost_ack():
                assert staged(dsn, ident)[:3] == ("staging", "absent", {})
                raise OSError("Synthetic lost response after immutable storage")
            store.after_write = lost_ack
            with pytest.raises(OSError):
                await repo.create(**req)
            assert len(store.objects) == 1
            store.after_write = None
            result = await repo.create(**req)
            state, preview, keys, digest, model_key = staged(dsn, ident)
            blob = store.objects[("private-test", model_key)]
            assert (state, preview, keys) == ("saved", "absent", {})
            assert digest == blob.sha256 == hashlib.sha256(blob.data).hexdigest()
            assert await repo.create(**req) == result
            assert store.calls == 2
            assert await repo.validate_existing(
                workspace_id=workspace, assembly_id=ident, stored_bytes=blob.data,
            ) == req["manifest"]
            with pytest.raises(AssemblyError):
                await repo.create(**(req | {"name": "mutate"}))
        finally:
            await db.dispose()

    asyncio.run(run())


def test_registration_rechecks_after_storage_and_preserves_conflict(db_urls):
    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, team = (uuid4() for _ in range(4))
    seed(dsn, workspace, team, model, foreign, robot)
    ident = uuid4()

    async def run():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        store = ImmutableStub()
        try:
            repo = NormalizedAssembly(db, bucket="private-test")
            req = dict(workspace_id=workspace, actor_id="actor", assembly_id=ident, name="station",
                       manifest=scene(instance("part", model)), store=store)

            def concurrent_delete():
                change(dsn, "UPDATE assets SET deleted_at=now() WHERE id=%s", model)
            store.after_write = concurrent_delete
            with pytest.raises(AssemblyError, match="reference is unavailable"):
                await repo.create(**req)
            assert staged(dsn, ident)[:3] == ("staging", "absent", {})
            assert len(store.objects) == 1
            change(dsn, "UPDATE assets SET deleted_at=NULL WHERE id=%s", model)
            store.after_write = None
            index, blob = next(iter(store.objects.items()))
            store.objects[index] = type(blob).of(b"other", "application/json")
            with pytest.raises(ObjectDigestConflict):
                await repo.create(**req)
            assert staged(dsn, ident)[0] == "staging"
            assert store.objects[index].data == b"other"
        finally:
            await db.dispose()

    asyncio.run(run())
