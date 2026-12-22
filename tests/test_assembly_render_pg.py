"""Scoped assembly preview registration plus optional true VTK Render smoke."""
import asyncio
import base64
import hashlib
import io
import json
import os
from uuid import uuid4

import httpx
import pytest
from PIL import Image
from test_generation_queue_pg import change, prepare
from test_normalized_assembly_create_pg import ImmutableStub, staged
from test_normalized_assembly_pg import instance, scene, seed

from workshop_api.assembly_render import AssemblyPreviewError, AssemblyPreviewRenderer
from workshop_api.db import AsyncDatabase
from workshop_api.generated_delivery import VIEWS, ObjectDigestConflict
from workshop_api.normalized_assembly import AssemblyError, NormalizedAssembly, RigProfile
from workshop_api.render_client_v1 import PostRenderClient

pytest_plugins = ("test_postgresql_expand",)
TEAM_BYTES = b"synthetic source for simulated Render"
RIG_BYTES = b"""<robot name="fixture">
<link name="base"><visual><geometry><box size="0.3 0.3 0.3"/></geometry></visual></link>
<link name="flange"><visual><origin xyz="0.28 0 0"/><geometry><box size="0.6 0.1 0.1"/></geometry></visual></link>
<joint name="axis" type="revolute"><parent link="base"/><child link="flange"/>
<origin xyz="0 0 0.20"/><axis xyz="0 0 1"/><limit lower="-1" upper="1" effort="1" velocity="1"/>
</joint></robot>"""


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class Reader:
    def __init__(self, workspace, model, robot, team_bytes=TEAM_BYTES):
        self.workspace = workspace
        self.sources = {("workspace", model): team_bytes, ("library", robot): RIG_BYTES}
        self.calls = []

    async def read(self, *, workspace_id, ref):
        assert workspace_id == self.workspace
        self.calls.append(ref)
        payload = self.sources[ref.source, ref.asset_id]
        assert len(payload) == ref.size_bytes
        return payload


def write_sources(dsn, model, robot, team_bytes):
    change(dsn, "UPDATE assets SET size_bytes=%s,checksum=%s,scale_xyz='[2,2,2]' WHERE id=%s",
           len(team_bytes), digest(team_bytes), model)
    change(dsn, "UPDATE robot_library_assets SET size_bytes=%s,checksum=%s WHERE id=%s",
           len(RIG_BYTES), digest(RIG_BYTES), robot)


def fixture(dsn, workspace, team_bytes=TEAM_BYTES):
    model, foreign, robot, team = (uuid4() for _ in range(4))
    seed(dsn, workspace, team, model, foreign, robot)
    write_sources(dsn, model, robot, team_bytes)
    manifest = scene(
        instance("arm", robot, "library", positionMm=[5, 8, 0], joints={"axis": 0.27}),
        instance("tool", model, parentId="arm", linkId="flange", positionMm=[800, 0, 0],
                 rotationDeg=[0, 0, 90], scaleXYZ=[0.75, 1, 1]),
    )
    rig = {("library", robot): RigProfile(
        digest(RIG_BYTES), frozenset({"flange", "base"}), {"axis": (-1, 1)},
    )}
    return model, robot, manifest, rig


def sample_png(color):
    with io.BytesIO() as buf:
        Image.new("RGB", (512, 360), color).save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")


class RenderStub:
    def __init__(self):
        self.used = []
        self.views = {view: sample_png((index * 30, 10, 60)) for index, view in enumerate(VIEWS)}

    def call(self, action, files, **options):
        self.used.append((action, files, options))
        return {"views": self.views}


def test_required_preview_writes_manifest_then_all_six_before_ready(db_urls):
    dsn, url, workspace = prepare(db_urls)
    model, robot, manifest, rig = fixture(dsn, workspace)
    ident = uuid4()

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        store, render = ImmutableStub(), RenderStub()
        reader = Reader(workspace, model, robot)
        try:
            repo = NormalizedAssembly(db, bucket="private-test")
            params = dict(workspace_id=workspace, actor_id="actor", assembly_id=ident, name="station",
                          manifest=manifest, profiles=rig, store=store,
                          renderer=AssemblyPreviewRenderer(reader, render))
            def assert_hidden_before_complete():
                assert staged(dsn, ident)[:3] == ("staging", "absent", {})

            store.after_write = assert_hidden_before_complete
            receipt = await repo.create(**params)
            assert receipt.state == "saved"
            state, preview, keys, digest_, key = staged(dsn, ident)
            assert state == "saved" and preview == "ready" and set(keys) == set(VIEWS)
            root = key.rsplit("/", 1)[0]
            writes = list(store.objects)
            assert writes[:2] == [
                ("private-test", key), ("private-test", f"{root}/assembly-preview-manifest.json")
            ]
            published = json.loads(store.objects[writes[1]].data)
            assert published["assembly"] == digest_
            for view in VIEWS:
                assert store.objects["private-test", keys[view]].sha256 == published["views"][view]["sha256"]
            assert len(writes) == 8 and len(reader.calls) == 2
            action, files, options = render.used[0]
            assert action == "preview-six" and len(files) == 2
            assert options["rigs"] == [f"library-{robot.hex}"]
            arm, child = options["nodes"]
            assert arm["joints"] == {"axis": 0.27} and arm["position"] == [5, 8, 0]
            assert child["parentId"] == "arm" and child["linkId"] == "flange"
            assert child["rotation"] == [0, 0, 90] and child["scale"] == [1.5, 2, 2]
            assert await repo.create(**params) == receipt and len(render.used) == 1
        finally:
            await db.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize("fault", ["missing", "bad-png", "reader-changed", "source-drift", "mixed-preview"])
def test_preview_failure_keeps_assembly_invisible(db_urls, fault):
    dsn, url, workspace = prepare(db_urls)
    model, robot, manifest, rig = fixture(dsn, workspace)
    ident = uuid4()

    async def exercise():
        db = AsyncDatabase(url, allow_local_plaintext=True)
        store, render = ImmutableStub(), RenderStub()
        reader = Reader(workspace, model, robot)
        try:
            repo = NormalizedAssembly(db, bucket="private-test")
            req = dict(workspace_id=workspace, actor_id="actor", assembly_id=ident, name="fault",
                       manifest=manifest, profiles=rig, store=store,
                       renderer=AssemblyPreviewRenderer(reader, render))
            failure = AssemblyPreviewError
            if fault == "missing":
                del render.views["bottom"]
            elif fault == "bad-png":
                render.views["bottom"] = "not valid"
            elif fault == "reader-changed":
                reader.sources["workspace", model] = b"X"+TEAM_BYTES[1:]
            elif fault == "source-drift":
                store.after_write = lambda: change(
                    dsn, "UPDATE assets SET scale_xyz='[3,3,3]' WHERE id=%s", model,
                )
                failure = AssemblyError
            elif fault == "mixed-preview":
                def stop_after_manifest():
                    if len(store.objects) == 2:
                        raise OSError("Synthetic interruption")
                store.after_write = stop_after_manifest
                with pytest.raises(OSError):
                    await repo.create(**req)
                store.after_write = None
                render.views["bottom"] = sample_png("red")
                failure = ObjectDigestConflict
            with pytest.raises(failure):
                await repo.create(**req)
            assert staged(dsn, ident)[:3] == ("staging", "absent", {})
            if fault in ("missing", "bad-png", "reader-changed"):
                assert not store.objects
            if fault == "mixed-preview":
                assert len(store.objects) == 2  # Original manifest and immutable set descriptor only.
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_actual_vtk_assembly_six_previews(db_urls):
    origin = os.getenv("WORKSHOP_RENDER_POST_TEST_ORIGIN")
    token = os.getenv("WORKSHOP_RENDER_POST_TEST_TOKEN")
    if not origin or not token:
        pytest.skip("Requires a disposable loopback Render service.")
    assert httpx.URL(origin).host in {"127.0.0.1", "::1"}
    dsn, url, workspace = prepare(db_urls)
    with httpx.Client(timeout=30, trust_env=False) as transport:
        client = PostRenderClient(transport, origin=origin, token=token)
        team_bytes = client.call("demo", name="block")
        model, robot, manifest, rig = fixture(dsn, workspace, team_bytes)
        ident = uuid4()

        async def exercise():
            db = AsyncDatabase(url, allow_local_plaintext=True)
            store = ImmutableStub()
            try:
                repo = NormalizedAssembly(db, bucket="private-test")
                result = await repo.create(
                    workspace_id=workspace, actor_id="actor", assembly_id=ident, name="native",
                    manifest=manifest, profiles=rig, store=store,
                    renderer=AssemblyPreviewRenderer(Reader(workspace, model, robot, team_bytes), client),
                )
                assert result.state == "saved"
                state, preview, keys, _, _ = staged(dsn, ident)
                assert state == "saved" and preview == "ready" and set(keys) == set(VIEWS)
                hashes = set()
                for key in keys.values():
                    blob = store.objects["private-test", key]
                    with Image.open(io.BytesIO(blob.data)) as image:
                        assert image.size == (512, 360)
                        assert image.getbbox() is not None
                    hashes.add(blob.sha256)
                assert len(hashes) > 1
            finally:
                await db.dispose()

        asyncio.run(exercise())
