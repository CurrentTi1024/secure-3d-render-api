"""Actual file fixtures, not renderer or provider emulations."""
import io
import json
import struct
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image

from workshop_api.generated_delivery import InvalidDelivery, _glb, _image, _urdf_package
from workshop_api.preview_views import PREVIEW_VIEWS as VIEWS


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


def test_real_glb_and_embedded_views():
    _glb(glb())
    for view,stream in view_streams().items():
        fmt,pixels=_image(stream.read(),4096,1_000_000)
        assert fmt in {"PNG","JPEG"} and pixels==256 and view in VIEWS


@pytest.mark.parametrize("raw",[b"not a GLB",glb()[:-1],glb(external=True),glb(bad_index=True)])
def test_invalid_glb_is_rejected(raw):
    with pytest.raises(InvalidDelivery):
        _glb(raw)


def test_urdf_source_and_package_preserve_data():
    xml=package_xml('<box size="1 2 3"/>')
    wrapped=_urdf_package(xml,32*1024**2)
    with ZipFile(io.BytesIO(wrapped)) as package:
        assert package.read("robot.urdf")==xml
    xml=package_xml('<mesh filename="package://pkg/arm.glb"/>')
    raw=robot_zip(("pkg/model.urdf",xml),("pkg/arm.glb",glb()))
    assert _urdf_package(raw,32*1024**2)==raw
    with pytest.raises(InvalidDelivery):
        _urdf_package(package_xml('<mesh filename="missing.glb"/>'),32*1024**2)

def test_generated_glb_budget_and_default_native_visual_mesh_budget():
    """Actual indexed mesh bytes, not an advertised count or native Render call."""
    import numpy as np
    import trimesh

    from workshop_api.generated_delivery import InvalidDelivery, _glb

    def mesh(n):
        y, x = np.mgrid[0 : n + 1, 0 : n + 1]
        x, y = x / n, y / n
        vertices = np.column_stack(
            [x.ravel(), y.ravel(), (0.12 * np.sin(x * 13) * np.cos(y * 11)).ravel()]
        )
        a = (np.arange(n)[:, None] * (n + 1) + np.arange(n)).ravel()
        b, c = a + 1, a + n + 1
        faces = np.vstack([np.column_stack([a, b, c]), np.column_stack([b, c + 1, c])])
        return trimesh.Trimesh(vertices=vertices, faces=faces, process=False).export(
            file_type="glb"
        )

    data = mesh(800)
    assert len(data) < 32 * 1024**2
    with pytest.raises(InvalidDelivery):
        _glb(data)  # Native URDF visual dependencies retain the per-mesh ceiling.
    assert _glb(data, max_triangles=1_500_000, max_accessor_count=4_500_000)[0] == 1_280_000
    with pytest.raises(InvalidDelivery):
        _glb(mesh(900), max_triangles=1_500_000, max_accessor_count=4_500_000)


