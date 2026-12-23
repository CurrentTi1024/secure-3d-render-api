"""Shared response checking for both private Render contracts."""

import math
import struct

from fastapi import HTTPException

from .preview_views import PREVIEW_VIEWS

BINARY_ACTIONS = frozenset({"resize", "export", "demo", "urdf"})


def invalid_render():
    return HTTPException(502, "The rendering service returned an invalid response.")


def media_type(response):
    return response.headers.get("content-type", "").partition(";")[0].strip().lower()


def valid_number(value):
    return type(value) in (int, float) and abs(value) < 1e20 and math.isfinite(value)


def validate_binary(response, *, strict=False):
    raw = response.content
    if media_type(response) != "model/gltf-binary" or not raw.startswith(b"glTF"):
        raise invalid_render()
    if strict and (len(raw) < 20 or struct.unpack_from("<II", raw, 4) != (2, len(raw))):
        raise invalid_render()
    return raw


def validate_render_data(op, payload, *, interaction_proxy=False):
    invalid = invalid_render()
    if not isinstance(payload, dict):
        raise invalid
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
            # Exact operations must never silently use simplified geometry.
            raise invalid
    return payload
