import base64
import os
import struct

import httpx
import pytest
from fastapi import HTTPException

from workshop_api.render_client_v1 import PostRenderClient

ORIGIN = "http://render.test"
TOKEN = "private-test-token-of-at-least-24-characters"


def response(code=0, message="OK", data=None, *, status=200, headers=None):
    return httpx.Response(status, json={"code": code, "message": message, "data": data},
                          headers=headers)


@pytest.mark.parametrize(("reply", "expected", "retry"), [
    (response(413, "internal", status=413), 413, None),
    (response(503, "internal", status=503, headers={"Retry-After": "1"}), 503, "1"),
    (response(503, "internal", status=503, headers={"Retry-After": "long"}), 503, None),
    (response(422, "No surface"), 422, None),
    (response(422, "URDF · Missing geometry"), 422, None),
    (response(422, "bad", data={}), 502, None),
    (response(True, "bad", data={}), 502, None),
    (httpx.Response(200, content=b"{", headers={"content-type": "application/json"}), 502, None),
    (httpx.Response(307, headers={"location": "http://untrusted.test"}), 503, None),
])
def test_errors(reply, expected, retry):
    def handle(req):
        assert str(req.url) == ORIGIN + "/api/render/v1/frame"
        assert req.method == "POST" and req.headers["Authorization"] == "Bearer " + TOKEN
        return reply

    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        with pytest.raises(HTTPException) as exc:
            PostRenderClient(client, origin=ORIGIN, token=TOKEN).call("frame", {"a": b"glTF"})
    assert exc.value.status_code == expected
    assert (exc.value.headers or {}).get("Retry-After") == retry
    if reply.status_code == 200 and expected == 422 and reply.json()["message"] == "No surface":
        assert exc.value.detail == "No surface selected. Try again."


@pytest.mark.parametrize(("kind", "valid"), [
    ("actual", True), ("wrong_type", False), ("bad_header", False), ("json", False),
])
def test_binary_validation(kind, valid):
    glb = struct.pack("<4sII", b"glTF", 2, 20) + bytes(8)
    binary = "model/gltf-binary"
    reply = {
        "actual": httpx.Response(200, content=glb, headers={"content-type": binary}),
        "wrong_type": httpx.Response(200, content=glb),
        "bad_header": httpx.Response(200, content=b"glTF", headers={"content-type": binary}),
        "json": response(data={"glb": "not binary"}),
    }[kind]
    with httpx.Client(transport=httpx.MockTransport(lambda _: reply)) as client:
        worker = PostRenderClient(client, origin=ORIGIN, token=TOKEN)
        if valid:
            assert worker.call("demo", name="block") == glb
        else:
            with pytest.raises(HTTPException) as exc:
                worker.call("demo", name="block")
            assert exc.value.status_code == 502


def test_live_private_render():
    origin = os.getenv("WORKSHOP_RENDER_POST_TEST_ORIGIN")
    token = os.getenv("WORKSHOP_RENDER_POST_TEST_TOKEN")
    if not origin or not token:
        pytest.skip("Requires a disposable loopback Render service.")
    assert httpx.URL(origin).host in {"127.0.0.1", "::1"}
    with httpx.Client(trust_env=False, timeout=10) as client:
        worker = PostRenderClient(client, origin=origin, token=token)
        assert worker.call("health")["ready"] is True
        glb = worker.call("demo", name="block")
        node = {"id": "box", "asset": "a", "position": [0, 0, 0], "rotation": [0, 0, 0]}
        frame = worker.call("frame", {"a": glb}, nodes=[node], view="front")
        assert base64.b64decode(frame["image"], validate=True).startswith(b"\x89PNG\r\n\x1a\n")
        with pytest.raises(HTTPException) as exc:
            worker.call("frame", {"a": b"invalid"}, nodes=[node], view="front")
        assert exc.value.status_code == 422


class ObservedStream(httpx.SyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.yielded = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.yielded += 1
            yield chunk

    def close(self):
        self.closed = True


def call_stream(action, stream, *, headers=None, status=200):
    def handle(req):
        assert req.headers["Accept-Encoding"] == "identity"
        return httpx.Response(status, headers=headers, stream=stream)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        return PostRenderClient(client, origin=ORIGIN, token=TOKEN).call(action)


@pytest.mark.parametrize("headers", [
    [("Content-Length", "16385")],
    [("Content-Length", "99999999999999999999999")],
    [("Content-Length", "-2")],
    [("Content-Length", "1"), ("Content-Length", "1")],
    [("Content-Length", "1"), ("Transfer-Encoding", "chunked")],
    [("Content-Length", "0")],
    [("Content-Encoding", "gzip")],
    [("Content-Encoding", "br"), ("Content-Encoding", "identity")],
])
def test_invalid_framing_or_encoding_rejected_before_read(headers):
    stream = ObservedStream(b"unneeded")
    with pytest.raises(HTTPException) as exc:
        call_stream("health", stream, headers=[("Content-Type", "application/json"), *headers])
    assert exc.value.status_code == 502
    assert stream.yielded == 0
    assert stream.closed


@pytest.mark.parametrize(("length", "chunks", "consumed"), [
    (None, [b" " * 8192, b" " * 8193, b"unneeded"], 2),
    (3, [b"1234", b"unneeded"], 1),
    (12, [b"short"], 1),
])
def test_stream_byte_budget_and_exact_declared_length(length, chunks, consumed):
    headers = {"Content-Type": "application/json"}
    if length is not None:
        headers["Content-Length"] = str(length)
    stream = ObservedStream(*chunks)
    with pytest.raises(HTTPException) as exc:
        call_stream("health", stream, headers=headers)
    assert exc.value.status_code == 502
    assert stream.yielded == consumed
    assert stream.closed


@pytest.mark.parametrize(("action", "kind", "length"), [
    ("export", "model/gltf-binary", 32 * 1024**2 + 1),
    ("export", "application/json", 16 * 1024 + 1),
    ("frame", "application/json", 5 * 1024**2 + 1),
    ("preview-six", "application/json", 8 * 1024**2 + 1),
    ("inspect", "application/json", 43 * 1024**2 + 1),
    ("rig", "application/json", 8 * 1024**2 + 1),
])
def test_action_budgets(action, kind, length):
    stream = ObservedStream(b"unneeded")
    with pytest.raises(HTTPException) as exc:
        call_stream(action, stream, headers={"Content-Type": kind, "Content-Length": str(length)})
    assert exc.value.status_code == 502
    assert stream.yielded == 0 and stream.closed


def test_successful_chunked_json_and_binary_close():
    raw = b'{"code":0,"message":"OK","data":{"ready":true,"backend":"EGL"}}'
    json_stream = ObservedStream(raw[:20], raw[20:])
    result = call_stream("health", json_stream, headers={
        "Content-Type": "application/json", "Transfer-Encoding": "chunked",
    })
    assert result["backend"] == "EGL" and json_stream.closed
    glb = struct.pack("<4sII", b"glTF", 2, 20) + bytes(8)
    binary_stream = ObservedStream(glb[:12], glb[12:])
    assert call_stream("demo", binary_stream, headers={
        "Content-Type": "model/gltf-binary", "Content-Length": str(len(glb)),
        "Content-Encoding": "identity",
    }) == glb
    assert binary_stream.closed


def test_busy_preserves_header_without_draining_body():
    stream = ObservedStream(b"unneeded")
    with pytest.raises(HTTPException) as exc:
        call_stream("frame", stream, status=503, headers={"Retry-After": "3"})
    assert exc.value.status_code == 503 and exc.value.headers == {"Retry-After": "3"}
    assert stream.yielded == 0 and stream.closed


@pytest.mark.parametrize("length, expected_yielded", [(5 * 1024**2 + 1, 1), (12 * 1024**2 + 1, 0)])
def test_canonical_frame_has_distinct_bounded_layer_budget(length, expected_yielded):
    stream = ObservedStream(b"deliberately incomplete")

    def handle(req):
        assert str(req.url) == ORIGIN + "/api/v1/render/frame"
        return httpx.Response(200, headers={
            "Content-Type": "application/json", "Content-Length": str(length),
        }, stream=stream)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(HTTPException) as error:
            PostRenderClient(client, origin=ORIGIN, token=TOKEN, canonical=True).call("frame")
    assert error.value.status_code == 502
    assert stream.yielded == expected_yielded and stream.closed
