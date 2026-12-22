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
