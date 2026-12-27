"""Actual public upload routes and private native Render HTTP; persistence doubles.

Requires a disposable loopback native Render. PG/MinIO are tested separately by
test_v23_native_archives_e2e.py; this test does not claim to exercise either.
"""

import hashlib
import json
import os
import struct
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_v23_native_archives_e2e import archive_bytes, external_glb, fixture_glb, fixture_xml

from workshop_api.app import create_v23_app
from workshop_api.platform import editor
from workshop_api.platform.identity import Principal
from workshop_api.render_client_v1 import PostRenderClient


@pytest.mark.skipif(
    not os.getenv("WORKSHOP_IMPORT_TEST_RENDER_URL") or not os.getenv("WORKSHOP_IMPORT_TEST_RENDER_TOKEN"),
    reason="Requires disposable native Render HTTP",
)
def test_actual_user_and_catalog_http_upload(monkeypatch):
    import trimesh

    origin = os.environ["WORKSHOP_IMPORT_TEST_RENDER_URL"]
    assert urlsplit(origin).hostname in ("127.0.0.1", "::1")
    workspace = uuid4()
    principal = Principal("test", True, workspace, "team", True, True, ("team",), (), role=0)

    class Identity:
        async def resolve(self, request: editor.Request):
            return principal

    class DB:
        async def check_schema(self):
            pass

        async def dispose(self):
            pass

        async def execute(self, *_):
            pass

        @asynccontextmanager
        async def transaction(self):
            yield self

    class Storage:
        bucket = "fixture"

        def __init__(self):
            self.objects = {}

        async def put_bytes(self, bucket, key, data, mime):
            assert bucket == self.bucket
            self.objects[key] = (data, mime)
            return hashlib.sha256(data).hexdigest()

        async def verify(self, bucket, key, digest, size, mime):
            raw, content_type = self.objects[key]
            assert mime == content_type and size == len(raw)
            assert digest == hashlib.sha256(raw).hexdigest()
            return digest

    async def claim(*_, **kw):
        return SimpleNamespace(bucket="fixture", prefix=str(kw["ident"])), None

    async def noop(*_, **__):
        pass

    async def fresh(*_, **__):
        return principal

    monkeypatch.setattr(editor, "claim_creation", claim)
    monkeypatch.setattr(editor, "fresh_identity", fresh)
    for name in (
        "heartbeat_creation", "recheck_workspace", "recheck_admin",
        "lock_names", "assert_creation", "assert_name_available",
        "_stock_options", "retire_on_failure",
    ):
        monkeypatch.setattr(editor, name, noop)

    # Real exporter extension with an ordinary core PBR fallback material.
    original = fixture_glb(trimesh)
    _, _, _, size, _ = struct.unpack_from("<4sIII4s", original)
    metadata = json.loads(original[20 : 20 + size])
    metadata["materials"] = [{
        "pbrMetallicRoughness": {"baseColorFactor": [0.7, 0.7, 0.7, 1]},
        "extensions": {"KHR_materials_specular": {"specularFactor": 0.5}},
    }]
    metadata["extensionsUsed"] = ["KHR_materials_specular"]
    for mesh in metadata["meshes"]:
        for primitive in mesh["primitives"]:
            primitive["material"] = 0
    encoded = json.dumps(metadata).encode()
    encoded += b" " * (-len(encoded) % 4)
    body = original[20 + size :]
    glb = struct.pack(
        "<4sIII4s", b"glTF", 2, 20 + len(encoded) + len(body), len(encoded), b"JSON"
    ) + encoded + body
    visual = fixture_xml(True).replace(b"arm.glb", b"arm.GLB").replace(
        b"</geometry></visual></link>",
        b'</geometry></visual><collision><geometry><mesh filename="package://kit/meshes/arm.stl"/>'
        b"</geometry></collision></link>",
    )
    stl = trimesh.creation.box().export(file_type="stl")
    contents = {"kit/robot.urdf": visual, "kit/meshes/arm.GLB": glb, "kit/meshes/arm.stl": stl}
    zipped = archive_bytes(contents)
    bad_path = archive_bytes({**contents, "../escape.txt": b"bad"})
    bad_external = archive_bytes({**contents, "kit/meshes/arm.GLB": external_glb(glb)})
    storage, db, identity = Storage(), DB(), Identity()
    with httpx.Client(timeout=45, trust_env=False) as native:
        render = PostRenderClient(
            native, origin=origin, token=os.environ["WORKSHOP_IMPORT_TEST_RENDER_TOKEN"],
            canonical=True,
        )
        app = create_v23_app(
            db, origin="http://127.0.0.1", identity=identity,
            routers=[editor.create_editor_router(db, identity, storage, render, seven_views=True)],
        )
        with TestClient(app) as client:
            for route in ("asset/import", "library/upload"):
                def upload(raw, filename):
                    fields = {
                        "name": "fixture", "requestId": str(uuid4()),
                        "mediaSha256": hashlib.sha256(raw).hexdigest(),
                    }
                    if route == "asset/import":
                        fields["kind"] = "single"
                    else:
                        fields.update(vendorId=str(uuid4()), categoryId=str(uuid4()))
                    return client.post(
                        "/api/workbench/v1/" + route,
                        headers={"Authorization": "Bearer fixture-token"},
                        files={"file": (filename, raw, "application/octet-stream")},
                        data=fields,
                    )

                for raw, name, extension in ((glb, "MODEL.GLB", "glb"), (zipped, "UR5.ZIP", "zip")):
                    response = upload(raw, name)
                    assert response.status_code == 200, response.text
                    payload = response.json()
                    assert payload["code"] == 0, payload
                    prefix = payload["data"]["id"] + "/"
                    saved = {key: pair for key, pair in storage.objects.items() if key.startswith(prefix)}
                    assert any(key.endswith("/model." + extension) and pair[0] == raw for key, pair in saved.items())
                    assert sum(mime == "image/png" for _, mime in saved.values()) == 7
                    if extension == "zip":
                        assert any(key.endswith("/render.glb") and pair[0].startswith(b"glTF") for key, pair in saved.items())

                count = len(storage.objects)
                for raw, name in (
                    (glb[:-1], "broken.GLB"), (b"invalid", "fake.GLB"),
                    (bad_path, "unsafe.ZIP"), (bad_external, "external.ZIP"),
                ):
                    response = upload(raw, name)
                    assert response.status_code == 200, response.text
                    assert response.json()["code"] == 422, response.text
                    assert len(storage.objects) == count
                oversized = upload(b"x" * (32 * 1024**2 + 1), "large.GLB")
                assert oversized.status_code == 413 or oversized.json()["code"] == 413
                assert len(storage.objects) == count
