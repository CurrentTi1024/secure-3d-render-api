"""Real PG qualification and VTK CellPicker via the staged protected HTTP entrypoint."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_generation_queue_pg import change, prepare
from test_normalized_assembly_pg import instance, seed
from test_stage_app_pg import ORIGIN, reader

from workshop_api.db import AsyncDatabase
from workshop_api.normalized_assembly import NormalizedAssembly, RigProfile
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope
from workshop_api.routes.normalized_assemblies import assembly_editor_router
from workshop_api.stage_app import create_stage_app

pytest_plugins = ("test_postgresql_expand",)


def test_scoped_pick_hit_link_miss_and_not_authorized(db_urls):
    origin = os.getenv("WORKSHOP_CATALOG_RENDER_TEST_ORIGIN")
    source = os.getenv("WORKSHOP_CATALOG_FIXTURE_DIR")
    token = os.getenv("WORKSHOP_CATALOG_RENDER_TEST_TOKEN")
    if not origin or not source or not token:
        pytest.skip("Requires synthetic fixtures and real loopback Render.")
    if httpx.URL(origin).host not in {"127.0.0.1", "::1"}:
        pytest.fail("Live test requires an isolated loopback Render.")
    dsn, url, workspace = prepare(db_urls)
    model, foreign, robot, other = (uuid4() for _ in range(4))
    seed(dsn, workspace, other, model, foreign, robot)
    glb = (Path(source) / "fixture.glb").read_bytes()
    urdf = b'<robot name="pick"><link name="base"><visual><geometry><box size=".3 .3 .3"/></geometry></visual></link></robot>'
    import hashlib

    for table, ident, payload in (("assets", model, glb), ("robot_library_assets", robot, urdf)):
        change(dsn, f"UPDATE {table} SET size_bytes=%s,checksum=%s WHERE id=%s",
               len(payload), hashlib.sha256(payload).hexdigest(), ident)
    selected = None

    async def editor():
        return selected

    class Sources:
        workspace_id = workspace

        async def authorize(self, candidate):
            return candidate == workspace

        async def profiles_for(self, manifest):
            return {("library", robot): RigProfile(
                hashlib.sha256(urdf).hexdigest(), frozenset({"base"}), {},
            )}

        async def read(self, *, workspace_id, ref):
            assert workspace_id == workspace
            return {model: glb, robot: urdf}[ref.asset_id]

    async def incoming(*, workspace_id, actor_id):
        assert workspace_id == workspace and actor_id == "actor"
        return Sources()

    async def run():
        nonlocal selected
        db = AsyncDatabase(url, allow_local_plaintext=True)
        repo = NormalizedAssembly(db, bucket="private-test")
        with httpx.Client(timeout=30, trust_env=False) as native:
            render = PostRenderClient(native, origin=origin, token=token)
            router = assembly_editor_router(repo, editor_scope=generation_editor_scope(db, editor),
                                            source_factory=incoming, render_client=render, store=None)
            app = create_stage_app(db, origin=ORIGIN, verified_reader=reader, verified_editor=editor,
                                   additional_routers=(router,))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                         headers={"x-workshop": "1", "origin": ORIGIN}) as web:
                path = "/api/assemblies/v1/pick"
                options = {"frameSeq": 7, "point": [.5,.5], "view": "front", "center": [0,0,0],
                           "span": 2000, "azimuth": 0, "elevation": 0, "manifest": {
                               "schemaVersion": 1, "instances": [instance("arm", robot, "library")],
                           }}
                assert (await web.post(path, json=options)).status_code == 401
                selected = VerifiedEditor("event", "actor", "team", frozenset({"team"}))
                denied = await web.post(path+"?teamId=second", json=options)
                assert denied.json()["code"] == 403
                hit = await web.post(path, json=options)
                assert hit.json()["data"] == {"frameSeq": 7, "hit": {"instanceId": "arm", "linkId": "base"}}, hit.text
                miss = await web.post(path, json=options | {"point": [.01,.01], "frameSeq": 8})
                assert miss.json()["data"] == {"frameSeq": 8, "hit": None}, miss.text
                command = options | {"manifest": {"schemaVersion": 1, "instances": [instance("part", model)]}}
                static = await web.post(path, json=command)
                assert static.json()["data"] == {"frameSeq": 7, "hit": {"instanceId": "part", "linkId": None}}
                invalid = await web.post(path, json=options | {"point": [-.1,0]})
                assert invalid.json()["code"] == 422 and invalid.json()["data"] is None
                invalid = await web.post(path, json=options | {"frameSeq": True})
                assert invalid.json()["code"] == 422
                frame_payload = {key: value for key, value in options.items() if key != "point"}
                frame_payload["selected"] = "part"
                frame_payload["manifest"] = {"schemaVersion": 1, "instances": [
                    instance("arm", robot, "library", rotationDeg=[0, 0, 90]),
                    instance("part", model, parentId="arm", linkId="base"),
                ]}
                attached = await web.post("/api/assemblies/v1/frame", json=frame_payload)
                frame = attached.json()["data"]
                assert frame is not None, attached.text
                assert frame["selected"] == "part" and frame["frameSeq"] == 7
                assert frame["localRight"] == pytest.approx([0, 0, -1], abs=1e-8)
                assert frame["localUp"] == pytest.approx([1, 0, 0], abs=1e-8)
                denied = await web.post(path, json=options | {"manifest": {
                    "schemaVersion": 1, "instances": [instance("outside", foreign)],
                }})
                assert denied.json()["code"] == 422 and denied.json()["data"] is None
        await db.dispose()

    asyncio.run(run())
    assert change(dsn, "SELECT count(*) FROM assets WHERE workspace_id=%s AND source='assembly'",
                  workspace) == [(0,)]
