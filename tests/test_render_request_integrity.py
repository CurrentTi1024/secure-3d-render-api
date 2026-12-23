"""Exercise exact per-part headers at the actual HTTPX wire boundary."""

import hashlib
import importlib
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from fastapi import HTTPException

from workshop_api.render_client_v1 import PostRenderClient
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
        base = "/api/v1/render/" if canonical else "/api/render/v1/"
        assert request.url.path == base + action and request.method == "POST"
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        wire_parts(request, files)
        return httpx.Response(200, json={"code": 0, "message": "OK", "data": payload})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        render = PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=canonical)
        assert render.call(action, files) == payload


def test_legacy_wire_exact_parts(monkeypatch):
    monkeypatch.setenv("WORKER_TOKEN", TOKEN)
    legacy = importlib.import_module("workshop_api.render_client")
    files = {"asset": b"glTF\r\n\x00\xff"}

    def handle(request):
        assert request.url.path == "/internal/inspect"
        wire_parts(request, files)
        return httpx.Response(200, json={"dimensions": [1, 2, 3]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(legacy, "client", client)
        monkeypatch.setattr(legacy, "URL", ORIGIN)
        assert legacy.worker("inspect", files) == {"dimensions": [1, 2, 3]}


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
