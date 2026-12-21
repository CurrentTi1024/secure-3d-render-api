"""Actual file fixtures, not renderer or provider emulations."""
import asyncio
import hashlib
import io
import json
import struct
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image

from workshop_api.generated_delivery import (
    VIEWS,
    Blob,
    Limits,
    ObjectDigestConflict,
    prepare,
    publish_prepared,
)
from workshop_api.generation_queue import StagedAsset
from workshop_api.generation_worker import InvalidDelivery


def glb(*, external=False, bad_index=False):
    chunks = struct.pack("<9f3H", 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 1, 3 if bad_index else 2)
    doc = {
        "asset": {"version": "2.0"}, "buffers": [{"byteLength": len(chunks)}],
        "bufferViews": [{"buffer": 0, "byteLength": 36}, {"buffer": 0, "byteOffset": 36, "byteLength": 6}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "nodes": [{"mesh": 0}], "scenes": [{"nodes": [0]}], "scene": 0,
    }
    if external:
        doc["buffers"][0]["uri"] = "separate-file.bin"
    meta = json.dumps(doc).encode()
    meta += b" " * (-len(meta) % 4)
    chunks += b"\0" * (-len(chunks) % 4)
    return struct.pack("<4sIII4s", b"glTF", 2, 28+len(meta)+len(chunks), len(meta), b"JSON") + (
        meta + struct.pack("<I4s", len(chunks), b"BIN\0") + chunks
    )


def image(*, color="red", format_="PNG", size=(16, 16)):
    raw = io.BytesIO()
    Image.new("RGB", size, color).save(raw, format_)
    return raw.getvalue()


def view_streams(*, color="red"):
    return {view: io.BytesIO(image(
        color=color if view == "front" else "green", format_="PNG" if view == "front" else "JPEG",
    )) for view in VIEWS}


def package_xml(geometry):
    return (
        f'<robot name="demo"><link name="base"><visual><geometry>{geometry}</geometry>'
        '</visual></link></robot>'
    ).encode()


def robot_zip(*entries):
    data = io.BytesIO()
    with ZipFile(data, "w", ZIP_DEFLATED) as zipfile:
        for name, content in entries:
            zipfile.writestr(name, content)
    return data.getvalue()


class AtomicMemoryStore:
    """Test double for a storage service with a true per-key atomic condition."""

    def __init__(self):
        self.objects = {}
        self.writes = []
        self.lock = asyncio.Lock()
        self.fail_once_on = None

    async def create_or_same(self, *, bucket, key, blob):
        async with self.lock:
            if self.fail_once_on and key.endswith(self.fail_once_on):
                self.fail_once_on = None
                raise OSError("synthetic storage interruption")
            identity = (bucket, key)
            if identity in self.objects:
                if hashlib.sha256(self.objects[identity]).hexdigest() != blob.sha256:
                    raise ObjectDigestConflict("Existing immutable object differs.")
                return
            assert hashlib.sha256(blob.data).hexdigest() == blob.sha256
            self.objects[identity] = blob.data
            self.writes.append(identity)


def staged(kind="glb"):
    workspace, asset = uuid4(), uuid4()
    key = f"robotic_workshop/workspaces/{workspace}/assets/{asset}"
    return StagedAsset(asset, "private-staging", f"{key}/{'model.glb' if kind == 'glb' else 'robot.zip'}")


def test_real_static_glb_and_exact_six_images():
    raw = glb()
    ready = prepare("glb", io.BytesIO(raw), view_streams())
    assert ready.model == Blob.of(raw, "model/gltf-binary")
    assert tuple(view for view, _, _ in ready.previews) == VIEWS
    assert ready.previews[0][1] == "png" and ready.previews[1][1] == "jpeg"


@pytest.mark.parametrize("raw", [b"not a GLB", glb()[:-1], glb(external=True), glb(bad_index=True)])
def test_rejects_incomplete_or_unsupported_glb(raw):
    with pytest.raises(InvalidDelivery):
        prepare("glb", io.BytesIO(raw), view_streams())


def test_image_count_integrity_and_individual_and_total_budgets():
    previews = view_streams()
    previews.pop("front")
    with pytest.raises(InvalidDelivery, match="exactly six"):
        prepare("glb", io.BytesIO(glb()), previews)
    previews = view_streams()
    previews.update(iso=io.BytesIO(image()))
    with pytest.raises(InvalidDelivery, match="exactly six"):
        prepare("glb", io.BytesIO(glb()), previews)
    previews = view_streams()
    previews["front"] = io.BytesIO(image(format_="JPEG")[:-15])
    with pytest.raises(InvalidDelivery, match="complete"):
        prepare("glb", io.BytesIO(glb()), previews)
    for limits in (
        Limits(model_bytes=len(glb())-1), Limits(image_bytes=32),
        Limits(total_wire_bytes=len(glb())+128), Limits(max_image_side=15),
        Limits(max_image_pixels=255), Limits(total_preview_pixels=16*16*5),
    ):
        with pytest.raises(InvalidDelivery):
            prepare("glb", io.BytesIO(glb()), view_streams(), limits=limits)


def test_standalone_urdf_wrap_is_deterministic_and_preserves_original_xml():
    xml = package_xml('<box size="1 2 3"/>')
    outputs = [prepare("urdf", io.BytesIO(xml), view_streams()) for _ in range(2)]
    assert outputs[0].model == outputs[1].model
    assert outputs[0].model.content_type == "application/zip"
    with ZipFile(io.BytesIO(outputs[0].model.data)) as zipfile:
        assert zipfile.namelist() == ["robot.urdf"]
        assert zipfile.read("robot.urdf") == xml


def test_bundled_urdf_resolves_package_glb_and_relative_binary_stl():
    xml = package_xml('<mesh filename="package://pkg/meshes/arm.glb"/>')
    raw = robot_zip(("pkg/robot.urdf", xml), ("pkg/meshes/arm.glb", glb()))
    assert prepare("urdf", io.BytesIO(raw), view_streams()).model.data == raw
    xml = package_xml('<mesh filename="../meshes/arm.stl"/>')
    stl = b"STL sample".ljust(80, b"\x00") + struct.pack("<I12fH", 1, *(
        0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0,
    ), 0)
    raw = robot_zip(("pkg/description/robot.urdf", xml), ("pkg/meshes/arm.stl", stl))
    assert prepare("urdf", io.BytesIO(raw), view_streams()).model.data == raw


@pytest.mark.parametrize("raw", [
    package_xml('<mesh filename="missing.stl"/>'),
    package_xml('<sphere radius="0"/>'),
    robot_zip(("model.urdf", package_xml('<box size="1 1 1"/>')), ("other.urdf", b"xml")),
    robot_zip(("model.urdf", package_xml('<mesh filename="arm.dae"/>')), ("arm.dae", b"collada")),
    robot_zip(("model.urdf", package_xml('<box size="1 1 1"/>')), ("unused.glb", glb())),
    robot_zip(
        ("model.urdf", package_xml('<mesh filename="package://pkg/arm.glb"/>')),
        ("one/pkg/arm.glb", glb()),
        ("two/pkg/arm.glb", glb()),
    ),
])
def test_rejects_unresolved_or_out_of_scope_urdf_package(raw):
    with pytest.raises(InvalidDelivery):
        prepare("urdf", io.BytesIO(raw), view_streams())


def test_interrupted_publication_and_manifest_collision_resume_without_overwrite():
    async def run():
        storage = AtomicMemoryStore()
        asset = staged()
        first = prepare("glb", io.BytesIO(glb()), view_streams())
        variant = prepare("glb", io.BytesIO(glb()), view_streams(color="blue"))
        storage.fail_once_on = "previews/back.jpeg"
        with pytest.raises(OSError):
            await publish_prepared(storage, asset, first)
        prior_keys = list(storage.writes)
        assert len(prior_keys) == 3
        assert prior_keys[0][1].endswith("delivery-manifest.json")
        with pytest.raises(ObjectDigestConflict):
            await publish_prepared(storage, asset, variant)
        assert storage.writes == prior_keys
        receipt = await publish_prepared(storage, asset, first)
        assert receipt.checksum == first.model.sha256 and set(receipt.preview_keys) == set(VIEWS)
        assert len(storage.writes) == len(set(storage.writes)) == 8
        assert await publish_prepared(storage, asset, first) == receipt
        assert len(storage.writes) == 8

    asyncio.run(run())


def test_competing_result_manifests_are_mutually_exclusive():
    async def run():
        storage, asset = AtomicMemoryStore(), staged()
        first, second = [prepare("glb", io.BytesIO(glb()), view_streams(color=color))
                         for color in ("red", "blue")]
        outcomes = await asyncio.gather(
            publish_prepared(storage, asset, first), publish_prepared(storage, asset, second),
            return_exceptions=True,
        )
        assert sum(isinstance(entry, ObjectDigestConflict) for entry in outcomes) == 1
        successful = next(r for r in outcomes if not isinstance(r, Exception))
        manifest_key = next(k for k in storage.objects if k[1].endswith("delivery-manifest.json"))
        manifest = json.loads(storage.objects[manifest_key])
        prefix = manifest_key[1].rsplit("/", 1)[0]
        assert len(manifest["objects"]) == 7
        for relative, meta in manifest["objects"].items():
            raw = storage.objects[(asset.bucket, f"{prefix}/{relative}")]
            assert hashlib.sha256(raw).hexdigest() == meta["sha256"] and len(raw) == meta["size"]
        assert successful.preview_keys["front"].endswith("front.png")

    asyncio.run(run())
