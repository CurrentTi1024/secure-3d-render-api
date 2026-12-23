"""Private client and public model validation without network or external dependencies."""

import asyncio
import base64
import hashlib
import io
import json
import random
import struct
import threading
from uuid import uuid4

import httpx
import pytest
from anyio import CapacityLimiter
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError

from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.v23_platform.surface_cut import CutPreview, native_call, require_stable_anchor

ALGORITHM = "surface-window-v1"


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


def png(color="white", size=(1000, 700)):
    f = io.BytesIO()
    Image.new("RGB", size, color).save(f, "PNG")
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


def client(handler):
    return PostRenderClient(
        httpx.Client(transport=httpx.MockTransport(handler)),
        origin="http://127.0.0.1:8921",
        token="x" * 30,
        canonical=True,
    )


def response(data):
    return httpx.Response(200, json={"code": 0, "message": "Success", "data": data})


def test_private_preview_and_derive_digest_bound():
    source, derived, options, data = fixture()

    def handler(req):
        assert req.method == "POST"
        assert req.headers["authorization"] == "Bearer " + "x" * 30
        assert b'name="file"' in req.content and b'name="options"' in req.content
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
        {"resultFaces": 100001},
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
    from workshop_api.v23_platform.surface_cut_transport import validate_cut_data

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
