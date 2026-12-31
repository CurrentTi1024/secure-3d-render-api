"""Shared response checking for both private Render contracts."""

import base64
import io
import math
import re
import struct

from fastapi import HTTPException
from PIL import Image

from .generated_delivery import InvalidDelivery, _glb
from .preview_views import ORTHOGONAL_VIEWS, PREVIEW_VIEWS
from .protected_png import validate_provider_preview

BINARY_ACTIONS = frozenset({"resize", "export", "demo", "urdf"})


def invalid_render():
    return HTTPException(502, "The rendering service returned an invalid response.")


def media_type(response):
    return response.headers.get("content-type", "").partition(";")[0].strip().lower()


def valid_number(value):
    return type(value) in (int, float) and abs(value) < 1e20 and math.isfinite(value)


def validate_binary(response, *, strict=False, structural=False):
    raw = response.content
    if media_type(response) != "model/gltf-binary" or not raw.startswith(b"glTF"):
        raise invalid_render()
    if strict and (len(raw) < 20 or struct.unpack_from("<II", raw, 4) != (2, len(raw))):
        raise invalid_render()
    if structural:
        try:
            _glb(raw, max_triangles=1_500_000, max_accessor_count=4_500_000)
        except InvalidDelivery:
            raise invalid_render() from None
    return raw


def validate_render_data(op, payload, *, interaction_proxy=False, point_count=None, strict=False, options=None):
    invalid = invalid_render()
    if not isinstance(payload, dict):
        raise invalid
    if op == "lod-build":
        from .platform.display_lod import decode_receipt
        decode_receipt(payload, (options or {}).get("sourceSha256"))
        return payload
    if op == "frame" and "selectedWorldPose" in payload:
        _world_pose(payload, point_count, options)
    if strict:
        return _strict_result(op, payload, interaction_proxy=interaction_proxy, point_count=point_count, options=options)
    if op == "frame":
        if "distance" in payload:
            if not valid_number(payload["distance"]) or payload["distance"] < 0:
                raise invalid
        elif not isinstance(payload.get("image"), str) or not payload["image"].startswith(
            "iVBORw0KGgo"
        ):
            raise invalid
    elif op == "inspect":
        dimensions = payload.get("dimensions")
        if (
            not isinstance(dimensions, list)
            or len(dimensions) != 3
            or not all(valid_number(value) and value > 0 for value in dimensions)
        ):
            raise invalid
    elif op == "rig" and any(
        not isinstance(payload.get(key), list) for key in ("links", "controls")
    ):
        raise invalid
    elif op in {"preview-six", "preview-views"}:
        views = payload.get("views")
        if not isinstance(views, dict):
            raise invalid
        if op == "preview-views" and set(views) != set(PREVIEW_VIEWS):
            raise invalid
    if op in ("frame", "preview-six", "preview-views"):
        names = {"approximate", "originalTriangles", "renderedTriangles"}
        present = names & payload.keys()
        if interaction_proxy:
            if present != names or type(payload.get("approximate")) is not bool:
                raise invalid
            original, rendered = payload["originalTriangles"], payload["renderedTriangles"]
            if (
                type(original) is not int
                or type(rendered) is not int
                or not 0 < rendered <= min(original, 1_000_000)
                or not 0 < original <= 3_000_000
                or payload["approximate"] != (rendered < original)
            ):
                raise invalid
            if op == "frame" and "distance" in payload:
                raise invalid
            if op in ("preview-six", "preview-views"):
                dimensions = payload.get("dimensionsMm")
                if (
                    not isinstance(dimensions, list)
                    or len(dimensions) != 3
                    or any(not valid_number(v) or v <= 0 for v in dimensions)
                ):
                    raise invalid
        elif present:
            # Rollback/legacy clients accept an additive v2.4 zero-point exact
            # marker set, but never a proxy, partial marker or pick/measure stats.
            if op != "frame" or point_count not in (None, 0) or "distance" in payload:
                raise invalid
            _stats(payload, maximum=1_500_000, exact=True)
    return payload


def _number_between(value, low, high):
    return valid_number(value) and low <= value <= high


def _vector(value, low, high):
    return isinstance(value, list) and len(value) == 3 and all(
        _number_between(v, low, high) for v in value
    )


def _native_name(value):
    return isinstance(value, str) and 0 < len(value) <= 255 and all(
        ord(c) >= 32 and ord(c) != 127 and not 0xD800 <= ord(c) <= 0xDFFF for c in value
    )


def _alias(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value))


def _png(value, size=None, *, visible=True, detail=False):
    limit = (8 if detail else 4) * 1024**2
    if not isinstance(value, str) or not 0 < len(value) <= 4 * ((limit + 2) // 3):
        raise invalid_render()
    try:
        raw = base64.b64decode(value, validate=True)
        if size is None:
            # Static display pictures do not carry editor/pick coordinates.
            validate_provider_preview(raw, require_visible=visible, limit=4 * 1024**2)
            return
        # Canonical 8-bit true-color RGBA, single ordinary PNG. No APNG or data after IEND.
        if not raw.startswith(b"\x89PNG\r\n\x1a\n") or raw[24:26] != b"\x08\x06":
            raise ValueError
        offset = 8
        while offset + 12 <= len(raw):
            length = int.from_bytes(raw[offset:offset+4], "big")
            kind = raw[offset+4:offset+8]
            offset += length + 12
            if offset > len(raw) or kind in {b"acTL", b"fcTL", b"fdAT"}:
                raise ValueError
            if kind == b"IEND":
                if length or offset != len(raw):
                    raise ValueError
                break
        else:
            raise ValueError
        # Verify CRC and load pixels separately. Dimensions checked before decoding.
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
            if im.size != size or im.n_frames != 1 or im.mode != "RGBA":
                raise ValueError
            im.verify()
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
            im.load()
            if visible and not im.getchannel("A").getextrema()[1]:
                raise ValueError
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise invalid_render() from None


def _stats(payload, *, maximum, exact=False):
    original, rendered = payload.get("originalTriangles"), payload.get("renderedTriangles")
    if (type(original) is not int or type(rendered) is not int
            or not 0 < rendered <= min(original, maximum)
            or not 0 < original <= (maximum if exact else 3_000_000)
            or type(payload.get("approximate")) is not bool
            or payload["approximate"] != (rendered < original)
            or exact and rendered != original):
        raise invalid_render()


def _world_pose(p, point_count, options):
    pose = p["selectedWorldPose"]
    if (not p.get("selected") or point_count in (1, 2) or not isinstance(pose, dict)
            or (options is not None and "selected" in options and p["selected"] != options["selected"])
            or set(pose) != {"positionMm", "rotationDeg"}
            or not _vector(pose["positionMm"], -1e19, 1e19)
            or not _vector(pose["rotationDeg"], -180, 180)):
        raise invalid_render()


def _strict_result(op, p, *, interaction_proxy, point_count, options):
    def reject(condition):
        if condition:
            raise invalid_render()

    stats = {"approximate", "originalTriangles", "renderedTriangles"}
    if op == "frame":
        if point_count == 2:
            reject(set(p) != {"distance"} or not valid_number(p.get("distance")) or p["distance"] < 0)
            return p
        required = {"view", "azimuth", "elevation", "image", "span", "center", "right", "up", "selected"}
        allowed = required | stats | {"linkId", "background", "layer", "localRight", "localUp", "selectedWorldPose"}
        reject(not required <= p.keys() or bool(p.keys() - allowed))
        reject(p["view"] not in (*PREVIEW_VIEWS, "orbit") or
               not _number_between(p["azimuth"], -360, 360) or
               not _number_between(p["elevation"], -89.99, 89.99) or
               not _number_between(p["span"], .01, 10_000_000) or
               not _vector(p["center"], -10_000_000, 10_000_000) or
               any(not _vector(p[k], -1, 1) for k in ("right", "up")) or
               not (p["selected"] == "" or _alias(p["selected"])))
        reject(any(abs(sum(v*v for v in p[key]) - 1) > 1e-5 for key in ("right", "up")) or
               abs(sum(a*b for a,b in zip(p["right"], p["up"]))) > 1e-5)
        if options and "nodes" in options:
            ids = {n["id"] for n in options["nodes"]}
            reject(bool(p["selected"]) and p["selected"] not in ids)
        reject("linkId" in p and (not p["selected"] or not _native_name(p["linkId"])))
        for a,b in (("background", "layer"), ("localRight", "localUp")):
            reject((a in p) != (b in p))
        if "localRight" in p:
            reject(any(not _vector(p[k], -1e10, 1e10) for k in ("localRight", "localUp")))
        size = tuple((options or {}).get("viewport", (1000, 700)))
        detail = bool(options and options.get("detailPreview"))
        if detail:
            reject(bool(p["selected"]) or "layer" in p or "background" in p or
                   size[0] * size[1] > 1_800_000)
        _png(p["image"], size, detail=detail)
        if "layer" in p:
            _png(p["background"], size, visible=False)
            _png(p["layer"], size)
        if point_count == 1:
            reject(not p["selected"] or bool(stats & p.keys()) or interaction_proxy)
        else:
            _stats(p, maximum=1_000_000 if interaction_proxy else 1_500_000, exact=not interaction_proxy)
    elif op in {"preview-six", "preview-views"}:
        expected = set(ORTHOGONAL_VIEWS if op == "preview-six" else PREVIEW_VIEWS)
        reject(not isinstance(p.get("views"), dict) or set(p["views"]) != expected)
        allowed = {"views"}
        if interaction_proxy:
            allowed |= stats | {"dimensionsMm"}
            _stats(p, maximum=1_000_000)
            reject(not _vector(p.get("dimensionsMm"), 1e-6, 1e10))
        reject(set(p) != allowed)
        for value in p["views"].values():
            _png(value)
    elif op == "inspect":
        reject(not _vector(p.get("dimensions"), 1e-6, 1e10))
        allowed = {"dimensions"}
        if "proxy" in p:
            allowed |= {"proxy", "originalFaces", "proxyFaces"}
            reject(not interaction_proxy or type(p.get("originalFaces")) is not int or
                   type(p.get("proxyFaces")) is not int or
                   not 0 < p["proxyFaces"] <= p["originalFaces"] <= 1_000_000 or
                   not isinstance(p["proxy"], str) or len(p["proxy"]) > 4*((32*1024**2+2)//3))
            try:
                _glb(base64.b64decode(p["proxy"], validate=True), max_triangles=1_000_000)
            except (InvalidDelivery, ValueError):
                raise invalid_render() from None
        reject(set(p) != allowed)
    elif op == "rig":
        reject(set(p) != {"links", "controls"} or not isinstance(p.get("links"), list) or
               not 0 < len(p["links"]) <= 512 or not all(_native_name(n) for n in p["links"]) or
               len(set(p["links"])) != len(p["links"]) or not isinstance(p.get("controls"), list) or
               len(p["controls"]) > 256)
        seen = set()
        for c in p["controls"]:
            reject(not isinstance(c, dict) or set(c) != {"name","type","lower","upper","default"} or
                   not _native_name(c["name"]) or c["name"] in seen or
                   c["type"] not in ("continuous","revolute","prismatic") or
                   any(not _number_between(c[k], -1e6, 1e6) for k in ("lower","upper","default")) or
                   not c["lower"] <= c["default"] <= c["upper"])
            seen.add(c["name"])
    elif op == "health":
        reject(set(p) != {"ready", "backend"} or p["ready"] is not True or
               not isinstance(p["backend"], str) or not 0 < len(p["backend"]) <= 128)
    return p
