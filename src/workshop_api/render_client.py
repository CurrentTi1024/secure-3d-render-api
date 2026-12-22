import json
import os

import httpx
from fastapi import HTTPException

from .render_response import (
    BINARY_ACTIONS,
    invalid_render,
    media_type,
    validate_binary,
    validate_render_data,
)

TOKEN = os.environ["WORKER_TOKEN"]
URL = os.getenv("RENDER_URL", "http://127.0.0.1:8921")
client = httpx.Client(timeout=45, trust_env=False, headers={"Authorization": "Bearer " + TOKEN})


def worker(op, files=None, **opts):
    try:
        if files:
            if sum(map(len, files.values())) > 64 * 1024**2:
                raise HTTPException(413, "The scene exceeds 64 MiB.")
            r = client.post(
                URL + "/internal/" + op,
                data=None if op in ("urdf", "rig") else {"options": json.dumps(opts)},
                files={k: ("part.glb", v) for k, v in files.items()},
            )
        else:
            r = client.post(URL + "/internal/" + op, json=opts)
    except httpx.HTTPError:
        raise HTTPException(503, "The rendering service is temporarily unavailable.")
    if not r.is_success:
        retry = r.headers.get("Retry-After", "")
        if r.status_code == 503 and retry.isascii() and retry.isdecimal() and len(retry) <= 4:
            raise HTTPException(
                503, "Rendering capacity is busy.", headers={"Retry-After": retry}
            )
        if r.status_code == 422:
            detail = None
            try:
                body = r.json()
                if isinstance(body, dict) and isinstance(body.get("detail"), str):
                    detail = body["detail"]
            except ValueError:
                pass
            if detail and detail.startswith("URDF \u00b7 ") and len(detail) <= 512:
                raise HTTPException(422, detail)
            if detail == "No surface":
                raise HTTPException(422, "No surface selected. Try again.")
            raise HTTPException(422, "Unsupported model or scene.")
        raise HTTPException(503, "The rendering service is temporarily unavailable.")
    return validate_response(op, r)


def validate_response(op, response):
    if op in BINARY_ACTIONS:
        return validate_binary(response)
    if media_type(response) != "application/json":
        raise invalid_render()
    try:
        payload = response.json()
    except ValueError:
        raise invalid_render() from None
    return validate_render_data(op, payload)


# Keep private worker diagnostics, internal file references and geometry extensions private
# even when the cross-service contract gains fields.
_FRAME_FIELDS = frozenset(
    {
        "view",
        "azimuth",
        "elevation",
        "image",
        "span",
        "center",
        "right",
        "up",
        "selected",
        "linkId",
        "background",
        "layer",
        "distance",
        "localRight",
        "localUp",
    }
)


def public_frame(result):
    return {field: value for field, value in result.items() if field in _FRAME_FIELDS}
