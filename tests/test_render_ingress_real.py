"""Actual private Render required-manifest integration; disposable loopback only."""

import hashlib
import json
import os
from uuid import uuid4

import httpx
import pytest

from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.render_request import verified_render_parts


def test_required_ingress_real_two_assets_and_negative_assertions():
    origin = os.getenv("WORKSHOP_V23_TEST_RENDER_URL")
    token = os.getenv("WORKSHOP_V23_TEST_RENDER_TOKEN")
    if not origin or not token or os.getenv("WORKSHOP_V23_REQUIRE_RENDER_INTEGRITY_TEST") != "1":
        pytest.skip("Requires disposable Render configured to require asset integrity.")
    assert httpx.URL(origin).host in {"127.0.0.1", "::1"}
    trimesh = pytest.importorskip("trimesh")
    first = trimesh.creation.box(extents=[.1, .1, .1]).export(file_type="glb")
    second = trimesh.creation.box(extents=[.2, .1, .1]).export(file_type="glb")
    assert first != second
    files = {"a": first, "b": second}
    opts = {
        "nodes": [
            {"id": "a", "asset": "a", "position": [0, 0, 0], "rotation": [0, 0, 0]},
            {"id": "b", "asset": "b", "position": [200, 0, 0], "rotation": [0, 0, 0]},
        ],
        "rigs": [],
        "view": "front",
        "cacheScope": str(uuid4()),
        "interactionProxy": True,
    }
    sha = hashlib.sha256(first).hexdigest()
    sz = str(len(first))
    with httpx.Client(trust_env=False, timeout=45) as client:
        render = PostRenderClient(client, origin=origin, token=token, canonical=True)
        assert len(render.call("inspect", {"a": first})["dimensions"]) == 3
        assert render.call("frame", files, **opts)["image"].startswith("iVBORw0KGgo")
        hdr = {"Authorization": "Bearer " + token}

        def inspect(parts, status, code):
            r = client.post(origin + "/api/v1/render/inspect", headers=hdr,
                            files=parts, data={"options": "{}"})
            assert r.status_code == status and r.json()["code"] == code
            if status == 503:
                assert r.headers["Retry-After"] == "1" and r.json()["data"] is None
                if os.getenv("WORKSHOP_V23_REQUIRE_RENDER_RETRY_TEST") == "1":
                    assert r.headers.get_list("X-Render-Reject-Reason") == ["asset-integrity"]
            else:
                assert "X-Render-Reject-Reason" not in r.headers

        def part(headers):
            return {"a": ("part.glb", first, "model/gltf-binary", headers)}

        inspect({"a": ("part.glb", first, "model/gltf-binary")}, 200, 422)
        inspect(part({"X-Render-Asset-Bytes": sz}), 200, 422)
        inspect(part({"X-Render-Asset-Bytes": "0" + sz, "X-Render-Asset-Sha256": sha.upper()}), 200, 422)
        inspect(part({"X-Render-Asset-Bytes": str(len(first)+1), "X-Render-Asset-Sha256": sha}), 503, 503)
        inspect(part({"X-Render-Asset-Bytes": sz, "X-Render-Asset-Sha256": "0"*64}), 503, 503)
        inspect(verified_render_parts({"a": first}), 200, 0)

        # Reject only the bad second part even when the scene was rendered before.
        bad = verified_render_parts(files)
        bad["b"][3]["X-Render-Asset-Sha256"] = "0"*64
        r = client.post(origin + "/api/v1/render/frame", headers=hdr, files=bad,
                        data={"options": json.dumps(opts)})
        assert r.status_code == 503 and r.json()["code"] == 503
        assert r.headers["Retry-After"] == "1" and r.json()["data"] is None
        assert render.call("frame", files, **opts)["image"].startswith("iVBORw0KGgo")
