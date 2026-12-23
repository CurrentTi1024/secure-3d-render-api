"""Strict private Render surface-cut transport; never expose the returned GLB."""

import base64
import hashlib
import io
import json
import math
import re

import httpx
from fastapi import HTTPException
from PIL import Image

from workshop_api.render_client_v1 import _bounded_body, unavailable
from workshop_api.render_response import invalid_render, media_type, validate_binary

ALGORITHM = "surface-window-v1"
ACTIONS = frozenset({"surface-cut-capability", "surface-cut-preview", "surface-cut-derive"})
MAX_PNG = 3 * 1024**2
MAX_PAIRED_PNG = 7 * 1024**2 // 2
MAX_JSON = 5 * 1024**2
MAX_GLB = 32 * 1024**2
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


def validate_png(value):
    try:
        if not isinstance(value, str) or not 0 < len(value) <= 4 * ((MAX_PNG + 2) // 3):
            raise ValueError
        raw = base64.b64decode(value, validate=True)
        if not 0 < len(raw) <= MAX_PNG:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
            if im.size != (1000, 700) or im.n_frames != 1:
                raise ValueError
            im.verify()
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
            im.load()
        return len(raw)
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise invalid_render() from None


def validate_cut_data(action, payload, options):
    base = {"algorithm", "sourceSha256", "sourceFaces"}
    fields = (
        base | {"boundsMinM", "boundsMaxM"}
        if action == "surface-cut-capability"
        else base
        | {
            "derivedSha256",
            "resultFaces",
            "anchorCompensationM",
            "view",
            "cutterMinM",
            "cutterMaxM",
            "previewPng",
            "sourcePreviewPng",
        }
    )
    if (
        type(payload) is not dict
        or set(payload) != fields
        or payload["algorithm"] != ALGORITHM
        or payload["sourceSha256"] != options["sourceSha256"]
        or type(payload["sourceFaces"]) is not int
        or not 0 < payload["sourceFaces"] <= 10_000
    ):
        raise invalid_render()
    if action == "surface-cut-capability":
        lo, hi = payload["boundsMinM"], payload["boundsMaxM"]
        if not vec(lo, 20) or not vec(hi, 20) or any(a > b for a, b in zip(lo, hi)):
            raise invalid_render()
    else:
        digest = payload["derivedSha256"]
        if (
            type(digest) is not str
            or not SHA.fullmatch(digest)
            or digest == options["sourceSha256"]
            or type(payload["resultFaces"]) is not int
            or not 0 < payload["resultFaces"] <= 100_000
            or not vec(payload["anchorCompensationM"], 40)
            or payload["view"] != options["view"]
            or any(
                not vec(payload[key], 20) or list(payload[key]) != list(options[key])
                for key in ("cutterMinM", "cutterMaxM")
            )
        ):
            raise invalid_render()
        if (
            validate_png(payload["previewPng"]) + validate_png(payload["sourcePreviewPng"])
            > MAX_PAIRED_PNG
        ):
            raise invalid_render()
    return payload


def call_surface_cut(client, origin, headers, action, raw, options):
    if action not in ACTIONS or not 0 < len(raw) <= MAX_GLB:
        raise ValueError("Invalid surface-cut request.")
    if hashlib.sha256(raw).hexdigest() != options["sourceSha256"]:
        raise invalid_render()
    try:
        with client.stream(
            "POST",
            origin + "/api/v1/render/" + action,
            headers=headers,
            follow_redirects=False,
            data={"options": json.dumps(options, allow_nan=False)},
            files={"file": ("part.glb", raw, "model/gltf-binary")},
        ) as response:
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
                response, MAX_JSON if action == "surface-cut-preview" else 16_384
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
            422, "This model or cut is unsupported. Check the cut box and try again."
        )
    if status != 200 or envelope["code"] or action == "surface-cut-derive":
        raise invalid_render()
    return validate_cut_data(action, envelope["data"], options)
