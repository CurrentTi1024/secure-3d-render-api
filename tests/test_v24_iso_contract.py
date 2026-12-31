"""Legacy and real ISO manifests are distinct, additive server contracts."""

import asyncio
import base64
import io
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image

from workshop_api.generation_service import make_summary
from workshop_api.platform.editor import _views, _write_set
from workshop_api.platform.metadata import Preview, _metadata, normalized_asset_projection
from workshop_api.preview_views import ORTHOGONAL_VIEWS, PREVIEW_VIEWS, available_views
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.render_response import validate_render_data
from workshop_api.robot_library_import import RenderRobotUploadValidator


def manifests(names):
    keys = {v: f"asset/previews/{v}.png" for v in names}
    manifest = {v: {"key": k, "contentType": "image/png"} for v, k in keys.items()}
    return keys, manifest


@pytest.mark.parametrize("names", [ORTHOGONAL_VIEWS, PREVIEW_VIEWS])
def test_availability_from_committed_descriptors(names):
    keys, manifest = manifests(names)
    assert available_views(manifest, keys) == list(names)
    assert available_views(None, keys) == []
    manifest["front"]["key"] = "wrong"
    assert available_views(manifest, keys) == [view for view in names if view != "front"]


def test_summary_hides_uncommitted_or_deleted():
    keys, manifest = manifests(PREVIEW_VIEWS)
    now = datetime.now(timezone.utc)
    row = dict(
        id=uuid4(),
        attempt_no=1,
        phase="pending_review",
        error_code=None,
        execution_state="succeeded",
        paused=False,
        updated_by="x",
        name="SINGLE-X",
        source_type="image",
        created_by="x",
        created_at=now,
        last_update=now,
        can_retry=False,
        can_delete=True,
        can_cancel=False,
        file_manifest={"views": manifest},
        is_deleted=False,
    )
    assert make_summary(row, detail=True)["availableViews"] == list(PREVIEW_VIEWS)
    assert make_summary(dict(row, phase="running"))["availableViews"] == []
    assert make_summary(dict(row, phase="saved", is_deleted=True))["availableViews"] == []
    asset_manifest = {
        v: {**desc, "bytes": 24, "sha256": "0" * 64, "etag": "synthetic"}
        for v, desc in manifest.items()
    }
    asset_manifest["model"] = {
        "key": "asset/model.glb",
        "contentType": "model/gltf-binary",
        "bytes": 24,
        "sha256": "1" * 64,
        "etag": "synthetic",
    }
    asset = dict(
        id=uuid4(),
        kind="single",
        source="upload",
        name="SINGLE-X",
        format="glb",
        revision=0,
        editable=True,
        created_at=now,
        updated_at=now,
        file_manifest={
            "model": asset_manifest["model"],
            "views": {k: v for k, v in asset_manifest.items() if k != "model"},
        },
        updated_by="x",
        is_deleted=False,
    )
    assert _metadata(normalized_asset_projection(asset))["availableViews"] == list(PREVIEW_VIEWS)
    assert Preview(assetId=uuid4(), expectedRevision=0, view="iso").view == "iso"


def png_views(names):
    result = {}
    for i, name in enumerate(names):
        buf = io.BytesIO()
        Image.new("RGBA", (512, 360), (i * 20, 100, 120, 255)).save(buf, format="PNG")
        result[name] = base64.b64encode(buf.getvalue()).decode()
    return result


def test_render_and_editor_require_exact_seven():
    data = dict(
        views=png_views(PREVIEW_VIEWS),
        approximate=False,
        originalTriangles=12,
        renderedTriangles=12,
        dimensionsMm=[1, 2, 3],
    )
    assert validate_render_data("preview-views", data, interaction_proxy=True) == data
    assert set(_views(data, PREVIEW_VIEWS)) == set(PREVIEW_VIEWS)
    bad = dict(data, views=png_views(ORTHOGONAL_VIEWS))
    with pytest.raises(HTTPException):
        validate_render_data("preview-views", bad, interaction_proxy=True)
    with pytest.raises(HTTPException):
        _views(bad, PREVIEW_VIEWS)
    assert set(_views(bad)) == set(ORTHOGONAL_VIEWS)

    class FakeRenderer:
        options = []

        def call(self, action, _parts, **opts):
            assert action == "preview-views"
            self.options.append(opts)
            return data

    renderer = FakeRenderer()
    source = b"glTF\x02\x00\x00\x00\x14\x00\x00\x00" + b" " * 8
    validator = RenderRobotUploadValidator(renderer, display_proxy=True, seven_views=True)
    assert set(asyncio.run(validator.validate(source)).png_previews) == set(PREVIEW_VIEWS)
    assert "catalogQuality" not in renderer.options[-1]
    assert set(
        asyncio.run(validator.validate(source, catalog_quality=True)).png_previews
    ) == set(PREVIEW_VIEWS)
    assert renderer.options[-1]["catalogQuality"] is True


def test_write_set_seven_distinct_objects():
    class Store:
        def __init__(self):
            self.keys = []

        async def put_bytes(self, bucket, key, data, mime):
            self.keys.append(key)
            return "etag"

        async def verify(self, bucket, key, sha, size, mime):
            return "etag"

    store = Store()
    previews = _views({"views": png_views(PREVIEW_VIEWS)}, PREVIEW_VIEWS)
    model, keys, manifest, extras = asyncio.run(
        _write_set(
            store, "bucket", "asset", "glb", b"model", previews, view_names=PREVIEW_VIEWS
        )
    )
    assert model == "asset/model.glb"
    assert len(set(store.keys)) == 8
    assert available_views(manifest, keys) == list(PREVIEW_VIEWS)
    assert extras == []


def test_private_preview_uses_canonical_render_wire_contract():
    raw = b"glTF" + bytes(16)
    data = dict(
        views=png_views(PREVIEW_VIEWS),
        approximate=False,
        originalTriangles=12,
        renderedTriangles=12,
        dimensionsMm=[10, 20, 30],
    )

    def reply(request):
        assert str(request.url) == "http://render.test/api/render/v1/preview-views"
        assert request.method == "POST"
        assert bool(request.headers["X-API-Key"])
        body = request.read()
        assert b"X-Render-Asset-Sha256:" in body
        assert b"X-Render-Asset-Bytes: 20" in body
        assert b"interactionProxy" in body
        return httpx.Response(200, json={"code": 0, "message": "Success", "data": data})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        render = PostRenderClient(
            client,
            origin="http://render.test",
            token="test-token-of-at-least-24-characters",
            canonical=True,
        )
        assert render.call("preview-views", {"asset": raw}, interactionProxy=True) == data


def test_legacy_iso_preview_404_before_object_read():
    from contextlib import asynccontextmanager

    from workshop_api.generation_service import GenerationService

    class DB:
        @asynccontextmanager
        async def transaction(self):
            yield None

    class NeverRead:
        async def get(self, *args):
            pytest.fail("A nonexistent legacy ISO must not be fetched")

    keys, manifest = manifests(ORTHOGONAL_VIEWS)

    class Service(GenerationService):
        async def check_scope(self, *args, **kwargs):
            pass

        async def get_view(self, *args):
            return dict(
                attempt_no=1,
                phase="pending_review",
                is_deleted=False,
                file_manifest=manifest,
                preview_keys=keys,
                revision=0,
                bucket="bucket",
            )

    with pytest.raises(HTTPException) as err:
        asyncio.run(Service(DB(), NeverRead()).preview(None, uuid4(), 1, "iso"))
    assert err.value.status_code == 404


@pytest.mark.parametrize(
    "mode,size,color",
    [
        ("RGBA", (511, 360), (1, 2, 3, 255)),
        ("RGBA", (512, 360), (1, 2, 3, 0)),
        ("RGB", (512, 360), (1, 2, 3)),
    ],
)
def test_new_editor_accepts_flexible_visible_native_preview(mode, size, color):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format="PNG")
    views = png_views(PREVIEW_VIEWS)
    views["iso"] = base64.b64encode(buf.getvalue()).decode()
    if mode == "RGBA" and color[-1] == 0:
        with pytest.raises(HTTPException) as raised:
            _views({"views": views}, PREVIEW_VIEWS)
        assert raised.value.status_code == 502
    else:
        assert _views({"views": views}, PREVIEW_VIEWS)["iso"] == buf.getvalue()
