"""Strict private Render surface-cut transport; never expose the returned GLB."""

import base64
import hashlib
import io
import json
import math
import re
import struct
import zlib

import httpx
from fastapi import HTTPException
from PIL import Image

from workshop_api.protected_png import MAX_PREVIEW_EDGE, MAX_PREVIEW_PIXELS
from workshop_api.render_client_v1 import _bounded_body, unavailable
from workshop_api.render_request import verified_render_parts
from workshop_api.render_response import invalid_render, media_type, validate_binary

from .metadata import VIEWS
from .surface_cut_selection import (
    MAX_DEPTH_MM,
    MIN_DEPTH_MM,
    ORTHO,
    PRISM_ALGORITHM,
    PRISM_FIELDS,
    finite_number,
    sha256_string,
    valid_prism_fields,
)

ALGORITHM = "surface-window-v1"
ACTIONS = frozenset({
    "surface-cut-capability", "surface-cut-source", "surface-cut-preview", "surface-cut-derive",
})
MAX_PNG = 3 * 1024**2
MAX_PAIRED_PNG = 7 * 1024**2 // 2
MAX_JSON = 5 * 1024**2
MAX_PNG_CHUNKS = 128  # Pillow emits about 64 KiB per IDAT at these sizes.
MAX_GLB = 32 * 1024**2
MAX_SURFACE_FACES = 1_000_000  # Absolute protocol ceiling; Render deployment may be lower.
SHA = re.compile(r"^[a-f0-9]{64}$")


def _unique(items):
    result = {}
    for k, v in items:
        if k in result:
            raise ValueError("Duplicate Render response field.")
        result[k] = v
    return result


def _invalid_constant(_):
    raise ValueError("Invalid Render response number.")


def vec(value, bound):
    return (
        isinstance(value, (tuple, list))
        and len(value) == 3
        and all(type(x) in (int, float) and abs(x) <= bound and math.isfinite(x) for x in value)
    )


def _validate_png_chunks(raw, size):
    """Accept only the metadata-free RGB(A) raster emitted by private VTK/Pillow.

    Pillow's normal decoder tolerates trailing bytes, private/textual ancillary
    chunks and extraneous bytes inside IDAT. Do not forward those to a browser
    or durable preview store under the protected-image-only contract.
    """
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError
    pos = 8
    inflater = None
    remaining = 0
    row_stride = 0
    produced = 0
    chunks = 0
    view = memoryview(raw)
    while pos + 12 <= len(raw):
        chunks += 1
        if chunks > MAX_PNG_CHUNKS:
            raise ValueError
        length, kind = struct.unpack_from(">I4s", raw, pos)
        end = pos + 12 + length
        if end > len(raw):
            raise ValueError
        chunk = view[pos + 8 : end - 4]
        if zlib.crc32(view[pos + 4 : end - 4]) != struct.unpack_from(">I", raw, end - 4)[0]:
            raise ValueError
        if kind == b"IHDR" and pos == 8 and length == 13:
            width, height, depth, color, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            if (
                (width, height) != size
                or depth != 8
                or color not in (2, 6)
                or compression != 0
                or filtering != 0
                or interlace != 0
            ):
                raise ValueError
            inflater = zlib.decompressobj()
            channels = 3 if color == 2 else 4
            # One PNG row filter byte plus its raster, for each row. Bound
            # decompression before Pillow processes the file a second time.
            row_stride = width * channels + 1
            remaining = row_stride * height
        elif kind == b"IDAT" and inflater is not None and length and not inflater.eof:
            raster = inflater.decompress(chunk, remaining + 1)
            remaining -= len(raster)
            if remaining < 0 or inflater.unconsumed_tail or inflater.unused_data:
                raise ValueError
            first_filter = (-produced) % row_stride
            if any(x > 4 for x in raster[first_filter::row_stride]):
                raise ValueError
            produced += len(raster)
        elif kind == b"IEND" and length == 0 and inflater is not None:
            if not inflater.eof or remaining != 0 or end != len(raw):
                raise ValueError
            return
        else:
            # VTK capture creates a fresh RGB(A) Image from a pixel array,
            # not an uploaded PNG. No ancillary/text/private chunks are needed.
            raise ValueError
        pos = end
    raise ValueError


def decode_png(value, size):
    try:
        if not isinstance(value, str) or not 0 < len(value) <= 4 * ((MAX_PNG + 2) // 3):
            raise ValueError
        raw = base64.b64decode(value, validate=True)
        if not 0 < len(raw) <= MAX_PNG or base64.b64encode(raw).decode("ascii") != value:
            raise ValueError
        if size is None:
            # Durable gallery derivatives have no coordinate coupling. Their
            # actual dimensions may vary, while the private surface-cut raster
            # still requires metadata-free, bounded, exact pixel-stream decoding.
            if len(raw) < 24:
                raise ValueError
            size = struct.unpack_from(">II", raw, 16)
            if not all(0 < axis <= MAX_PREVIEW_EDGE for axis in size) or size[0]*size[1] > MAX_PREVIEW_PIXELS:
                raise ValueError
        _validate_png_chunks(raw, size)
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
            if im.size != size or im.n_frames != 1:
                raise ValueError
            im.verify()
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
            im.load()
        return raw
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError, zlib.error):
        raise invalid_render() from None


def validate_png(value):
    return len(decode_png(value, (1000, 700)))


def decode_surface_views(payload, view_names=VIEWS):
    """The expected derivative previews become durable and browser-visible."""
    views = payload.get("views")
    if not isinstance(views, dict) or set(views) != set(view_names):
        raise invalid_render()
    return {name: decode_png(views[name], None) for name in view_names}


_SOURCE_PROJECTION_FIELDS = {
    "view", "projectionId", "boundsMinM", "boundsMaxM", "width", "height",
    "spanM", "centerM", "right", "up", "depthMaxMm", "imagePng",
}
_VIEW_BASIS = {
    "front": ([1, 0, 0], [0, 1, 0], 2),
    "back": ([-1, 0, 0], [0, 1, 0], 2),
    "right": ([0, 0, -1], [0, 1, 0], 0),
    "left": ([0, 0, 1], [0, 1, 0], 0),
    "top": ([1, 0, 0], [0, 0, -1], 1),
    "bottom": ([-1, 0, 0], [0, 0, -1], 1),
}


def _valid_bounds(lo, hi):
    return vec(lo, 20) and vec(hi, 20) and all(a <= b for a, b in zip(lo, hi))


def _source_projection(payload, options):
    view = options.get("view")
    if view not in ORTHO or payload["view"] != view:
        raise invalid_render()
    right, up, depth_axis = _VIEW_BASIS[view]
    lo, hi = payload["boundsMinM"], payload["boundsMaxM"]
    span, center, depth = payload["spanM"], payload["centerM"], payload["depthMaxMm"]
    if (
        not _valid_bounds(lo, hi)
        or not sha256_string(payload["projectionId"])
        or type(payload["width"]) is not int or payload["width"] != 1000
        or type(payload["height"]) is not int or payload["height"] != 700
        or not finite_number(span, 0.01, 80)
        or not vec(center, 20)
        or not vec(payload["right"], 1) or list(payload["right"]) != right
        or not vec(payload["up"], 1) or list(payload["up"]) != up
        or not finite_number(depth, MIN_DEPTH_MM, MAX_DEPTH_MM)
    ):
        raise invalid_render()
    # Only the agreed canonical authored frame is forwarded. The capability ID
    # is verified again in Render with immutable source bytes at preview/derive.
    extent = [b - a for a, b in zip(lo, hi)]
    if (
        not math.isclose(span, max(1.12 * math.hypot(*extent), 0.01),
                         rel_tol=1e-7, abs_tol=1e-9)
        or not math.isclose(depth, extent[depth_axis] * 1000,
                           rel_tol=1e-7, abs_tol=1e-7)
        or any(not math.isclose(c, (a + b) / 2, rel_tol=1e-7, abs_tol=1e-8)
               for c, a, b in zip(center, lo, hi))
    ):
        raise invalid_render()
    validate_png(payload["imagePng"])


def validate_cut_data(action, payload, options):
    base = {"algorithm", "sourceSha256", "sourceFaces"}
    algorithm = options.get("algorithm")
    if action == "surface-cut-capability" and algorithm == ALGORITHM:
        fields = base | {"boundsMinM", "boundsMaxM"}
    elif action == "surface-cut-source" and algorithm == PRISM_ALGORITHM:
        fields = base | _SOURCE_PROJECTION_FIELDS
    elif action == "surface-cut-preview" and algorithm in (ALGORITHM, PRISM_ALGORITHM):
        fields = base | {
            "derivedSha256", "resultFaces", "anchorCompensationM", "view",
            "previewPng", "sourcePreviewPng",
        }
        fields |= PRISM_FIELDS if algorithm == PRISM_ALGORITHM else {
            "cutterMinM", "cutterMaxM",
        }
    else:
        raise invalid_render()
    if (
        type(payload) is not dict
        or set(payload) != fields
        or payload["algorithm"] != algorithm
        or not sha256_string(payload["sourceSha256"])
        or payload["sourceSha256"] != options["sourceSha256"]
        or type(payload["sourceFaces"]) is not int
        or not 0 < payload["sourceFaces"] <= MAX_SURFACE_FACES
    ):
        raise invalid_render()
    if action == "surface-cut-capability":
        if not _valid_bounds(payload["boundsMinM"], payload["boundsMaxM"]):
            raise invalid_render()
    elif action == "surface-cut-source":
        _source_projection(payload, options)
    else:
        digest = payload["derivedSha256"]
        if (
            not sha256_string(digest)
            or digest == options["sourceSha256"]
            or type(payload["resultFaces"]) is not int
            or not 0 < payload["resultFaces"] <= MAX_SURFACE_FACES
            or not vec(payload["anchorCompensationM"], 40)
            or payload["view"] != options["view"]
        ):
            raise invalid_render()
        if algorithm == PRISM_ALGORITHM:
            echoed = {key: payload[key] for key in PRISM_FIELDS}
            if not valid_prism_fields(echoed) or any(
                echoed[key] != options[key] for key in PRISM_FIELDS
            ):
                raise invalid_render()
        elif any(
            not vec(payload[key], 20) or list(payload[key]) != list(options[key])
            for key in ("cutterMinM", "cutterMaxM")
        ):
            raise invalid_render()
        if (
            validate_png(payload["previewPng"]) + validate_png(payload["sourcePreviewPng"])
            > MAX_PAIRED_PNG
        ):
            raise invalid_render()
    return payload


def call_surface_cut(client, origin, headers, action, raw, options, *, stream=None):
    if action not in ACTIONS or not 0 < len(raw) <= MAX_GLB:
        raise ValueError("Invalid surface-cut request.")
    parts = verified_render_parts({"file": raw}, content_type="model/gltf-binary")
    if parts["file"][3]["X-Render-Asset-Sha256"] != options["sourceSha256"]:
        raise invalid_render()
    url = origin + "/api/render/v1/" + action
    request_body = {
        "data": {"options": json.dumps(options, allow_nan=False)},
        "files": parts,
    }
    try:
        response_context = stream(url, request_body) if stream else client.stream(
            "POST", url, headers=headers, follow_redirects=False, **request_body
        )
        with response_context as response:
            if response.status_code == 404:
                raise HTTPException(404, "Surface editing is unavailable.")
            if response.status_code == 413:
                raise HTTPException(413, "The model exceeds the rendering input limit.")
            if response.status_code in (408, 429, 503, 504):
                raise unavailable(response)
            if response.status_code not in (200, 422):
                raise unavailable()
            status = response.status_code
            kind = media_type(response)
            if (
                action == "surface-cut-derive"
                and response.status_code == 200
                and kind == "model/gltf-binary"
            ):
                data = bytes(_bounded_body(response, MAX_GLB))
                expected = options["expectedDerivedSha256"]
                if (
                    response.headers.get_list("x-glb-sha256") != [expected]
                    or response.headers.get_list("x-glb-source-sha256")
                    != [options["sourceSha256"]]
                    or hashlib.sha256(data).hexdigest() != expected
                ):
                    raise invalid_render()
                return validate_binary(
                    httpx.Response(200, content=data, headers={"Content-Type": kind}),
                    strict=True,
                )
            if kind != "application/json":
                raise invalid_render()
            payload = _bounded_body(
                response,
                MAX_JSON if action in ("surface-cut-preview", "surface-cut-source")
                and response.status_code == 200 else 16_384
            )
    except httpx.HTTPError:
        raise unavailable() from None
    try:
        envelope = json.loads(
            payload, object_pairs_hook=_unique, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError):
        raise invalid_render() from None
    if (
        type(envelope) is not dict
        or set(envelope) != {"code", "message", "data"}
        or type(envelope["code"]) is not int
        or type(envelope["message"]) is not str
    ):
        raise invalid_render()
    if envelope["code"] == 422 and envelope["data"] is None:
        raise HTTPException(
            422, "This model or cut is unsupported. Check the selection and try again."
        )
    if status != 200 or envelope["code"] or action == "surface-cut-derive":
        raise invalid_render()
    return validate_cut_data(action, envelope["data"], options)
