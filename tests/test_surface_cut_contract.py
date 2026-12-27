"""Private client and public model validation without network or external dependencies."""

import asyncio
import base64
import hashlib
import io
import json
import math
import random
import struct
import threading
import zlib
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from anyio import CapacityLimiter
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
from pydantic import ValidationError

from workshop_api.platform.surface_cut import (
    CutPreview,
    CutPrismPreview,
    CutSource,
    make_recipe,
    native_call,
    require_stable_anchor,
    valid_stored_recipe,
)
from workshop_api.render_client_v1 import PostRenderClient

ALGORITHM = "surface-window-v1"
PRISM_ALGORITHM = "surface-prism-v2"


def glb(tag):
    raw = json.dumps({"asset": {"version": "2.0"}, "extras": tag}).encode()
    raw += b" " * ((-len(raw)) % 4)
    return (
        b"glTF"
        + struct.pack("<II", 2, 20 + len(raw))
        + struct.pack("<I", len(raw))
        + b"JSON"
        + raw
    )


def png(color="white", size=(1000, 700), mode="RGB"):
    f = io.BytesIO()
    Image.new(mode, size, color).save(f, "PNG")
    return base64.b64encode(f.getvalue()).decode()


def fixture():
    source, derived = glb("source"), glb("edited")
    options = {
        "algorithm": ALGORITHM,
        "sourceSha256": hashlib.sha256(source).hexdigest(),
        "cutterMinM": [-0.01, -0.02, 0.03],
        "cutterMaxM": [0.01, 0.02, 0.05],
        "view": "front",
    }
    data = {
        **options,
        "sourceFaces": 12,
        "resultFaces": 24,
        "derivedSha256": hashlib.sha256(derived).hexdigest(),
        "anchorCompensationM": [0, 0, 0],
        "previewPng": png(),
        "sourcePreviewPng": png("black"),
    }
    return source, derived, options, data


def prism_fixture(selection=None, *, through=False):
    source, derived, legacy, data = fixture()
    opts = {
        "algorithm": PRISM_ALGORITHM,
        "sourceSha256": legacy["sourceSha256"],
        "selectionView": "front",
        "projectionId": "c" * 64,
        "selection": selection or {"shape": "ellipse", "bbox": [0.1, 0.2, 0.8, 0.9]},
        "depthMm": 500 if through else 25.0,
        "through": through,
        "view": "iso",
    }
    data = {k: v for k, v in data.items() if k not in ("cutterMinM", "cutterMaxM")}
    return source, derived, opts, {**data, **opts}


def projection_fixture(view="front"):
    source = glb("source")
    opts = {
        "algorithm": PRISM_ALGORITHM,
        "sourceSha256": hashlib.sha256(source).hexdigest(),
        "view": view,
    }
    basis = {
        "front": ([1, 0, 0], [0, 1, 0], 500),
        "back": ([-1, 0, 0], [0, 1, 0], 500),
        "right": ([0, 0, -1], [0, 1, 0], 800),
        "left": ([0, 0, 1], [0, 1, 0], 800),
        "top": ([1, 0, 0], [0, 0, -1], 200),
        "bottom": ([-1, 0, 0], [0, 0, -1], 200),
    }
    right, up, depth = basis[view]
    payload = {
        **opts, "sourceFaces": 12, "projectionId": "c" * 64,
        "boundsMinM": [-1.0, 0.2, -0.1], "boundsMaxM": [-0.2, 0.4, 0.4],
        "width": 1000, "height": 700,
        "spanM": 1.12 * math.hypot(0.8, 0.2, 0.5),
        "centerM": [-0.6, 0.3, 0.15], "right": right, "up": up,
        "depthMaxMm": depth, "imagePng": png(),
    }
    return source, opts, payload


def client(handler):
    return PostRenderClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        origin="http://127.0.0.1:8921",
        token="x" * 32,
        canonical=True,
    )


def response(data):
    return httpx.Response(200, json={"code": 0, "message": "Success", "data": data})


def test_private_preview_and_derive_digest_bound():
    source, derived, options, data = fixture()

    def handler(req):
        assert req.method == "POST"
        assert req.headers["X-API-Key"] == "x" * 32
        assert b'name="file"' in req.content and b'name="options"' in req.content
        from test_render_request_integrity import wire_parts

        wire_parts(req, {"file": source})
        if req.url.path.endswith("preview"):
            return response(data)
        assert req.url.path.endswith("derive")
        return httpx.Response(
            200,
            content=derived,
            headers={
                "content-type": "model/gltf-binary",
                "x-glb-sha256": data["derivedSha256"],
                "x-glb-source-sha256": options["sourceSha256"],
            },
        )

    api = client(handler)
    assert api.surface_cut("surface-cut-preview", source, **options) == data
    expected = {k: v for k, v in options.items() if k != "view"}
    assert (
        api.surface_cut(
            "surface-cut-derive",
            source,
            **expected,
            expectedDerivedSha256=data["derivedSha256"],
        )
        == derived
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"sourceSha256": "0" * 64},
        {"derivedSha256": "0" * 63},
        {"sourceFaces": True},
        {"resultFaces": 1_000_001},
        {"sourceFaces": 1_000_001},
        {"anchorCompensationM": [0, float("inf"), 0]},
        {"view": "left"},
        {"cutterMinM": [0, 0, 0]},
        {"previewPng": "iVBORw0KGgo"},
        {"sourcePreviewPng": "iVBORw0KGgo"},
        {"sourcePreviewPng": png("black", (900, 700))},
        {"modelBytes": "must reject unknown fields"},
    ],
)
def test_render_preview_malformed_rejected(patch):
    source, _derived, options, data = fixture()
    api = client(
        lambda req: httpx.Response(
            200,
            content=json.dumps(
                {"code": 0, "message": "OK", "data": {**data, **patch}}
            ).encode(),
            headers={"content-type": "application/json"},
        )
    )
    with pytest.raises(HTTPException) as exc:
        api.surface_cut("surface-cut-preview", source, **options)
    assert exc.value.status_code == 502


def test_capability_exact_bounds_and_no_unknown_fields():
    src, _d, opts, data = fixture()
    capability = {
        "algorithm": ALGORITHM,
        "sourceSha256": opts["sourceSha256"],
        "sourceFaces": 12,
        "boundsMinM": [-0.1, -0.05, -0.04],
        "boundsMaxM": [0.1, 0.05, 0.04],
    }
    req = {k: opts[k] for k in ("algorithm", "sourceSha256")}
    assert (
        client(lambda r: response(capability)).surface_cut("surface-cut-capability", src, **req)
        == capability
    )
    with pytest.raises(HTTPException):
        client(
            lambda r: response({**capability, "previewPng": data["previewPng"]})
        ).surface_cut("surface-cut-capability", src, **req)


@pytest.mark.parametrize(
    "header,body",
    [
        ("x-glb-sha256", "wrong"),
        ("x-glb-source-sha256", "wrong"),
        ("body", b"wrong"),
    ],
)
def test_private_derive_rejects_digest_or_binary_mismatch(header, body):
    src, derived, opts, data = fixture()
    headers = {
        "content-type": "model/gltf-binary",
        "x-glb-sha256": data["derivedSha256"],
        "x-glb-source-sha256": opts["sourceSha256"],
    }
    if header == "body":
        derived = body
    else:
        headers[header] = body
    api = client(lambda r: httpx.Response(200, content=derived, headers=headers))
    req = {k: v for k, v in opts.items() if k != "view"}
    with pytest.raises(HTTPException) as error:
        api.surface_cut(
            "surface-cut-derive", src, **req, expectedDerivedSha256=data["derivedSha256"]
        )
    assert error.value.status_code == 502


@pytest.mark.parametrize(
    "lo,hi",
    [
        ([True, 0, 0], [1, 1, 1]),
        (["0", 0, 0], [1, 1, 1]),
        ([0, 0, 0], [0, 1, 1]),
        ([0, 0, 0], [0.00001, 1, 1]),
        ([0, 0, 0], [1, 1, 21]),
        ([0, 0, float("nan")], [1, 1, 1]),
    ],
)
def test_public_input_strict_box(lo, hi):
    with pytest.raises(ValidationError):
        CutPreview(
            assetId=uuid4(), expectedRevision=0, cutterMinM=lo, cutterMaxM=hi, view="front"
        )


def test_no_shift_allowed():
    require_stable_anchor({"anchorCompensationM": [0, 0, 0]})
    with pytest.raises(HTTPException) as e:
        require_stable_anchor({"anchorCompensationM": [0.001, 0, 0]})
    assert e.value.status_code == 422


def test_iso_is_review_only_and_same_recipe():
    source, _, opts, data = fixture()
    opts["view"] = "iso"
    data["view"] = "iso"
    assert (
        CutPreview(
            assetId=uuid4(),
            expectedRevision=0,
            cutterMinM=opts["cutterMinM"],
            cutterMaxM=opts["cutterMaxM"],
            view="iso",
        ).view
        == "iso"
    )
    assert (
        client(lambda r: response(data)).surface_cut("surface-cut-preview", source, **opts)
        == data
    )


def test_pair_mandatory_and_combined_size_cap():
    from workshop_api.platform.surface_cut_transport import validate_cut_data

    _, _, opts, data = fixture()
    incomplete = dict(data)
    incomplete.pop("sourcePreviewPng")
    with pytest.raises(HTTPException):
        validate_cut_data("surface-cut-preview", incomplete, opts)
    raw = Image.frombytes("RGB", (1000, 700), random.Random(123).randbytes(1000 * 700 * 3))
    f = io.BytesIO()
    raw.save(f, "PNG")
    paired = base64.b64encode(f.getvalue()).decode()
    assert len(f.getvalue()) < 3 * 1024**2 and 2 * len(f.getvalue()) > 7 * 1024**2 // 2
    with pytest.raises(HTTPException):
        validate_cut_data(
            "surface-cut-preview",
            {**data, "previewPng": paired, "sourcePreviewPng": paired},
            opts,
        )


def test_native_call_cancellation_waits_for_real_thread():
    async def scenario():
        started, release = threading.Event(), threading.Event()

        def work():
            started.set()
            assert release.wait(3)
            return 42

        task = asyncio.create_task(native_call(work, CapacityLimiter(1)))
        try:
            while not started.is_set():
                await asyncio.sleep(0.005)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def _chunk(kind, payload):
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload))
    )


def _rgba_render_like(size):
    """Match the renderer's fresh PIL RGB(A) PNG writer settings."""
    f = io.BytesIO()
    raw = random.Random(123).randbytes(size[0] * size[1] * 4)
    Image.frombytes("RGBA", size, raw).save(f, "PNG", compress_level=2)
    return f.getvalue()


def _png_polyglot(size, attack):
    f = io.BytesIO()
    im = Image.new("RGB", size)
    im.save(f, "PNG")
    raw = f.getvalue()
    payload = b"glTF secret model payload"
    if attack == "trailing":
        return raw + payload
    if attack == "crc":
        return raw[:-1] + bytes([raw[-1] ^ 1])
    if attack in ("text", "compressed-text", "international-text"):
        f = io.BytesIO()
        info = PngImagePlugin.PngInfo()
        if attack == "international-text":
            info.add_itxt("payload", payload.decode(), zip=True)
        else:
            info.add_text("payload", payload.decode(), zip=attack == "compressed-text")
        im.save(f, "PNG", pnginfo=info)
        return f.getvalue()
    header = raw[:33]
    raster = bytes((size[0] * 3 + 1) * size[1])
    compressed = zlib.compress(raster)
    if attack == "idat-trailing":
        compressed += payload
    elif attack == "idat-second-stream":
        compressed += zlib.compress(payload)
    elif attack == "idat-inflate":
        compressed = zlib.compress(raster + bytes(1024 * 1024))
    elif attack == "idat-truncated":
        compressed = compressed[:-4]
    elif attack == "invalid-filter":
        compressed = zlib.compress(b"\x05" + raster[1:])
    elif attack == "excess-chunks":
        return (
            header
            + b"".join(_chunk(b"IDAT", bytes([x])) for x in compressed)
            + _chunk(b"IEND", b"")
        )
    else:
        raise AssertionError(attack)
    return header + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


@pytest.mark.parametrize("key", ["previewPng", "sourcePreviewPng"])
@pytest.mark.parametrize(
    "attack",
    [
        "trailing",
        "crc",
        "text",
        "compressed-text",
        "international-text",
        "idat-trailing",
        "idat-second-stream",
        "idat-inflate",
        "idat-truncated",
        "invalid-filter",
        "excess-chunks",
    ],
)
def test_pair_rejects_non_raster_payload(key, attack):
    src, _, opts, data = fixture()
    malformed = base64.b64encode(_png_polyglot((1000, 700), attack)).decode()
    with pytest.raises(HTTPException) as error:
        client(lambda req: response({**data, key: malformed})).surface_cut(
            "surface-cut-preview", src, **opts
        )
    assert error.value.status_code == 502


def test_render_like_multichunk_rgba_and_ordinary_rgb_preserved():
    from workshop_api.platform.surface_cut_transport import decode_png

    size = (1000, 700)
    raw = _rgba_render_like(size)
    assert raw.count(b"IDAT") > 1
    assert decode_png(base64.b64encode(raw).decode(), size) == raw
    image = png("black", size)
    assert decode_png(image, size) == base64.b64decode(image)


@pytest.mark.parametrize("attack", ["trailing", "text", "idat-trailing", "idat-inflate", "crc"])
def test_derivative_six_rejects_invalid_preview_before_storage(attack):
    from workshop_api.platform.metadata import VIEWS
    from workshop_api.platform.surface_cut_transport import decode_surface_views

    size = (512, 360)
    raw = _rgba_render_like(size)
    encoded = base64.b64encode(raw).decode()
    views = {name: encoded for name in VIEWS}
    assert decode_surface_views({"views": views}) == {name: raw for name in VIEWS}
    views["bottom"] = base64.b64encode(_png_polyglot(size, attack)).decode()
    with pytest.raises(HTTPException) as error:
        decode_surface_views({"views": views})
    assert error.value.status_code == 502


def test_derivative_six_rejects_extra_missing_wrong_dimension():
    from workshop_api.platform.metadata import VIEWS
    from workshop_api.platform.surface_cut_transport import decode_surface_views

    image = png("black", (512, 360))
    views = {name: image for name in VIEWS}
    for malformed in (
        {**views, "extra": image},
        {k: v for k, v in views.items() if k != "bottom"},
        {**views, "bottom": png("black", (1000, 700))},
    ):
        with pytest.raises(HTTPException):
            decode_surface_views({"views": malformed})


@pytest.mark.parametrize("route", ["preview", "apply"])
def test_public_route_rejects_render_non_raster_bytes(monkeypatch, route):
    """Exercise the actual public ASGI route/envelope with synthetic DB/storage doubles."""
    from workshop_api.app import create_v23_app
    from workshop_api.platform import surface_cut as cut
    from workshop_api.platform.identity import Principal
    from workshop_api.preview_views import PREVIEW_VIEWS as VIEWS

    source, derived, opts, data = fixture()
    actor, team, workspace, asset = "tester", "T001", uuid4(), uuid4()
    p = Principal(actor, False, workspace, team, True, True, (team,), ())
    preview_id = uuid4()
    row = {
        "id": asset,
        "kind": "single",
        "format": "glb",
        "source": "ai", "attempt_id": uuid4(),
        "editable": True,
        "published_ref": None,
        "assembly_dependencies": [],
        "extra_files": [],
        "joint_preset": {},
        "scale_xyz": [1, 1, 1],
        "bucket": "test-bucket",
        "model_key": f"robotic_workshop/3d_workbench/{team}/2026/12/23/assets/{asset}/model.glb",
        "dimensions": {},
        "revision": 0,
    }
    row["file_manifest"] = {"model": {"key": row["model_key"], "sha256": opts["sourceSha256"]}}
    intent = {
        "source_sha": opts["sourceSha256"], "admin_role_create_time": None,
        "derived_sha": data["derivedSha256"],
        "recipe": {k: v for k, v in opts.items() if k != "view"},
        "result_faces": data["resultFaces"],
    }
    database_calls = []

    class Query:
        def __init__(self, value):
            self.value = value

        def mappings(self):
            return self

        def one_or_none(self):
            return self.value

    class DB:
        async def check_schema(self):
            pass

        async def dispose(self):
            pass

        @asynccontextmanager
        async def transaction(self):
            yield self

        async def execute(self, query, params):
            statement = str(query)
            database_calls.append(statement.strip())
            if "SELECT * FROM workbench.asset_write_ops" in statement:
                return Query(None)
            if "SELECT * FROM workbench.surface_cut_intents" in statement:
                return Query(intent)
            return Query(None)

        async def scalar(self, query, params):
            statement = str(query)
            database_calls.append(statement.strip())
            if "JOIN workbench.generation_jobs" in statement:
                return True
            if "SELECT EXISTS" in statement:
                return False
            if "UPDATE workbench.asset_write_ops" in statement:
                return uuid4()
            raise AssertionError(statement)

    class Identity:
        async def resolve(self, request: Request):
            return p

        async def resolve_fresh(self, request: Request):
            return p

    class Renderer:
        def surface_cut(self, action, raw, **options):
            assert raw == source
            if action == "surface-cut-derive":
                return derived
            assert action == "surface-cut-preview"
            hidden = base64.b64encode(_png_polyglot((1000, 700), "trailing")).decode()
            return {**data, "sourcePreviewPng": hidden}

        def call(self, action, files, **options):
            assert action == "preview-views"
            assert files["asset"] == derived
            assert options["interactionProxy"]
            assert options["allow_integrity_retry"] is False
            views = {name: png("black", (512, 360), mode="RGBA") for name in VIEWS}
            hidden = _png_polyglot((512, 360), "text")
            views["bottom"] = base64.b64encode(hidden).decode()
            return {
                "views": views,
                "approximate": False,
                "originalTriangles": data["resultFaces"],
                "renderedTriangles": data["resultFaces"],
                "dimensionsMm": [100, 100, 100],
            }

    async def asset_row(*args, **kwargs):
        return row

    async def no_op(*args, **kwargs):
        pass

    async def get_source(*args, **kwargs):
        return source

    storage_calls = []

    async def forbidden_write(*args, **kwargs):
        storage_calls.append("unexpected write")
        raise AssertionError("Rejected raster must never be written")

    monkeypatch.setattr(cut, "asset_row", asset_row)
    monkeypatch.setattr(cut, "lock_names", no_op)
    monkeypatch.setattr(cut, "recheck_workspace", no_op)
    monkeypatch.setattr(cut, "get_verified", get_source)
    monkeypatch.setattr(cut, "_write_set", forbidden_write)
    db, identity = DB(), Identity()
    router = cut.create_surface_cut_router(
        db, identity, SimpleNamespace(bucket=row["bucket"]), Renderer(), enabled=True
    )
    app = create_v23_app(db, origin="http://127.0.0.1", identity=identity, routers=[router])
    target = {"assetId": str(asset), "expectedRevision": 0}
    body = (
        {**target, **{k: opts[k] for k in ("view", "cutterMinM", "cutterMaxM")}}
        if route == "preview"
        else {**target, "previewId": str(preview_id), "requestId": str(uuid4())}
    )
    with TestClient(app) as test_client:
        response = test_client.post(
            f"/api/workbench/v1/editor/surface-cut-{route}",
            json=body,
            headers={"Authorization": "Bearer test-token"},
        )
    assert response.status_code == 502, response.text
    assert response.json()["code"] == 502
    assert response.json()["data"] is None
    assert response.headers["cache-control"] == "private, no-store"
    assert "glTF" not in response.text
    assert storage_calls == []
    if route == "preview":
        assert not any("INSERT INTO workbench.surface_cut_intents" in q for q in database_calls)
    else:
        assert any("INSERT INTO workbench.asset_write_ops" in q for q in database_calls)
        assert any("SET state='failed'" in q for q in database_calls)
        assert not any("UPDATE workbench.assets" in q for q in database_calls)


def test_noncanonical_base64_padding_bits_rejected():
    from workshop_api.platform.surface_cut_transport import decode_png

    value = next(v for v in (png("black"), png("red"), png("white")) if v.endswith("="))
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    i = -3 if value.endswith("==") else -2
    index = alphabet.index(value[i])
    altered = value[:i] + alphabet[index + 1] + value[i + 1 :]
    assert base64.b64decode(altered, validate=True) == base64.b64decode(value, validate=True)
    with pytest.raises(HTTPException):
        decode_png(altered, (1000, 700))


def test_real_vtk_golden_pair_is_preserved():
    from workshop_api.platform.surface_cut_transport import decode_png

    root = Path(__file__).parent / "fixtures" / "surface-cut-png-golden"
    before, after = [
        (root / f"shallow-iso-{view}.png").read_bytes() for view in ("before", "after")
    ]
    assert before != after
    assert decode_png(base64.b64encode(before).decode(), (1000, 700)) == before
    assert decode_png(base64.b64encode(after).decode(), (1000, 700)) == after


def test_real_vtk_golden_six_images_are_preserved():
    from workshop_api.platform.metadata import VIEWS
    from workshop_api.platform.surface_cut_transport import decode_surface_views

    root = Path(__file__).parent / "fixtures" / "surface-cut-png-golden"
    raw = {name: (root / f"{name}.png").read_bytes() for name in VIEWS}
    encoded = {name: base64.b64encode(data).decode() for name, data in raw.items()}
    assert decode_surface_views({"views": encoded}) == raw

@pytest.mark.parametrize("prism", [False, True], ids=["v1", "v2"])
@pytest.mark.parametrize(
    "token,selected,revocation,expected",
    [
        ("admin", "B", None, 200),
        ("dual", "B", None, 200),
        ("alice", None, None, 200),
        ("admin", None, None, 403),
        ("alice", "B", None, 403),
        ("judge", "B", None, 403),
        ("admin", "B", "preview", 403),
        ("admin", "B", "apply", 403),
        ("admin", "B", "regrant", 409),
    ],
)
def test_surface_cut_shared_authority(monkeypatch, token, selected, revocation, expected, prism):
    """Real ASGI routes + shared official adapter/recheck; SQL/objects/Render are doubles."""
    from datetime import datetime, timezone

    from test_v23_admin_policy import Result, RosterDB

    from workshop_api.app import create_v23_app
    from workshop_api.platform import surface_cut as cut
    from workshop_api.platform.identity import OfficialIdentityAdapter
    from workshop_api.preview_views import PREVIEW_VIEWS as VIEWS

    source, derived, opts, data = prism_fixture() if prism else fixture()
    asset = uuid4()
    team = "A" if token == "alice" and selected is None else "B"
    calls = []
    intent = {}

    class DB(RosterDB):
        async def check_schema(self):
            pass

        async def dispose(self):
            pass

        async def execute(self, stmt, values=None):
            sql = str(stmt)
            calls.append((sql, dict(values or {})))
            if "SELECT pg_advisory_xact_lock" in sql:
                assert values["id"] == workspace
                return Result([])
            if "SELECT * FROM workbench.assets" in sql:
                return Result([row] if values["workspace"] == workspace and values["id"] == asset else [])
            if "SELECT * FROM workbench.asset_write_ops" in sql:
                return Result([])
            if "SELECT * FROM workbench.surface_cut_intents" in sql:
                return Result([intent] if intent and
                              all(values[k] == intent[k] for k in ("id", "a", "w", "nt", "rev"))
                              else [])
            if "INSERT INTO workbench.asset_write_ops" in sql:
                assert values["nt"] == self.claims[token].nt
                return Result([])
            if "DELETE FROM workbench.surface_cut_intents" in sql:
                intent.clear()
                return Result([])
            if "UPDATE workbench.assets" in sql or "UPDATE workbench.asset_write_ops" in sql:
                return Result([])
            return await super().execute(stmt, values)

        async def scalar(self, stmt, values=None):
            sql = str(stmt)
            calls.append((sql, dict(values or {})))
            if "JOIN workbench.generation_jobs" in sql:
                return True
            if "SELECT EXISTS" in sql:
                return False
            if "INSERT INTO workbench.surface_cut_intents" in sql:
                intent.update(values, source_sha=values["src"], derived_sha=values["dst"],
                              admin_role_create_time=values["role_time"],
                              recipe=json.loads(values["recipe"]), result_faces=values["faces"])
                return datetime.now(timezone.utc)
            if "UPDATE workbench.asset_write_ops" in sql or "SELECT id FROM workbench.asset_write_ops" in sql:
                return uuid4()
            return await super().scalar(stmt, values)

    db = DB()
    workspace = db.a if team == "A" else db.b
    row = {
        "id": asset, "kind": "single", "format": "glb", "source": "ai", "attempt_id": uuid4(),
        "editable": True, "published_ref": None, "assembly_dependencies": [],
        "extra_files": [], "joint_preset": {}, "scale_xyz": [1, 1, 1],
        "bucket": "test-bucket", "dimensions": {}, "revision": 0,
        "model_key": f"robotic_workshop/3d_workbench/{team}/2026/12/23/assets/{asset}/model.glb",
    }
    row["file_manifest"] = {"model": {"key": row["model_key"], "sha256": opts["sourceSha256"]}}
    writes = []
    rendered = []

    class Renderer:
        def surface_cut(self, action, raw, **options):
            assert raw == source
            rendered.append(action)
            if action == "surface-cut-preview":
                assert options == opts
                if revocation == "preview":
                    db.revoke("operator")
                return data
            assert action == "surface-cut-derive"
            assert options == {
                **{key: value for key, value in opts.items() if key != "view"},
                "expectedDerivedSha256": data["derivedSha256"],
            }
            return derived

        def call(self, action, files, **options):
            assert action == "preview-views" and files["asset"] == derived
            assert options["cacheScope"] == str(workspace)
            assert options["allow_integrity_retry"] is False
            return {
                "views": {v: png("black", (512, 360), mode="RGBA") for v in VIEWS},
                "approximate": False, "originalTriangles": data["resultFaces"],
                "renderedTriangles": data["resultFaces"], "dimensionsMm": [100, 100, 100],
            }

    async def get_source(*args, **kwargs):
        return source

    async def write_set(storage, bucket, prefix, fmt, payload, views, **kwargs):
        assert payload == derived and set(views) == set(VIEWS)
        assert f"/{team}/" in prefix and "/ops/" in prefix
        writes.append(prefix)
        if revocation == "apply":
            # Slow IO succeeded, but authority is revoked before pointer commit.
            db.revoke("operator")
        return prefix + "/model.glb", {}, {}, []

    monkeypatch.setattr(cut, "get_verified", get_source)
    monkeypatch.setattr(cut, "_write_set", write_set)
    adapter = OfficialIdentityAdapter(db, db.verify)
    router = cut.create_surface_cut_router(
        db, adapter, SimpleNamespace(bucket=row["bucket"]), Renderer(), enabled=True
    )
    app = create_v23_app(db, origin="http://127.0.0.1", identity=adapter, routers=[router])
    headers = {"Authorization": "Bearer " + token}
    if selected is not None:
        headers["X-Workspace-Id"] = str(db.b)
    body = {"assetId": str(asset), "expectedRevision": 0}
    preview = {**body, **{k: v for k, v in opts.items() if k not in ("algorithm", "sourceSha256")}}
    with TestClient(app) as http:
        result = http.post("/api/workbench/v1/editor/surface-cut-preview", json=preview, headers=headers)
        if result.status_code == 200 and result.json()["code"] == 0:
            assert result.json()["code"] == 0
            assert intent["nt"] == db.claims[token].nt and intent["w"] == workspace
            assert intent["recipe"] == {k: v for k, v in opts.items() if k != "view"}
            if revocation == "regrant":
                db.revoke("operator")
                db.grant("operator")
            target = {**body, "previewId": result.json()["data"]["previewId"], "requestId": str(uuid4())}
            result = http.post("/api/workbench/v1/editor/surface-cut-apply", json=target, headers=headers)
    assert result.status_code == 200 and result.json()["code"] == (0 if expected == 200 else expected), (result.text, calls)
    queries = [sql for sql, _ in calls]
    if expected == 200:
        assert result.json()["data"] == {"id": str(asset), "revision": 1}
        assert len(writes) == 1
        assert any("UPDATE workbench.assets" in sql for sql in queries)
        assert any("SET state='done'" in sql for sql in queries)
    else:
        assert not any("UPDATE workbench.assets" in sql for sql in queries)
        if revocation == "apply":
            assert len(writes) == 1
            assert any("SET state='failed'" in sql for sql in queries)
        else:
            assert not writes
            if revocation != "regrant":
                assert not any("INSERT INTO workbench.surface_cut_intents" in sql for sql in queries)
        if revocation is None:
            assert not rendered
    if revocation and revocation != "regrant":
        assert "operator" not in db.active_admins


def test_surface_cut_absolute_faces_ceiling_does_not_override_render_gate():
    source, _, options, data = fixture()
    # The absolute wire ceiling is not a feature-enablement switch: Render
    # still decides eligibility under its independently configured resource limit.
    cap = client(lambda _: response({**data, "sourceFaces": 1_000_000, "resultFaces": 1_000_000}))
    assert cap.surface_cut("surface-cut-preview", source, **options)["sourceFaces"] == 1_000_000
    denied = client(lambda _: httpx.Response(422, json={"code": 422, "message": "limit", "data": None}))
    with pytest.raises(HTTPException) as exc:
        denied.surface_cut("surface-cut-preview", source, **options)
    assert exc.value.status_code == 422


def test_hard_deadline_surface_cut_no_retry_on_real_loopback():
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from workshop_api.render_client_v1 import render_deadline

    calls=[]
    done = threading.Event()
    source, _, options, _ = fixture()

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers["content-length"]))
            body=json.dumps({"code": 0, "message": "Success", "data": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            try:
                for byte in body:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(.04)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                done.set()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1",0), Server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=2, trust_env=False) as c:
            render=PostRenderClient(c, origin=f"http://127.0.0.1:{server.server_port}",
                token="x"*32, canonical=True, strict=True, hard_deadline=True)
            started=time.monotonic()
            ctx=render_deadline.set(started+.5)
            try:
                with pytest.raises(HTTPException) as exc:
                    render.surface_cut("surface-cut-preview",source,**options)
            finally:
                render_deadline.reset(ctx)
            assert exc.value.status_code == 503
            assert time.monotonic()-started < 1.5
            assert calls == ["/api/render/v1/surface-cut-preview"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert done.wait(2)


def test_surface_cut_does_not_retry_integrity_rejection():
    source, _, options, _ = fixture()
    calls=[]
    def handle(req):
        calls.append(req)
        return httpx.Response(503, headers={"Retry-After":"1","X-Render-Reject-Reason":"asset-integrity"},
            json={"code":503,"message":"Asset transfer integrity check failed","data":None})
    with pytest.raises(HTTPException) as exc:
        client(handle).surface_cut("surface-cut-preview",source,**options)
    assert exc.value.status_code == 503 and exc.value.headers["Retry-After"] == "1"
    assert len(calls) == 1


@pytest.mark.parametrize("change", [
    {"scale_xyz": [1, 1.1, 1]},  # Dense logical scale must not misrepresent authored metres.
    {"source": "upload", "attempt_id": None},
    {"format": "urdf"},
    {"kind": "assembly"},
    {"published_ref": "published"},
    {"editable": False},
    {"extra_files": [{"role":"metadata"}]},
])
def test_unsupported_asset_fails_before_private_geometry(change):
    from workshop_api.platform.surface_cut import editable_asset
    asset, attempt = uuid4(), uuid4()
    key=f"robotic_workshop/3d_workbench/TEAM/2026/12/24/assets/{asset}/model.glb"
    row={"id":asset,"attempt_id":attempt,"source":"ai","kind":"single","format":"glb",
         "editable":True,"published_ref":None,"assembly_dependencies":[],"extra_files":[],
         "joint_preset":{},"scale_xyz":[1,1,1],"model_key":key,
         "file_manifest":{"model":{"key":key,"sha256":"a"*64}}}
    principal=SimpleNamespace(team_id="TEAM")
    assert editable_asset(row,principal)[1]["key"] == key
    with pytest.raises(HTTPException) as exc:
        editable_asset(row|change,principal)
    assert exc.value.status_code == 422


@pytest.mark.parametrize("view", ["front", "back", "left", "right", "top", "bottom"])
def test_prism_private_source_projection_all_orthographic_directions(view):
    src, opts, payload = projection_fixture(view)
    assert client(lambda r: response(payload)).surface_cut("surface-cut-source", src, **opts) == payload
    with pytest.raises(ValidationError):
        CutSource(assetId=str(uuid4()), expectedRevision=0, view="iso")


@pytest.mark.parametrize(("field", "value"), [
    ("algorithm", ALGORITHM), ("sourceSha256", "d"*64),
    ("view", "iso"), ("projectionId", "C"*64), ("sourceFaces", True),
    ("width", 1000.0), ("height", 701), ("spanM", 2), ("centerM", [0,0,0]),
    ("right", [-1,0,0]), ("up", [0,True,0]), ("depthMaxMm", 1000),
    ("boundsMinM", [1, 0.2, -0.1]), ("imagePng", "not a PNG"),
    ("unexpected", "private"),
])
def test_prism_rejects_invalid_source_projection_metadata(field, value):
    src, opts, payload = projection_fixture()
    payload[field] = value
    with pytest.raises(HTTPException) as exc:
        client(lambda r: response(payload)).surface_cut("surface-cut-source", src, **opts)
    assert exc.value.status_code == 502


def test_prism_source_rejects_png_trailing_payload_and_full_size_json():
    src, opts, payload = projection_fixture()
    # Real PNG larger than the old 16KiB capability response limit.
    import random

    random_data = random.Random(42).randbytes(1000 * 700 * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (1000, 700), random_data).save(buf, format="PNG")
    payload["imagePng"] = base64.b64encode(buf.getvalue()).decode()
    assert len(payload["imagePng"]) > 16_384
    assert client(lambda r: response(payload)).surface_cut("surface-cut-source", src, **opts) == payload
    payload["imagePng"] = base64.b64encode(buf.getvalue() + b"extra").decode()
    with pytest.raises(HTTPException) as exc:
        client(lambda r: response(payload)).surface_cut("surface-cut-source", src, **opts)
    assert exc.value.status_code == 502


@pytest.mark.parametrize("selection", [
    {"shape": "rectangle", "bbox": [0, 0.2, 0.5, 1]},
    {"shape": "ellipse", "bbox": [0.1, 0.2, 0.8, 0.9]},
    {"shape": "polygon", "points": [[.1,.1],[.6,.1],[.6,.3],[.4,.3],[.4,.8],[.1,.8]]},
    {"shape": "polygon", "points": [[.1,.8],[.4,.8],[.4,.3],[.6,.3],[.6,.1],[.1,.1]]},
])
def test_prism_public_body_private_echo_and_stored_recipe(selection):
    src, _, opts, data = prism_fixture(selection)
    body = {
        "assetId": str(uuid4()), "expectedRevision": 13,
        **{k: v for k, v in opts.items() if k not in ("algorithm", "sourceSha256")},
    }
    parsed = CutPrismPreview.model_validate(body)
    recipe = make_recipe(parsed, opts["sourceSha256"])
    assert recipe == {k: v for k, v in opts.items() if k != "view"}
    assert valid_stored_recipe(recipe, opts["sourceSha256"])
    assert not valid_stored_recipe({**recipe, "view": opts["view"]}, opts["sourceSha256"])
    assert not valid_stored_recipe({**recipe, "through": 1}, opts["sourceSha256"])
    assert client(lambda r: response(data)).surface_cut("surface-cut-preview", src, **opts) == data


@pytest.mark.parametrize("changes", [
    {"depthMm": True}, {"depthMm": "5"}, {"depthMm": 0.099}, {"depthMm": 40_001},
    {"depthMm": float("inf")}, {"depthMm": float("nan")}, {"through": 1},
    {"through": "true"}, {"projectionId": "bad"}, {"selectionView": "iso"},
    {"selection": {"shape": "ellipse", "bbox": [0, 0, 1, 1], "radius": 1}},
    {"selection": {"shape": "rectangle", "bbox": [False, 0, 1, 1]}},
    {"selection": {"shape": "rectangle", "bbox": [0.7, 0.2, 0.3, 1]}},
    {"selection": {"shape": "rectangle", "bbox": [0.2, 0.2, 0.2, 1]}},
    {"selection": {"shape": "ellipse", "bbox": [-0.01, 0, 1, 1]}},
    {"selection": {"shape": "ellipse", "bbox": [0, 0, 1, 1.01]}},
    {"selection": {"shape": "rectangle", "bbox": ["0", 0, 1, 1]}},
    {"selection": {"shape": "polygon", "points": [[0, 0], [1, 1], [0, 1], [1, 0]]}},
    {"selection": {"shape": "polygon", "points": [[0, 0], [1, 0], [.5, 0]]}},
    {"selection": {"shape": "polygon", "points": [[0, 0], [1, 0], [0, 0]]}},
    {"selection": {"shape": "polygon", "points": [[0, 0], [1, 0], [0, 1]]*22}},
    {"selection": {"shape": "polygon", "points": [[0, 0], [1, 0], [0, -0.01]]}},
    {"clientMatrix": [1]}, {"cutterMinM": [0,0,0]},
])
def test_prism_request_rejects_noncanonical_input(changes):
    _, _, opts, _ = prism_fixture()
    body = {
        "assetId": str(uuid4()), "expectedRevision": 0,
        **{k: v for k, v in opts.items() if k not in ("algorithm", "sourceSha256")},
        **changes,
    }
    with pytest.raises(ValidationError):
        CutPrismPreview.model_validate(body)


def test_prism_depth_minimum_is_inclusive_and_through_is_required():
    _, _, opts, _ = prism_fixture()
    body = {
        "assetId": str(uuid4()), "expectedRevision": 0,
        **{k: v for k, v in opts.items() if k not in ("algorithm", "sourceSha256")},
        "depthMm": 0.1,
    }
    assert CutPrismPreview.model_validate(body).depthMm == 0.1
    del body["through"]
    with pytest.raises(ValidationError):
        CutPrismPreview.model_validate(body)


@pytest.mark.parametrize(("field", "value"), [
    ("selectionView", "back"), ("projectionId", "d"*64), ("through", 0),
    ("depthMm", 25.1), ("selection", {"shape": "rectangle", "bbox": [0.1,0.2,0.8,0.9]}),
    ("view", "front"), ("algorithm", ALGORITHM), ("cutterMinM", [0,0,0]),
])
def test_prism_preview_rejects_wrong_echo(field, value):
    src, _, opts, data = prism_fixture()
    data[field] = value
    with pytest.raises(HTTPException) as exc:
        client(lambda r: response(data)).surface_cut("surface-cut-preview", src, **opts)
    assert exc.value.status_code == 502


@pytest.mark.parametrize(("mode", "expected"), [
    ("ok", 0), ("disabled", 404), ("foreign", 404), ("unauthorized", 403),
    ("stale", 409), ("sha-race", 409), ("revision-race", 409),
    ("revoked", 403), ("bad-png", 502),
])
def test_prism_source_actual_route_is_read_only_and_reauthorizes(monkeypatch, mode, expected):
    from test_v23_admin_policy import Result, RosterDB

    from workshop_api.app import create_v23_app
    from workshop_api.platform import surface_cut as cut
    from workshop_api.platform.identity import OfficialIdentityAdapter

    src, opts, payload = projection_fixture()
    reads = []
    calls = []
    asset = uuid4()

    class DB(RosterDB):
        async def check_schema(self):
            pass

        async def dispose(self):
            pass

        async def execute(self, stmt, values=None):
            sql = str(stmt)
            calls.append((sql, dict(values or {})))
            if "SELECT * FROM workbench.assets" in sql:
                return Result([row] if mode != "foreign" else [])
            assert "INSERT INTO workbench.surface_cut_intents" not in sql
            assert "INSERT INTO workbench.asset_write_ops" not in sql
            assert "UPDATE workbench.assets" not in sql
            return await super().execute(stmt, values)

        async def scalar(self, stmt, values=None):
            sql = str(stmt)
            calls.append((sql, dict(values or {})))
            if "JOIN workbench.generation_jobs" in sql:
                return True
            assert "INSERT INTO workbench.surface_cut_intents" not in sql
            return await super().scalar(stmt, values)

    db = DB()
    team = "B" if mode == "revoked" else "A"
    row = {
        "id": asset, "kind": "single", "format": "glb", "source": "ai", "attempt_id": uuid4(),
        "editable": True, "published_ref": None, "assembly_dependencies": [],
        "extra_files": [], "joint_preset": {}, "scale_xyz": [1, 1, 1],
        "bucket": "test-bucket", "dimensions": {}, "revision": 1 if mode == "stale" else 0,
        "model_key": f"robotic_workshop/3d_workbench/{team}/2026/12/23/assets/{asset}/model.glb",
    }
    row["file_manifest"] = {"model": {"key": row["model_key"], "sha256": opts["sourceSha256"]}}

    class Renderer:
        def surface_cut(self, action, raw, **options):
            assert action == "surface-cut-source" and raw == src and options == opts
            reads.append(action)
            if mode == "revoked":
                db.revoke("operator")
            if mode == "sha-race":
                row["file_manifest"]["model"]["sha256"] = "d"*64
            if mode == "revision-race":
                row["revision"] = 1
            if mode == "bad-png":
                return {**payload, "imagePng": "bad"}
            return payload

    async def get_source(*args, **kwargs):
        return src

    monkeypatch.setattr(cut, "get_verified", get_source)
    adapter = OfficialIdentityAdapter(db, db.verify)
    router = cut.create_surface_cut_router(
        db, adapter, SimpleNamespace(bucket=row["bucket"]), Renderer(), enabled=mode != "disabled"
    )
    app = create_v23_app(db, origin="http://127.0.0.1", identity=adapter, routers=[router])
    headers = {"Authorization": "Bearer admin" if mode == "revoked" else "Bearer alice"}
    if mode in ("revoked", "unauthorized"):
        headers["X-Workspace-Id"] = str(db.b)
    body = {"assetId": str(asset), "expectedRevision": 0, "view": "front"}
    with TestClient(app) as http:
        result = http.post("/api/workbench/v1/editor/surface-cut-source", json=body, headers=headers)
    assert result.status_code == (502 if expected == 502 else 200), result.text
    assert result.json()["code"] == expected, result.text
    assert result.headers["cache-control"] == "private, no-store"
    assert "sourceSha256" not in result.text and "glTF" not in result.text
    if expected == 0:
        data = result.json()["data"]
        assert data == {
            "assetId": str(asset), "revision": 0,
            **{k: v for k, v in payload.items()
               if k not in ("algorithm", "sourceSha256", "sourceFaces")},
        }
    else:
        assert result.json()["data"] is None
    assert reads == ([] if mode in ("disabled", "foreign", "unauthorized", "stale")
                     else ["surface-cut-source"])
    assert all("INSERT INTO workbench.surface_cut_intents" not in sql for sql, _ in calls)


def test_prism_source_actual_private_hard_deadline_large_png():
    # Exercise the same hard-deadline streaming branch used by deployed API,
    # not merely MockTransport's synchronous body path.
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    src, opts, payload = projection_fixture()
    buf = io.BytesIO()
    noise = random.Random(123).randbytes(1000 * 700 * 3)
    Image.frombytes("RGB", (1000, 700), noise).save(buf, format="PNG")
    payload["imagePng"] = base64.b64encode(buf.getvalue()).decode()
    raw = json.dumps({"code": 0, "message": "Success", "data": payload}).encode()
    assert 16_384 < len(raw) < 5 * 1024**2
    calls = []

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers["content-length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=5, trust_env=False) as c:
            render = PostRenderClient(
                c, origin=f"http://127.0.0.1:{server.server_port}", token="x"*32,
                canonical=True, strict=True, hard_deadline=True,
            )
            assert render.surface_cut("surface-cut-source", src, **opts) == payload
            assert calls == ["/api/render/v1/surface-cut-source"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("changes", [
    {"algorithm": "unknown"}, {"sourceSha256": "d"*64}, {"projectionId": None},
    {"selection": {"shape": "polygon", "points": [[0,0],[1,1],[0,1],[1,0]]}},
    {"selectionView": "iso"}, {"depthMm": float("nan")}, {"through": None},
])
def test_prism_stored_recipe_rejects_corruption(changes):
    _, _, opts, _ = prism_fixture()
    original = {k: value for k, value in opts.items() if k != "view"}
    assert not valid_stored_recipe({**original, **changes}, opts["sourceSha256"])
    assert not valid_stored_recipe(None, opts["sourceSha256"])
