"""Verify generated receipts independent of Render, then test native compatibility separately."""
import asyncio
import hashlib
import io
import json
import os
import struct
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from zipfile import ZipFile, ZipInfo

import httpx
import pytest
from PIL import Image
from test_generated_delivery import glb
from test_v23_native_archives_e2e import external_glb, fixture_glb, fixture_textured_ngon_glb

from workshop_api.generated_delivery import InvalidDelivery
from workshop_api.generation_service import ObjectData
from workshop_api.preview_views import PREVIEW_VIEWS
from workshop_api.receipt_worker import CallbackWorkerBase
from workshop_api.render_client_v1 import PostRenderClient


def delivery(data, fmt):
    values = {"receipt_key": "receipt.json", "model_key": "attempt/model." + fmt,
              "preview_keys": {v: "attempt/" + v + ".png" for v in PREVIEW_VIEWS},
              "bucket": "fixture", "format": fmt}
    stored = {values["model_key"]: ObjectData(
        data, "model/gltf-binary" if fmt == "glb" else "application/zip", "model-etag"
    )}
    for i, key in enumerate(values["preview_keys"].values()):
        out = io.BytesIO()
        # Provider views can differ in dimensions and PNG color modes.
        Image.new("L" if i % 2 == 0 else "RGB", (513+i, 352+i), 70).save(out, format="PNG")
        stored[key] = ObjectData(out.getvalue(), "image/png", "view-etag")
    files = [{"key": key, "bytes": len(obj.data), "contentType": obj.content_type,
              "sha256": hashlib.sha256(obj.data).hexdigest()}
             for key, obj in stored.items()]

    class Store:
        async def get(self, bucket, key, max_bytes):
            assert bucket == values["bucket"]
            obj = stored[key]
            assert len(obj.data) <= max_bytes
            return obj

    return SimpleNamespace(values=values), {"files": files}, Store(), stored


def test_model_verify_is_exact_bytes_without_native_render():
    data = glb()
    claim, receipt, store, stored = delivery(data, "glb")
    worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
    manifest = asyncio.run(worker.verify_manifest(claim, receipt))
    assert manifest["model"]["sha256"] == hashlib.sha256(data).hexdigest()
    assert stored[claim.values["model_key"]].data == data
    receipt["files"][-1]["sha256"] = "0"*64
    with pytest.raises(InvalidDelivery):
        asyncio.run(worker.verify_manifest(claim, receipt))


@pytest.mark.parametrize("data", [b"broken", glb()[:-1], glb(external=True), glb(bad_index=True)])
def test_structurally_invalid_glb_is_rejected(data):
    claim, receipt, store, _ = delivery(data, "glb")
    worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
    with pytest.raises(InvalidDelivery):
        asyncio.run(worker.verify_manifest(claim, receipt))


def zip_bundle(glb, *, filename="visual.glb", extra="notes.json", reference="visual.glb"):
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        archive.writestr("robot.urdf", f"""<robot name="fixture"><link name="base"><visual><geometry>
          <mesh filename="{reference}"/></geometry></visual></link></robot>""")
        archive.writestr(filename, glb)
        archive.writestr(extra, b'{"note": "metadata preserved, never executed"}')
        archive.writestr("license.txt", b"")
        archive.writestr("helper.py", b"raise RuntimeError('must not execute')")
    return out.getvalue()


def test_provider_accepts_extra_attachments_and_rejects_missing_or_external_refs():
    ordinary = glb()
    for raw in (zip_bundle(ordinary), zip_bundle(ordinary, extra="documentation.pdf"),
                zip_bundle(ordinary, extra="archive.zip")):
        claim, receipt, store, stored = delivery(raw, "zip")
        worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
        assert asyncio.run(worker.verify_manifest(claim, receipt))["model"]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert stored[claim.values["model_key"]].data == raw
    for raw in (zip_bundle(ordinary, extra="../escape.txt"),
                zip_bundle(ordinary, reference="missing.glb"),
                zip_bundle(ordinary, reference="https://example.invalid/mesh.glb"),
                zip_bundle(external_glb(ordinary))):
        claim, receipt, store, _ = delivery(raw, "zip")
        worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
        with pytest.raises(InvalidDelivery):
            asyncio.run(worker.verify_manifest(claim, receipt))


def test_provider_glb_common_extension_and_textures_without_native_service():
    import trimesh

    # Real textured glTF exported by trimesh; FB_ngon is optional metadata.
    data = fixture_textured_ngon_glb(trimesh)
    claim, receipt, store, _ = delivery(data, "glb")
    worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
    assert asyncio.run(worker.verify_manifest(claim, receipt))["model"]["bytes"] == len(data)


FIXTURES = Path(__file__).parent / "fixtures" / "provider-glb"


@pytest.mark.parametrize("name", ["source", "draco", "meshopt", "texture-transform", "webp"])
def test_real_codec_receipts_do_not_require_native_decoder(name):
    data = (FIXTURES / (name + ".glb")).read_bytes()
    claim, receipt, store, _ = delivery(data, "glb")
    worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
    assert asyncio.run(worker.verify_manifest(claim, receipt))["model"]["bytes"] == len(data)


def rewrite_glb(data, change):
    length = struct.unpack_from("<I", data, 12)[0]
    metadata = json.loads(data[20:20+length])
    change(metadata)
    raw = json.dumps(metadata).encode()
    raw += b" " * (-len(raw) % 4)
    tail = data[20+length:]
    return struct.pack("<4sIII4s", b"glTF", 2, 20+len(raw)+len(tail), len(raw), b"JSON") + raw + tail


def append_chunk(data, kind, payload):
    payload += b"\0" * (-len(payload) % 4)
    result = bytearray(data + struct.pack("<I4s", len(payload), kind) + payload)
    struct.pack_into("<I", result, 8, len(result))
    return bytes(result)


def test_opaque_glb_chunks_and_inert_metadata_uris_are_preserved():
    data = rewrite_glb(glb(), lambda doc: doc.update(extras={"uri": "https://example.invalid/reference-only"}))
    data = append_chunk(data, b"NOTE", b"opaque metadata")
    claim, receipt, store, _ = delivery(data, "glb")
    worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
    assert asyncio.run(worker.verify_manifest(claim, receipt))["model"]["sha256"] == hashlib.sha256(data).hexdigest()
    for bad in (append_chunk(data, b"BIN\0", b"duplicated buffer"),
                append_chunk(data, b"JSON", b"{}"),
                rewrite_glb(glb(), lambda doc: doc.update(images=[{"uri": "https://example.invalid/texture.png"}]))):
        claim, receipt, store, _ = delivery(bad, "glb")
        worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
        with pytest.raises(InvalidDelivery):
            asyncio.run(worker.verify_manifest(claim, receipt))


@pytest.mark.parametrize("entry", ["symlink", "xinclude"])
def test_zip_unsafe_structure_is_rejected(entry):
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        xml = '<robot name="fixture"><link name="base"/></robot>'
        if entry == "xinclude":
            xml = '<!DOCTYPE robot [<!ENTITY a SYSTEM "file:///etc/passwd">]>' + xml
        archive.writestr("robot.urdf", xml)
        if entry == "symlink":
            member = ZipInfo("link")
            member.create_system = 3
            member.external_attr = 0o120777 << 16
            archive.writestr(member, "../outside")
    claim, receipt, store, _ = delivery(out.getvalue(), "zip")
    worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
    with pytest.raises(InvalidDelivery):
        asyncio.run(worker.verify_manifest(claim, receipt))


@pytest.mark.skipif(
    not (os.getenv("WORKSHOP_V23_TEST_RENDER_URL") and os.getenv("WORKSHOP_V23_TEST_RENDER_TOKEN")),
    reason="Explicit disposable native Render test environment required.",
)
def test_compatible_generated_glb_and_zip_through_native_render():
    import trimesh

    url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert urlsplit(url).hostname in ("127.0.0.1", "::1")
    with httpx.Client(timeout=45, trust_env=False) as client:
        renderer = PostRenderClient(
            client, origin=url, token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
            canonical=True, strict=True, hard_deadline=True,
        )
        ordinary = fixture_glb(trimesh)
        extended = fixture_textured_ngon_glb(trimesh)
        for data, fmt in (
            (ordinary, "glb"), (extended, "glb"), (zip_bundle(extended), "zip"),
            (zip_bundle(ordinary, extra="documentation.pdf"), "zip"),
            *((p.read_bytes(), "glb") for p in sorted(FIXTURES.glob("*.glb"))),
        ):
            claim, receipt, store, stored = delivery(data, fmt)
            worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
            manifest = asyncio.run(worker.verify_manifest(claim, receipt))
            assert set(manifest) == {"model", *PREVIEW_VIEWS}
            assert stored[claim.values["model_key"]].data == data
            assert len(stored) == 8
            # Separately exercise the actual entry point users need at model review.
            # Provider receipt success has NO dependency on these requests.
            result = (renderer.call("inspect", {"asset": data}, interactionProxy=True)
                      if fmt == "glb" else renderer.call("rig", {"file": data}))
            assert ("dimensions" in result if fmt == "glb" else "links" in result)
        for data, fmt in (
            (external_glb(ordinary), "glb"),
            (ordinary[:-1], "glb"),
            (zip_bundle(ordinary, extra="../escape.txt"), "zip"),
            (zip_bundle(ordinary, reference="missing.glb"), "zip"),
        ):
            claim, receipt, store, _ = delivery(data, fmt)
            worker = CallbackWorkerBase(SimpleNamespace(db=None, storage=store), object())
            with pytest.raises(InvalidDelivery):
                asyncio.run(worker.verify_manifest(claim, receipt))
