"""Exercise exact per-part headers at the actual HTTPX wire boundary."""

import hashlib
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from fastapi import HTTPException

from workshop_api.render_client_v1 import PostRenderClient, error_payload
from workshop_api.render_request import verified_render_parts

TOKEN = "synthetic-render-test-token-32chars"
ORIGIN = "http://render.test"


def wire_parts(request, expected):
    assert "X-Render-Asset-Sha256" not in request.headers
    assert "X-Render-Asset-Bytes" not in request.headers
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + request.headers["Content-Type"].encode("ascii")
        + b"\r\nMIME-Version: 1.0\r\n\r\n" + request.read()
    )
    parts = {p.get_param("name", header="content-disposition"): p for p in message.iter_parts()}
    files = {key: part for key, part in parts.items() if part.get_filename() is not None}
    assert set(files) == set(expected)
    for name, part in files.items():
        raw = expected[name]
        assert part.get_all("X-Render-Asset-Sha256") == [hashlib.sha256(raw).hexdigest()]
        assert part.get_all("X-Render-Asset-Bytes") == [str(len(raw))]
        assert part.get_payload(decode=True) == raw
    for name in parts.keys() - files.keys():
        assert parts[name].get("X-Render-Asset-Sha256") is None
        assert parts[name].get("X-Render-Asset-Bytes") is None


@pytest.mark.parametrize("canonical", [True, False])
@pytest.mark.parametrize(
    "action, files, payload",
    [
        ("inspect", {"asset": b"glTF\0\xff\r\n"}, {"dimensions": [1, 2, 3]}),
        ("rig", {"file": b"PK\x03\x04\0\xff"}, {"links": [], "controls": []}),
        ("frame", {"a": b"glTF\0\xff\r\n", "b": b"PK\x03\x04\0\xff"},
         {"image": "iVBORw0KGgo"}),
    ],
)
def test_v1_wire_exact_parts(canonical, action, files, payload):
    def handle(request):
        base = "/api/render/v1/" if canonical else "/api/render/v1/"
        assert request.url.path == base + action and request.method == "POST"
        assert request.headers["X-API-Key"] == TOKEN
        wire_parts(request, files)
        return httpx.Response(200, json={"code": 0, "message": "OK", "data": payload})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        render = PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=canonical)
        assert render.call(action, files) == payload


@pytest.mark.parametrize("canonical", [True, False])
def test_integrity_mismatch_is_generic_retryable_transport_error(canonical):
    def handle(request):
        wire_parts(request, {"a": b"glTF"})
        return httpx.Response(503, headers={"Retry-After": "1"}, json={
            "code": 503, "message": "do not expose digest or private parser diagnostic", "data": None,
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(HTTPException) as failure:
            PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=canonical).call(
                "frame", {"a": b"glTF"}
            )
    assert failure.value.status_code == 503
    assert failure.value.headers == {"Retry-After": "1"}
    assert failure.value.detail == "Rendering capacity is busy."


@pytest.mark.parametrize("raw", [b"", bytearray(b"x"), memoryview(b"x"), "x"])
def test_invalid_or_mutable_file_never_reaches_transmission(raw):
    def forbidden(request):
        pytest.fail("invalid mutable or empty input must not reach the transport")

    with httpx.Client(transport=httpx.MockTransport(forbidden)) as native:
        with pytest.raises(HTTPException) as failure:
            PostRenderClient(native, origin=ORIGIN, token=TOKEN).call("inspect", {"a": raw})
    assert failure.value.status_code == 422


def test_helper_keeps_same_bytes_objects_and_checks_size_before_hash():
    raw = b"x" * (32 * 1024**2)
    parts = verified_render_parts({"a": raw, "b": raw})
    assert parts["a"][1] is raw and parts["b"][1] is raw
    with pytest.raises(HTTPException) as failure:
        verified_render_parts({"a": raw, "b": raw, "c": b"x"})
    assert failure.value.status_code == 413
    with pytest.raises(HTTPException) as failure:
        verified_render_parts({"a": raw + b"x"})
    assert failure.value.status_code == 413


def test_json_only_actions_have_no_integrity_headers():
    def handle(request):
        assert request.headers["Content-Type"] == "application/json"
        assert not any(name.lower().startswith("x-render-asset-") for name in request.headers)
        return httpx.Response(200, json={
            "code": 0, "message": "OK", "data": {"ready": True, "backend": "EGL"},
        })

    with httpx.Client(transport=httpx.MockTransport(handle)) as native:
        assert PostRenderClient(native, origin=ORIGIN, token=TOKEN).call("health")["ready"]


@pytest.mark.parametrize(("raw", "name", "mime"), [
    (b"glTF\x00", "part.glb", "model/gltf-binary"),
    (b"PK\x03\x04", "part.zip", "application/zip"),
    (b"7z\xbc\xaf\x27\x1c", "part.7z", "application/x-7z-compressed"),
    (b"\xef\xbb\xbf  <robot/>", "part.urdf", "application/xml"),
    (b"not a model", "part.bin", "application/octet-stream"),
])
def test_multipart_container_metadata_is_derived_from_bytes(raw, name, mime):
    def handle(request):
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + request.headers["Content-Type"].encode("ascii")
            + b"\r\nMIME-Version: 1.0\r\n\r\n" + request.read()
        )
        part = next(p for p in message.iter_parts() if p.get_filename())
        assert part.get_filename() == name
        assert part.get_content_type() == mime
        assert part.get_payload(decode=True) == raw
        wire_parts(request, {"asset": raw})
        return httpx.Response(200, json={"code": 0, "message": "OK", "data": {"dimensions": [1, 2, 3]}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True).call(
            "inspect", {"asset": raw}
        )
    assert verified_render_parts({"asset": raw}, content_type="application/octet-stream")[
        "asset"
    ][:3] == (name, raw, "application/octet-stream")


@pytest.mark.parametrize("message", [
    "GLB is not a complete binary glTF 2.0 model.",
    "GLB uses unsupported extensions; export an uncompressed static GLB with standard materials.",
    "GLB has external resources; embed buffers and PNG/JPEG textures.",
    "GLB uses animation, skinning, morph targets or sparse accessors; export a static mesh.",
    "GLB contains unsupported geometry; export triangulated surface meshes.",
    "GLB texture budget exceeded",
    "GLB requires an extension without a supported preview decoder.",
    "GLB extension data or its fallback geometry is invalid.",
    "GLB decoded preview exceeds the safe rendering resource budget.",
])
def test_known_glb_model_diagnostics_are_not_erased(message):
    failure = error_payload(422, message)
    assert failure.status_code == 422 and failure.detail == message
    assert error_payload(422, "private /data/file.gltf stack").detail == "Unsupported model or scene."


def test_24_distinct_source_parts_and_25_reject_before_transmit():
    from workshop_api.render_request import MAX_SCENE_INSTANCES

    assert MAX_SCENE_INSTANCES == 24
    files = {f"m{i}": b"glTF" + i.to_bytes(2,"little") for i in range(MAX_SCENE_INSTANCES)}
    assert len(verified_render_parts(files)) == 24
    with pytest.raises(HTTPException) as failure:
        verified_render_parts({**files,"overflow":b"glTF"})
    assert failure.value.status_code == 422
