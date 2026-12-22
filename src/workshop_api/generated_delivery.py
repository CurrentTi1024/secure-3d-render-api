"""Offline admission of generated model deliveries; no downloads, rendering or runtime wiring."""
import hashlib
import io
import json
import math
import posixpath
import stat
import struct
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import BinaryIO, Literal, Protocol
from uuid import UUID
from xml.etree.ElementTree import ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from PIL import Image, UnidentifiedImageError

from .generation_queue import VIEWS, Delivery, StagedAsset
from .generation_worker import InvalidDelivery
from .schemas import MAX_UPLOAD_BYTES

_XML_MAX = 2 * 1024**2
_ARCHIVE_MAX = 64 * 1024**2
_MAX_TRIANGLES = 1_000_000
_MAX_JSON_BYTES = 4 * 1024**2
_MAX_TEXTURE_PIXELS = 32_000_000


@dataclass(frozen=True)
class Limits:
    model_bytes: int = MAX_UPLOAD_BYTES
    image_bytes: int = 4 * 1024**2
    total_wire_bytes: int = 56 * 1024**2
    max_image_side: int = 4096
    max_image_pixels: int = 12_000_000
    total_preview_pixels: int = 48_000_000

    def __post_init__(self):
        if not (0 < self.model_bytes <= MAX_UPLOAD_BYTES and 0 < self.image_bytes <= 4 * 1024**2
                and 0 < self.total_wire_bytes <= 56 * 1024**2 and 0 < self.max_image_side <= 4096
                and 0 < self.max_image_pixels <= 16_777_216
                and 0 < self.total_preview_pixels <= 48_000_000):
            raise ValueError("Delivery validation budgets are outside supported bounds.")


@dataclass(frozen=True)
class Blob:
    data: bytes
    content_type: str
    sha256: str

    @classmethod
    def of(cls, data: bytes, content_type: str):
        return cls(data, content_type, hashlib.sha256(data).hexdigest())


@dataclass(frozen=True)
class Prepared:
    """Output of the offline validator, not an externally supplied object."""
    model_format: Literal["glb", "urdf"]
    model: Blob
    previews: tuple[tuple[str, str, Blob], ...]


class ObjectDigestConflict(InvalidDelivery):
    """An immutable object already exists with a different verified digest."""


class AtomicObjectStore(Protocol):
    async def create_or_same(self, *, bucket: str, key: str, blob: Blob) -> None:
        """Atomically create this key if absent, or verify existing bytes have this SHA-256.

        MUST NOT overwrite. If existing bytes differ, raise ObjectDigestConflict.
        Two successful concurrent calls for different bytes would violate this contract.
        Treat availability/ambiguous transport errors as retryable, not proof of an absence.
        """
        ...


def prepare(
    model_format: Literal["glb", "urdf"], model: BinaryIO, views: Mapping[str, BinaryIO],
    *, limits: Limits = Limits(),
) -> Prepared:
    """Read bounded binary streams already supplied by a trusted adapter. Never opens URLs."""
    _require(set(views) == set(VIEWS), "Expected exactly six named preview images.")
    raw = _read(model, min(limits.model_bytes, limits.total_wire_bytes))
    remaining = limits.total_wire_bytes - len(raw)
    if model_format == "glb":
        _glb(raw)
        model_blob = Blob.of(raw, "model/gltf-binary")
    elif model_format == "urdf":
        model_blob = Blob.of(_urdf_package(raw, limits.model_bytes), "application/zip")
    else:
        raise InvalidDelivery("Unsupported generated model format.")
    previews = []
    preview_pixels = limits.total_preview_pixels
    for view in VIEWS:
        source = _read(views[view], min(limits.image_bytes, remaining))
        remaining -= len(source)
        format_, pixels = _image(source, limits.max_image_side, min(limits.max_image_pixels, preview_pixels))
        preview_pixels -= pixels
        extension = "png" if format_ == "PNG" else "jpeg"
        previews.append((view, extension, Blob.of(source, f"image/{extension}")))
    _require(
        len(model_blob.data) + sum(len(blob.data) for _, _, blob in previews) <= limits.total_wire_bytes,
        "Canonical model delivery exceeds the byte budget.",
    )
    return Prepared(model_format, model_blob, tuple(previews))


async def publish_prepared(store: AtomicObjectStore, asset: StagedAsset, delivery: Prepared) -> Delivery:
    """Publish an immutable, complete result or raise. Does not mark the SQL asset visible."""
    model_name = "model.glb" if delivery.model_format == "glb" else "robot.zip"
    pieces = asset.model_key.split("/")
    try:
        workspace = str(UUID(pieces[2]))
    except (IndexError, ValueError):
        raise InvalidDelivery("Reserved asset coordinates do not match the delivery.") from None
    if pieces != ["robotic_workshop", "workspaces", workspace, "assets", str(asset.id), model_name]:
        raise InvalidDelivery("Reserved asset coordinates do not match the delivery.")
    root = asset.model_key.rsplit("/", 1)[0]
    named = [(model_name, delivery.model)]
    named.extend((f"previews/{view}.{extension}", blob) for view, extension, blob in delivery.previews)
    manifest = Blob.of(json.dumps({
        "format": delivery.model_format,
        "objects": {name: {
            "sha256": blob.sha256, "size": len(blob.data), "type": blob.content_type,
        } for name, blob in named},
    }, sort_keys=True, separators=(",", ":")).encode("ascii"), "application/json")
    # Reserve the entire content set, preventing retries from mixing different result files.
    await store.create_or_same(bucket=asset.bucket, key=f"{root}/delivery-manifest.json", blob=manifest)
    for name, blob in named:
        await store.create_or_same(bucket=asset.bucket, key=f"{root}/{name}", blob=blob)
    return Delivery(len(delivery.model.data), delivery.model.sha256, {
        view: f"{root}/previews/{view}.{extension}" for view, extension, _ in delivery.previews
    })


def _require(condition, message="Invalid or unsupported generated model."):
    if not condition:
        raise InvalidDelivery(message)


def _read(stream: BinaryIO, limit: int) -> bytes:
    _require(limit > 0, "Delivery exceeds the byte budget.")
    result = io.BytesIO()
    length = 0
    while chunk := stream.read(min(64 * 1024, limit - length + 1)):
        _require(isinstance(chunk, bytes), "A binary file stream is required.")
        length += len(chunk)
        _require(length <= limit, "Delivery exceeds the byte budget.")
        result.write(chunk)
    _require(length > 0, "Empty delivery file.")
    return result.getvalue()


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


def _urdf_package(data, max_bytes):
    try:
        archive = data.startswith(b"PK")
        if archive:
            xml_name, files = _read_zip(data)
            _urdf_xml(files[xml_name], xml_name, files)
            return data
        _urdf_xml(data, "robot.urdf", {})
        buffer = io.BytesIO()
        with ZipFile(buffer, "w") as zipfile:
            # Deterministic output, retaining the XML exactly; do not invent mesh references.
            entry = ZipInfo("robot.urdf")
            entry.compress_type = ZIP_STORED
            zipfile.writestr(entry, data)
        output = buffer.getvalue()
        _require(len(output) <= max_bytes, "Canonical URDF bundle exceeds the byte budget.")
        return output
    except (BadZipFile, OSError, EOFError, RuntimeError, ValueError, ParseError, DefusedXmlException, zlib.error):
        raise InvalidDelivery("Invalid expanded URDF or ZIP dependency bundle.") from None


def _read_zip(data):
    files = {}
    with ZipFile(io.BytesIO(data)) as zipped:
        entries = zipped.infolist()
        _require(0 < len(entries) <= 256)
        expanded, seen = 0, set()
        for entry in entries:
            name = entry.filename.rstrip("/") if entry.is_dir() else entry.filename
            _require(entry.orig_filename == entry.filename and _safe_path(name) and name not in seen)
            seen.add(name)
            mode = stat.S_IFMT(entry.external_attr >> 16)
            _require(mode in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG)
                     and entry.compress_type in (ZIP_STORED, ZIP_DEFLATED) and not entry.flag_bits & 1)
            if entry.is_dir():
                continue
            suffix = posixpath.splitext(name)[1].lower()
            _require(suffix in (".urdf", ".glb", ".stl", ".png", ".jpg", ".jpeg"),
                     "URDF bundles currently support only URDF, GLB, binary STL, PNG and JPEG.")
            entry_budget = _XML_MAX if suffix == ".urdf" else (
                4 * 1024**2 if suffix in {".png", ".jpg", ".jpeg"} else MAX_UPLOAD_BYTES
            )
            expanded += entry.file_size
            _require(0 < entry.file_size <= entry_budget and expanded <= _ARCHIVE_MAX)
            with zipped.open(entry) as part:
                files[name] = _read(part, entry.file_size)
            _require(len(files[name]) == entry.file_size)
    roots = [name for name in files if name.lower().endswith(".urdf")]
    _require(len(roots) == 1, "Include exactly one expanded URDF.")
    return roots[0], files


def _safe_path(name, *, allow_parent=False):
    return (isinstance(name, str) and 0 < len(name) <= 255 and not name.startswith("/")
            and not any(ord(ch) < 32 or ch in "\\:%?#" for ch in name)
            and all(part and part != "." and (allow_parent or part != "..") for part in name.split("/")))


def _dependency(uri, origin, files):
    if uri.startswith("package://"):
        path = uri.removeprefix("package://")
        _require(_safe_path(path) and "/" in path)
        candidates = [key for key in files if key == path or key.endswith("/" + path)]
        if not candidates:
            tail = path.split("/", 1)[1]
            candidates = [key for key in files if key == tail or key.endswith("/" + tail)]
        _require(len(candidates) == 1, "Missing or ambiguous URDF package dependency.")
        return candidates[0]
    _require(_safe_path(uri, allow_parent=True))
    path = posixpath.normpath(posixpath.join(posixpath.dirname(origin), uri))
    _require(_safe_path(path) and path in files, "Missing URDF bundle dependency.")
    return path


def _urdf_xml(data, origin, files):
    _require(0 < len(data) <= _XML_MAX)
    robot = fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    _require(robot.tag == "robot" and (robot.get("name") or "").strip())
    elements = list(robot.iter())
    passive_tags = {
        "robot", "link", "visual", "collision", "inertial", "mass", "inertia",
        "origin", "geometry", "box", "sphere", "cylinder", "mesh", "material", "color",
        "texture", "joint", "parent", "child", "axis", "limit", "mimic", "dynamics",
        "calibration", "safety_controller",
    }
    _require(len(elements) <= 4096 and all(tag.tag in passive_tags for tag in elements),
             "URDF uses unsupported non-geometric elements.")
    link_elements = robot.findall("link")
    links = {link.get("name") for link in link_elements}
    _require(0 < len(links) <= 256 and len(links) == len(link_elements) and all(links))
    children, parents, joint_names, mimic = {}, {}, set(), {}
    for joint in robot.findall("joint"):
        name = joint.get("name")
        a, b = joint.find("parent"), joint.find("child")
        _require(name and name not in joint_names and a is not None and b is not None
                 and joint.get("type") in {"fixed", "revolute", "continuous", "prismatic"})
        parent, child = a.get("link"), b.get("link")
        _require(parent in links and child in links and child not in parents and parent != child)
        parents[child] = parent
        children.setdefault(parent, []).append(child)
        joint_names.add(name)
        if joint.get("type") in {"revolute", "prismatic"}:
            limits = joint.find("limit")
            _require(limits is not None)
            low, high = tuple(float(limits.get(k, "nan")) for k in ("lower", "upper"))
            _require(math.isfinite(low) and math.isfinite(high) and low <= high)
        follow = joint.find("mimic")
        if follow is not None:
            mimic[name] = follow.get("joint")
    for name in mimic:
        pending = set()
        while name in mimic:
            _require(name not in pending and mimic[name] in joint_names)
            pending.add(name)
            name = mimic[name]
    roots = links - parents.keys()
    _require(len(roots) == 1)
    stack, visited = list(roots), set()
    while stack:
        link = stack.pop()
        _require(link not in visited)
        visited.add(link)
        stack.extend(children.get(link, []))
    _require(visited == links)

    attached, triangles, texture_pixels = {}, 0, 0
    _require(any(link.find("visual/geometry") is not None for link in link_elements),
             "URDF has no visual geometry.")
    for geometry in robot.iter("geometry"):
        _require(len(geometry) == 1)
        shape = geometry[0]
        if shape.tag != "mesh":
            specs = {"box": (("size", 3),), "sphere": (("radius", 1),),
                     "cylinder": (("radius", 1), ("length", 1))}
            _require(shape.tag in specs, "Unsupported URDF visual geometry.")
            for name, count in specs[shape.tag]:
                values = (shape.get(name) or "").split()
                _require(len(values) == count and all(0 < float(v) <= 1e6 for v in values))
            continue
        name = _dependency(shape.get("filename") or "", origin, files)
        suffix = posixpath.splitext(name)[1].lower()
        _require(suffix in {".glb", ".stl"}, "URDF mesh dependencies must be GLB or binary STL.")
        if name not in attached:
            if suffix == ".glb":
                attached[name], pixels = _glb(files[name], _MAX_TEXTURE_PIXELS - texture_pixels)
                texture_pixels += pixels
            else:
                attached[name] = _binary_stl(files[name])
        triangles += attached[name]
        _require(triangles <= _MAX_TRIANGLES, "URDF mesh triangle budget exceeded.")

    images = set()
    for texture in robot.iter("texture"):
        name = _dependency(texture.get("filename") or "", origin, files)
        _require(name.lower().endswith((".png", ".jpeg", ".jpg")))
        if name not in images:
            images.add(name)
            fmt, pixels = _image(files[name], 4096, _MAX_TEXTURE_PIXELS - texture_pixels)
            _require((fmt == "PNG") == name.lower().endswith(".png"))
            texture_pixels += pixels
    _require(not files or set(files) == {origin, *attached, *images},
             "URDF bundle includes unused files; package only required dependencies.")


def _binary_stl(data):
    _require(len(data) >= 134)
    triangles = struct.unpack_from("<I", data, 80)[0]
    _require(0 < triangles <= _MAX_TRIANGLES and len(data) == 84 + 50 * triangles)
    for *floats, _ in struct.iter_unpack("<12fH", memoryview(data)[84:]):
        _require(all(math.isfinite(v) for v in floats))
    return triangles
