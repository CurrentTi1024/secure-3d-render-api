"""Lightweight provider-output integrity, independent of native Render availability.

Only framing, self-contained resources, references and readily checkable core data
are verified here. Actual geometry/material/codec capability belongs to Render at
the point of use; successful receipt verification is not a renderability claim.
"""
import base64
import binascii
import io
import json
import math
import posixpath
import stat
import struct
import zlib
from xml.etree.ElementTree import ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from .generated_delivery import InvalidDelivery

# Existing provider and Render/ZIP integrity envelopes, not rendering preferences.
MAX_MODEL_BYTES = 32 * 1024**2
MAX_XML = 2 * 1024**2
MAX_ZIP_EXPANDED = 64 * 1024**2
MAX_GLTF_JSON = 4 * 1024**2
MAX_ACCESSOR_COUNT = 7_000_000
_COMPONENTS = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}
_WIDTHS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4,
           "MAT2": 2, "MAT3": 3, "MAT4": 4}


def require(ok, message="Malformed or incomplete model metadata."):
    if not ok:
        raise InvalidDelivery(message)


def number(value, minimum=0):
    require(type(value) is int and value >= minimum)
    return value


def item(table, index):
    index = number(index)
    require(index < len(table))
    return table[index]


def table(doc, key):
    values = doc.get(key, [])
    require(isinstance(values, list) and all(isinstance(x, dict) for x in values))
    return values


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate GLB JSON key.")
    return result


def embedded(uri):
    require(isinstance(uri, str) and uri.startswith("data:") and ";base64," in uri,
            "External GLB resources are not supported; embed all dependencies.")
    header, encoded = uri.split(";base64,", 1)
    require(header.startswith("data:") and len(header) > 5)
    return base64.b64decode(encoded, validate=True)


def parse_glb(data):
    require(isinstance(data, bytes) and 20 <= len(data) <= MAX_MODEL_BYTES)
    magic, version, size, length, kind = struct.unpack_from("<4sIII4s", data)
    require((magic, version, size, kind) == (b"glTF", 2, len(data), b"JSON") and
            0 < length <= MAX_GLTF_JSON and length % 4 == 0 and 20 + length <= size,
            "Invalid GLB framing.")
    doc = json.loads(data[20:20+length].decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(doc, dict) and doc["asset"]["version"] == "2.0")
    binary = None
    offset = 20+length
    while offset < size:
        require(offset+8 <= size)
        length, kind = struct.unpack_from("<I4s", data, offset)
        end = offset+8+length
        require(length % 4 == 0 and end <= size and kind != b"JSON",
                "Invalid GLB chunk framing.")
        if kind == b"BIN\0":
            require(binary is None, "Duplicated GLB binary chunk.")
            binary = memoryview(data)[offset+8:end]
        # The glTF format requires unknown chunks to be ignored. Retain the
        # original provider bytes; never decode or act on opaque chunk data.
        offset = end
    # Iterative traversal prevents unbounded recursion; verify finite JSON values.
    stack, count = [(doc, 0, False)], 0
    while stack:
        value, depth, inert = stack.pop()
        count += 1
        require(depth <= 64 and count <= 200_000, "GLB metadata exceeds decode budget.")
        if isinstance(value, dict):
            if not inert and "uri" in value:
                embedded(value["uri"])
            stack.extend((v, depth+1, inert or k == "extras") for k, v in value.items())
            for key in value:
                key.encode("utf-8")
        elif isinstance(value, list):
            stack.extend((v, depth+1, inert) for v in value)
        elif type(value) is float:
            require(math.isfinite(value))
        elif isinstance(value, str):
            value.encode("utf-8")
    if binary is None:
        binary = b""
    return doc, binary


def provider_glb(data):
    try:
        doc, binary = parse_glb(data)
        used, required = doc.get("extensionsUsed", []), doc.get("extensionsRequired", [])
        require(isinstance(used, list) and isinstance(required, list)
                and all(isinstance(name, str) for name in used+required)
                and set(required) <= set(used))
        buffers, views, accessors = (table(doc, key) for key in (
            "buffers", "bufferViews", "accessors"
        ))
        require(buffers and accessors)
        lengths, raw_buffers = [], []
        for i, buffer in enumerate(buffers):
            length = number(buffer["byteLength"], 1)
            lengths.append(length)
            if "uri" in buffer:
                raw = embedded(buffer["uri"])
                require(len(raw) == length)
                raw_buffers.append(raw)
            elif i == 0 and binary:
                require(0 <= len(binary)-length <= 3)
                raw_buffers.append(binary)
            else:
                # A meshopt fallback buffer can be virtual and reconstructed
                # by the decoder; never read from it as if it were raw bytes.
                require(buffer.get("extensions", {}).get("EXT_meshopt_compression", {}).get("fallback") is True)
                raw_buffers.append(None)
        view_raw = []
        for view in views:
            b = number(view["buffer"])
            offset = number(view.get("byteOffset", 0))
            size = number(view["byteLength"], 1)
            require(offset+size <= item(lengths, b))
            raw = item(raw_buffers, b)
            ext = view.get("extensions", {}).get("EXT_meshopt_compression")
            if ext is not None:
                source = item(raw_buffers, ext["buffer"])
                start = number(ext.get("byteOffset", 0))
                length = number(ext["byteLength"], 1)
                require(source is not None and start+length <= item(lengths, ext["buffer"]))
                require(number(ext["count"], 1)*number(ext["byteStride"], 1) == size)
                # Compressed data semantics are checked in the actual decoder.
                view_raw.append(None)
            else:
                require(raw is not None)
                view_raw.append(memoryview(raw)[offset:offset+size])

        layouts, total_count = [], 0
        for accessor in accessors:
            count = number(accessor["count"], 1)
            total_count += count
            require(total_count <= MAX_ACCESSOR_COUNT, "GLB accessor decode budget exceeded.")
            unit = _COMPONENTS[accessor["componentType"]]
            kind = accessor["type"]
            side = _WIDTHS[kind]
            if kind.startswith("MAT"):
                width = ((unit*side+3)//4*4)*side
            else:
                width = unit*side
            raw, offset, stride = None, 0, width
            if "bufferView" in accessor:
                v = item(views, accessor["bufferView"])
                raw = item(view_raw, accessor["bufferView"])
                offset = number(accessor.get("byteOffset", 0))
                stride = number(v.get("byteStride", width), width)
                require(offset % unit == 0 and (v.get("byteOffset", 0)+offset) % unit == 0
                        and offset+(count-1)*stride+width <= v["byteLength"])
            if "sparse" in accessor:
                sparse = accessor["sparse"]
                n = number(sparse["count"], 1)
                require(n <= count)
                for field, unit_size in (("indices", None), ("values", width)):
                    entry = sparse[field]
                    v = item(views, entry["bufferView"])
                    start = number(entry.get("byteOffset", 0))
                    if unit_size is None:
                        require(entry["componentType"] in (5121, 5123, 5125))
                        unit_size = _COMPONENTS[entry["componentType"]]
                    require(start+n*unit_size <= v["byteLength"])
                    if field == "indices":
                        indices_raw = item(view_raw, entry["bufferView"])
                        if indices_raw is not None:
                            code = {1: "<B", 2: "<H", 4: "<I"}[unit_size]
                            previous = -1
                            for (idx,) in struct.iter_unpack(code, indices_raw[start:start+n*unit_size]):
                                require(previous < idx < count)
                                previous = idx
                # Sparse values must be combined with the base accessor by
                # the actual decoder before testing final index connectivity.
                raw = None
            layouts.append((raw, offset, stride, count))

        # Check MIME/resource references, not a codec or material allowlist.
        for image in table(doc, "images"):
            if "uri" in image:
                require(bool(embedded(image["uri"])))
            else:
                item(views, image["bufferView"])
                require(isinstance(image["mimeType"], str) and image["mimeType"].startswith("image/"))
        meshes, nodes = table(doc, "meshes"), table(doc, "nodes")
        require(meshes and nodes)
        positions_seen, index_max = set(), {}
        has_geometry = False
        for mesh in meshes:
            for primitive in table(mesh, "primitives"):
                require(number(primitive.get("mode", 4)) <= 6)
                attrs = primitive["attributes"]
                require(isinstance(attrs, dict) and "POSITION" in attrs)
                pos = number(attrs["POSITION"])
                position = item(accessors, pos)
                require(position["type"] == "VEC3")
                vertices = position["count"]
                has_geometry = True
                for index in attrs.values():
                    require(item(accessors, index)["count"] == vertices)
                ext = primitive.get("extensions", {}).get("KHR_draco_mesh_compression")
                if ext is not None:
                    item(views, ext["bufferView"])
                if ext is None and pos not in positions_seen:
                    raw, offset, stride, count = layouts[pos]
                    if raw is not None and position["componentType"] == 5126:
                        for pt in range(offset, offset+count*stride, stride):
                            require(all(math.isfinite(v) for v in struct.unpack_from("<3f", raw, pt)),
                                    "GLB contains non-finite vertex coordinates.")
                    positions_seen.add(pos)
                if "indices" in primitive:
                    idx = number(primitive["indices"])
                    acc = item(accessors, idx)
                    require(acc["type"] == "SCALAR" and acc["componentType"] in (5121, 5123, 5125))
                    if ext is None:
                        raw, offset, stride, count = layouts[idx]
                        if raw is not None:
                            if idx not in index_max:
                                code = {5121: "<B", 5123: "<H", 5125: "<I"}[acc["componentType"]]
                                index_max[idx] = max(struct.unpack_from(code, raw, pt)[0] for pt in
                                                     range(offset, offset+count*stride, stride))
                            require(index_max[idx] < vertices, "GLB index exceeds the position accessor.")
        require(has_geometry, "GLB contains no model geometry.")
        parents = set()
        for node in nodes:
            if "mesh" in node:
                item(meshes, node["mesh"])
            children = node.get("children", [])
            require(isinstance(children, list))
            for child in children:
                item(nodes, child)
                require(child not in parents)
                parents.add(child)
        # Graph/scene structural integrity, not a single-scene policy.
        work = [i for i in range(len(nodes)) if i not in parents]
        seen = set()
        while work:
            i = work.pop()
            require(i not in seen)
            seen.add(i)
            work.extend(nodes[i].get("children", []))
        require(len(seen) == len(nodes), "GLB node graph contains a cycle.")
        for scene in table(doc, "scenes"):
            for node in scene.get("nodes", []):
                item(nodes, node)
        if "scene" in doc:
            item(table(doc, "scenes"), doc["scene"])
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError, struct.error, binascii.Error, AttributeError):
        raise InvalidDelivery("Invalid GLB container, references or metadata.") from None


def safe_path(name, *, allow_parent=False):
    return (isinstance(name, str) and 0 < len(name) <= 255 and not name.startswith("/")
            and name.isprintable() and not any(c in name for c in "\\:%?#")
            and all(part and part != "." and (allow_parent or part != "..") for part in name.split("/")))


def dependency(uri, origin, files):
    if uri.startswith("package://"):
        path = uri.removeprefix("package://")
        require(safe_path(path) and "/" in path)
        candidates = [name for name in files if name == path or name.endswith("/" + path)]
        if not candidates:
            tail = path.split("/", 1)[1]
            candidates = [name for name in files if name == tail or name.endswith("/" + tail)]
        require(len(candidates) == 1, "Missing or ambiguous URDF dependency.")
        return candidates[0]
    require(safe_path(uri, allow_parent=True), "External or invalid URDF dependency path.")
    path = posixpath.normpath(posixpath.join(posixpath.dirname(origin), uri))
    require(safe_path(path) and path in files, "Missing URDF dependency.")
    return path


def provider_zip(data):
    """Retain every inert archive member; never execute or extract any member."""
    try:
        require(isinstance(data, bytes) and 0 < len(data) <= MAX_MODEL_BYTES)
        files = {}
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            require(0 < len(entries) <= 256)
            seen, expanded = set(), 0
            for entry in entries:
                name = entry.filename[:-1] if entry.is_dir() else entry.filename
                require(entry.orig_filename == entry.filename and safe_path(name) and name not in seen,
                        "Invalid or duplicated ZIP path.")
                seen.add(name)
                mode = stat.S_IFMT(entry.external_attr >> 16)
                require(mode in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG)
                        and entry.compress_type in (ZIP_STORED, ZIP_DEFLATED)
                        and not entry.flag_bits & 1, "Unsafe ZIP member.")
                if entry.is_dir():
                    continue
                expanded += entry.file_size
                require(0 <= entry.file_size <= MAX_MODEL_BYTES and expanded <= MAX_ZIP_EXPANDED,
                        "ZIP exceeds the expanded byte budget.")
                if name.lower().endswith(".urdf"):
                    require(0 < entry.file_size <= MAX_XML)
                with archive.open(entry) as member:
                    payload = member.read(entry.file_size+1)
                require(len(payload) == entry.file_size, "Incomplete ZIP member.")
                files[name] = payload
        roots = [name for name in files if name.lower().endswith(".urdf")]
        require(len(roots) == 1, "Include exactly one expanded URDF.")
        origin = roots[0]
        robot = fromstring(files[origin], forbid_dtd=True, forbid_entities=True, forbid_external=True)
        require(robot.tag == "robot" and (robot.get("name") or "").strip(), "Invalid URDF root.")
        links = robot.findall("link")
        names = {link.get("name") for link in links}
        require(0 < len(names) == len(links) and all(names), "Invalid URDF link names.")
        children, parents = {}, set()
        for joint in robot.findall("joint"):
            parent, child = joint.find("parent"), joint.find("child")
            require(parent is not None and child is not None)
            a, b = parent.get("link"), child.get("link")
            require(a in names and b in names and b not in parents and a != b)
            parents.add(b)
            children.setdefault(a, []).append(b)
        stack = list(names - parents)
        require(len(stack) == 1, "Invalid URDF root link.")
        visited = set()
        while stack:
            name = stack.pop()
            require(name not in visited)
            visited.add(name)
            stack.extend(children.get(name, []))
        require(visited == names, "Invalid URDF link graph.")
        # Check real referenced resource existence. Extras (including zero-byte
        # placeholders, README, scripts, calibration and nested archives) stay
        # opaque; the actual geometry decoder separately handles supported formats.
        checked = set()
        for tag in robot.iter():
            if tag.tag not in {"mesh", "texture"}:
                continue
            name = dependency(tag.get("filename") or "", origin, files)
            require(bool(files[name]), "Empty URDF dependency.")
            if name not in checked:
                if name.lower().endswith(".glb"):
                    provider_glb(files[name])
                elif name.lower().endswith(".stl"):
                    payload = files[name]
                    # Binary STL has a fixed record width; ASCII STL remains
                    # accepted, and its geometry is decoded only at actual use.
                    if len(payload) >= 84 and (len(payload)-84) % 50 == 0:
                        count = struct.unpack_from("<I", payload, 80)[0]
                        if count > 0 and len(payload) == 84+count*50:
                            require(all(math.isfinite(v) for *values, _ in
                                        struct.iter_unpack("<12fH", memoryview(payload)[84:])
                                        for v in values), "Non-finite STL geometry.")
                        else:
                            require(payload.lstrip().lower().startswith(b"solid"),
                                    "Malformed STL record length.")
                    else:
                        require(payload.lstrip().lower().startswith(b"solid"),
                                "Malformed STL framing.")
            checked.add(name)
    except (BadZipFile, OSError, EOFError, RuntimeError, ValueError, ParseError,
            DefusedXmlException, zlib.error, TypeError, AttributeError, RecursionError):
        raise InvalidDelivery("Invalid URDF ZIP container or dependency structure.") from None


def validate_provider_model(data, fmt):
    if fmt == "glb":
        provider_glb(data)
    elif fmt == "zip":
        provider_zip(data)
    else:
        raise InvalidDelivery("Unknown provider model format.")
