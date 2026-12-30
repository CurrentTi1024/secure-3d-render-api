"""Structural verification of normalized GLB responses from private Render.

Provider-source integrity uses provider_artifact without native rendering.
"""
import io
import json
import math
import struct

from PIL import Image, UnidentifiedImageError

_MAX_TRIANGLES = 1_000_000
_MAX_JSON_BYTES = 4 * 1024**2
_MAX_TEXTURE_PIXELS = 32_000_000


class InvalidDelivery(Exception):
    """Artifact content does not meet the validated contract."""


def _require(condition, message="Invalid or unsupported generated model."):
    if not condition:
        raise InvalidDelivery(message)


def _image(data, max_side, max_pixels):
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
            format_, pixels = image.format, image.width * image.height
            _require(image.width > 0 and image.height > 0 and max(image.size) <= max_side
                     and pixels <= max_pixels and getattr(image, "n_frames", 1) == 1,
                     "Preview or texture exceeds supported dimensions, pixels or frame count.")
            image.verify()
        # Verify does not decode JPEG scan data; open again to reject incomplete pixel data.
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
            image.load()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise InvalidDelivery("Preview or texture is not a complete PNG or JPEG.") from None
    return format_, pixels


def _nonnegative(value):
    return type(value) is int and value >= 0


def _entry(items, index):
    _require(_nonnegative(index) and index < len(items))
    return items[index]


def _glb(data, max_texture_pixels=_MAX_TEXTURE_PIXELS, *,
         max_triangles=_MAX_TRIANGLES, max_accessor_count=3_000_000):
    """Bounded static GLB container, referential, resource and topology checks, no native decoder."""
    try:
        _require(type(max_triangles) is int and 0 < max_triangles <= 1_500_000
                 and type(max_accessor_count) is int and 0 < max_accessor_count <= 4_500_000)
        return _inspect_glb(data, max_texture_pixels, max_triangles, max_accessor_count)
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError, struct.error):
        raise InvalidDelivery("Invalid GLB container or metadata.") from None


def _inspect_glb(data, max_texture_pixels, max_triangles, max_accessor_count):
    _require(len(data) >= 32)
    magic, version, total, json_len, json_kind = struct.unpack_from("<4sIII4s", data)
    _require((magic, version, total, json_kind) == (b"glTF", 2, len(data), b"JSON"))
    _require(0 < json_len <= _MAX_JSON_BYTES and json_len % 4 == 0 and 28 + json_len < total)
    doc = json.loads(data[20:20 + json_len].decode("utf-8"))
    bin_len, bin_kind = struct.unpack_from("<I4s", data, 20 + json_len)
    bin_start = 28 + json_len
    _require(bin_kind == b"BIN\x00" and bin_len % 4 == 0 and bin_start + bin_len == total)
    _require(doc["asset"]["version"] == "2.0" and len(doc["buffers"]) == 1)
    _require(not any(doc.get(key) for key in ("skins", "animations", "extensionsRequired")))
    buffer_len = doc["buffers"][0]["byteLength"]
    _require(_nonnegative(buffer_len) and 0 <= bin_len - buffer_len <= 3)
    stack, inspected = [(doc, 0)], 0
    while stack:
        value, depth = stack.pop()
        inspected += 1
        _require(depth <= 64 and inspected <= 200_000)
        if isinstance(value, dict):
            _require(not set(value) & {"uri", "extensions", "sparse", "targets"},
                     "External or extended GLB resources are not supported.")
            stack.extend((v, depth + 1) for v in value.values())
        elif isinstance(value, list):
            stack.extend((v, depth + 1) for v in value)
        elif isinstance(value, float):
            _require(math.isfinite(value))

    nodes, meshes, views, accessors = (doc[k] for k in ("nodes", "meshes", "bufferViews", "accessors"))
    _require(all(isinstance(it, list) for it in (nodes, meshes, views, accessors)))
    _require(0 < len(nodes) <= 1000 and 0 < len(meshes) <= 512
             and 0 < len(views) <= 4096 and 0 < len(accessors) <= 4096)
    for view in views:
        off, length = view.get("byteOffset", 0), view["byteLength"]
        _require(view["buffer"] == 0 and _nonnegative(off) and _nonnegative(length)
                 and 0 < length <= buffer_len - off)
        stride = view.get("byteStride")
        if stride is not None:
            _require(type(stride) is int and 4 <= stride <= 252 and stride % 4 == 0)
    components = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}
    # This narrow path admits scalar/vector accessors, not skin matrix accessor layouts.
    widths = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}
    layouts, count_sum = [], 0
    for acc in accessors:
        view = _entry(views, acc["bufferView"])
        count, offset = acc["count"], acc.get("byteOffset", 0)
        unit, width = components[acc["componentType"]], widths[acc["type"]]
        width *= unit
        stride = view.get("byteStride", width)
        _require(_nonnegative(count) and 0 < count <= max_accessor_count and _nonnegative(offset)
                 and stride >= width and offset % unit == 0
                 and (view.get("byteOffset", 0) + offset) % unit == 0
                 and offset + (count - 1) * stride + width <= view["byteLength"])
        count_sum += count
        _require(count_sum <= 7_000_000)
        layouts.append((bin_start + view.get("byteOffset", 0) + offset, stride, count))

    texture_pixels = 0
    for texture in doc.get("images", []):
        view = _entry(views, texture["bufferView"])
        off = bin_start + view.get("byteOffset", 0)
        fmt, pixels = _image(data[off:off + view["byteLength"]], 4096, max_texture_pixels - texture_pixels)
        _require(texture["mimeType"] == ("image/png" if fmt == "PNG" else "image/jpeg"))
        texture_pixels += pixels

    parents = set()
    for node in nodes:
        for child in node.get("children", []):
            _entry(nodes, child)
            _require(child not in parents)
            parents.add(child)
    walked, triangles = set(), 0
    seen_pairs, seen_positions = set(), set()
    scenes = doc["scenes"]
    scene = _entry(scenes, doc.get("scene", 0))
    roots = scene["nodes"]
    _require(isinstance(roots, list) and roots)
    scan = [(idx, 0) for idx in roots]
    while scan:
        idx, depth = scan.pop()
        _require(depth <= 64 and idx not in walked)
        node = _entry(nodes, idx)
        walked.add(idx)
        scan.extend((child, depth + 1) for child in node.get("children", []))
        if "mesh" not in node:
            continue
        mesh = _entry(meshes, node["mesh"])
        _require(isinstance(mesh["primitives"], list) and mesh["primitives"])
        for primitive in mesh["primitives"]:
            _require(primitive.get("mode", 4) == 4)
            pos = primitive["attributes"]["POSITION"]
            position = _entry(accessors, pos)
            _require(position["componentType"] == 5126 and position["type"] == "VEC3")
            off, stride, vertices = layouts[pos]
            for attr in primitive["attributes"].values():
                _require(_entry(accessors, attr)["count"] == vertices)
            if pos not in seen_positions:
                seen_positions.add(pos)
                for point in range(off, off + vertices * stride, stride):
                    _require(all(math.isfinite(v) for v in struct.unpack_from("<3f", data, point)))
            count = vertices
            if "indices" in primitive:
                ind = primitive["indices"]
                accessor = _entry(accessors, ind)
                code = {5121: "<B", 5123: "<H", 5125: "<I"}[accessor["componentType"]]
                _require(accessor["type"] == "SCALAR")
                offset, step, count = layouts[ind]
                if (pos, ind) not in seen_pairs:
                    seen_pairs.add((pos, ind))
                    for pointer in range(offset, offset + count * step, step):
                        _require(struct.unpack_from(code, data, pointer)[0] < vertices)
            _require(count % 3 == 0)
            triangles += count // 3
            _require(triangles <= max_triangles)
    # Reject orphan scenes/nodes and hidden unused geometry from this deliberately narrow intake.
    _require(len(scenes) == 1 and len(walked) == len(nodes) and triangles > 0)
    return triangles, texture_pixels
