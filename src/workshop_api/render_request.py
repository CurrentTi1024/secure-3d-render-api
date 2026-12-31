"""Integrity assertions for the API's private Render multipart file parts."""

import hashlib
import re

from fastapi import HTTPException

# Verified Render scene-instance capability; Workbench exposes the same
# authoritative effective limit to browser clients.
MAX_SCENE_INSTANCES = 48
_MAX_ASSET_BYTES = 32 * 1024**2
_MAX_SCENE_BYTES = 64 * 1024**2


def _render_file_metadata(raw: bytes) -> tuple[str, str]:
    """Safe synthetic multipart names, never user-controlled names or MIME types.

    This identifies the likely container only. Render still validates all bytes,
    dependencies and limits; no signature match grants format acceptance.
    """
    if raw.startswith(b"glTF"):
        return "part.glb", "model/gltf-binary"
    if raw.startswith(b"PK\x03\x04"):
        return "part.zip", "application/zip"
    if raw.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "part.7z", "application/x-7z-compressed"
    if raw[:4096].removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
        return "part.urdf", "application/xml"
    return "part.bin", "application/octet-stream"


def verified_render_parts(files, *, content_type=None):
    """Hash exactly the immutable bytes passed to HTTPX; no model-sized copy."""
    parts = tuple(files.items())
    if len(parts) > MAX_SCENE_INSTANCES or any(not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', key) for key, _ in parts):
        raise HTTPException(422, "Invalid rendering input.")
    if any(type(raw) is not bytes or not raw for _, raw in parts):
        raise HTTPException(422, "Invalid rendering input.")
    if sum(len(raw) for _, raw in parts) > _MAX_SCENE_BYTES:
        raise HTTPException(413, "The scene exceeds 64 MiB.")
    if any(len(raw) > _MAX_ASSET_BYTES for _, raw in parts):
        raise HTTPException(413, "The model exceeds the rendering input limit.")
    return {
        key: (
            filename,
            raw,
            content_type or detected_type,
            {
                "X-Render-Asset-Sha256": hashlib.sha256(raw).hexdigest(),
                "X-Render-Asset-Bytes": str(len(raw)),
            },
        )
        for key, raw in parts
        for filename, detected_type in (_render_file_metadata(raw),)
    }
