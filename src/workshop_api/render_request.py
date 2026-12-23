"""Integrity assertions for the API's private Render multipart file parts."""

import hashlib
import re

from fastapi import HTTPException

_MAX_ASSET_BYTES = 32 * 1024**2
_MAX_SCENE_BYTES = 64 * 1024**2


def verified_render_parts(files, *, content_type=None):
    """Hash exactly the immutable bytes passed to HTTPX; no model-sized copy."""
    parts = tuple(files.items())
    if len(parts) > 24 or any(not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', key) for key, _ in parts):
        raise HTTPException(422, "Invalid rendering input.")
    if any(type(raw) is not bytes or not raw for _, raw in parts):
        raise HTTPException(422, "Invalid rendering input.")
    if sum(len(raw) for _, raw in parts) > _MAX_SCENE_BYTES:
        raise HTTPException(413, "The scene exceeds 64 MiB.")
    if any(len(raw) > _MAX_ASSET_BYTES for _, raw in parts):
        raise HTTPException(413, "The model exceeds the rendering input limit.")
    return {
        key: (
            "part.glb",
            raw,
            content_type,
            {
                "X-Render-Asset-Sha256": hashlib.sha256(raw).hexdigest(),
                "X-Render-Asset-Bytes": str(len(raw)),
            },
        )
        for key, raw in parts
    }
