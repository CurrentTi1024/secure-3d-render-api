"""Real private Render HTTP fixture tests, opt-in with loopback worker and source fixtures."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from test_postgresql_expand import alembic
from test_robot_library_read_http_pg import seed

from workshop_api.common_config import VerifiedConfigAdmin
from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.robot_library_import import RenderRobotUploadValidator
from workshop_api.robot_library_upload import (
    VIEWS,
    InvalidRobotUpload,
    RobotLibraryUploader,
)

pytest_plugins = ("test_postgresql_expand",)


@pytest.fixture
def render_client():
    origin = os.getenv("WORKSHOP_CATALOG_RENDER_TEST_ORIGIN")
    token = os.getenv("WORKSHOP_CATALOG_RENDER_TEST_TOKEN")
    fixture_dir = os.getenv("WORKSHOP_CATALOG_FIXTURE_DIR")
    if not origin or not token or not fixture_dir:
        pytest.skip("Set disposable loopback Render origin/token and synthetic fixture directory.")
    url = httpx.URL(origin)
    if url.host not in {"127.0.0.1", "::1"}:
        pytest.fail("Refusing non-loopback Render fixture endpoint.")
    with httpx.Client(timeout=30, trust_env=False) as client:
        yield RenderRobotUploadValidator(PostRenderClient(client, origin=origin, token=token)), Path(fixture_dir)


def test_rejects_invalid_source_and_bad_preview_contract():
    class BrokenPreview:
        def call(self, action, _files, **_opts):
            if action == "inspect":
                return {"dimensions": [1, 2, 3]}
            return {"views": dict.fromkeys(VIEWS, "not-encoded!")}

    source = b"glTF\x02\x00\x00\x00\x14\x00\x00\x00" + b" " * 8
    render = RenderRobotUploadValidator(BrokenPreview())
    with pytest.raises(InvalidRobotUpload):
        asyncio.run(render.validate(b"glTF"))
    with pytest.raises(HTTPException) as raised:
        asyncio.run(render.validate(source))
    assert raised.value.status_code == 502


@pytest.mark.parametrize("fmt", ["glb", "urdf", "zip", "7z"])
def test_real_render_formats_are_reproducible(render_client, fmt):
    adapter, root = render_client
    data = (root / f"fixture.{fmt}").read_bytes()

    async def exercise():
        first = await adapter.validate(data)
        second = await adapter.validate(data)
        assert first == second
        assert first.file_format == fmt
        assert set(first.png_previews) == set(VIEWS)
        assert len(set(first.png_previews.values())) > 1
        metadata = json.loads(first.metadata_json)
        assert all(mm > 0 for mm in metadata["dimensions_mm"])
        if fmt == "glb":
            assert first.render_glb is None and metadata["rig"] is None
        else:
            assert first.render_glb.startswith(b"glTF")
            assert metadata["rig"]["controls"][0]["name"] == "open"

    asyncio.run(exercise())


def test_real_render_rejects_missing_urdf_dependency(render_client):
    adapter, root = render_client
    with pytest.raises(InvalidRobotUpload, match="Missing or ambiguous archive mesh path"):
        asyncio.run(adapter.validate((root / "missing.urdf").read_bytes()))


def test_render_output_and_original_are_saved_privately(db_urls, render_client):
    adapter, root = render_client
    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    _, vendor, category, _ = seed(dsn)
    from uuid import UUID

    class MemoryStorage:
        def __init__(self):
            self.objects = {}

        async def create_or_same(self, *, bucket, key, data, content_type):
            assert bucket == "private-robot-lib"
            assert self.objects.setdefault(key, (data, content_type)) == (data, content_type)

    async def exercise():
        db = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0), allow_local_plaintext=True)
        store = MemoryStorage()
        importer = RobotLibraryUploader(db, bucket="private-robot-lib", storage=store, validator=adapter)
        admin, ident = VerifiedConfigAdmin("ops"), uuid4()
        original = (root / "fixture.7z").read_bytes()
        try:
            draft = await importer.upload_draft(
                admin, request_id=ident, vendor=UUID(vendor), category=UUID(category),
                model_name="catalog GLB visual", upload=original,
            )
            assert draft.ready and draft.status == "draft"
            prefix = f"robotic_workshop/robot_library/other/arm/{ident}"
            assert store.objects[f"{prefix}/model.7z"] == (original, "application/x-7z-compressed")
            assert store.objects[f"{prefix}/render.glb"][0].startswith(b"glTF")
            manifest = json.loads(store.objects[f"{prefix}/manifest.json"][0])
            for name, digest in manifest["render_artifacts"].items():
                assert hashlib.sha256(store.objects[f"{prefix}/{name}"][0]).hexdigest() == digest
            for view in VIEWS:
                data = store.objects[f"{prefix}/previews/{view}.png"][0]
                assert hashlib.sha256(data).hexdigest() == manifest["previews"][view]
            published = await importer.publish(admin, ident)
            assert published.ready and published.status == "published"
        finally:
            await db.dispose()

    asyncio.run(exercise())
