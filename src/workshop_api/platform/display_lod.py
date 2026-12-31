"""Verified persistent GLB display derivatives; model bytes remain authoritative."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import math
import re
import struct
from collections import OrderedDict
from time import monotonic
from uuid import UUID

from anyio import to_thread
from fastapi import HTTPException

LOG = logging.getLogger(__name__)
ROLE = "display_glb"
VERSION = "workbench-static-lod-v1"
GLB_LIMIT = 24 * 1024**2
OPTIONS_LIMIT = 256 * 1024
SHA = re.compile(r"^[a-f0-9]{64}$")
SOURCE_FIELDS = (
    "sourceSha256",
    "algorithmVersion",
    "sourceFaces",
    "sourceBoundsM",
    "sourceAnchorM",
    "sourceDimensionsMm",
    "sourceCornersM",
)
DISPLAY_FIELDS = (*SOURCE_FIELDS, "proxyFaces", "proxySha256")
REBUILD_MESSAGE = "Display LOD rebuild required"
BAD_LOD_MESSAGE = "Invalid display LOD metadata"
FALLBACK_MESSAGES = frozenset({REBUILD_MESSAGE, BAD_LOD_MESSAGE})
# Advisory process-local suppression only; authoritative durability and repair
# ownership remain file_ops/PG. Never store model bytes or user-visible paths here.
_unusable_keys = OrderedDict()


def _cache_key(desc):
    return digest((desc["key"] + "\0" + desc["sha256"]).encode())


def mark_unusable(desc):
    if (
        isinstance(desc, dict)
        and isinstance(desc.get("key"), str)
        and is_sha(desc.get("sha256"))
    ):
        key = _cache_key(desc)
        _unusable_keys[key] = True
        _unusable_keys.move_to_end(key)
        while len(_unusable_keys) > 128:
            _unusable_keys.popitem(last=False)


def known_unusable(desc):
    return bool(
        isinstance(desc, dict)
        and isinstance(desc.get("key"), str)
        and is_sha(desc.get("sha256"))
        and _cache_key(desc) in _unusable_keys
    )


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def invalid():
    return HTTPException(502, "The rendering service returned an invalid display derivative.")


def is_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def vector(v):
    return (
        isinstance(v, list)
        and len(v) == 3
        and all(type(x) in (int, float) and abs(x) < 1e20 and math.isfinite(x) for x in v)
    )


def _near(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=1e-8)


def valid_source(meta):
    if not isinstance(meta, dict):
        return False
    bounds = meta.get("sourceBoundsM")
    anchor = meta.get("sourceAnchorM")
    dims = meta.get("sourceDimensionsMm")
    corners = meta.get("sourceCornersM")
    if not (
        is_sha(meta.get("sourceSha256"))
        and meta.get("algorithmVersion") == VERSION
        and type(meta.get("sourceFaces")) is int
        and 0 < meta["sourceFaces"] <= 1_500_000
        and isinstance(bounds, list)
        and len(bounds) == 2
        and all(vector(v) for v in bounds)
        and vector(anchor)
        and vector(dims)
        and all(v > 0 for v in dims)
        and isinstance(corners, list)
        and 0 < len(corners) <= 8000
        and len(corners) % 8 == 0
        and all(vector(v) for v in corners)
    ):
        return False
    return all(
        hi > lo
        and _near(min(c[i] for c in corners), lo)
        and _near(max(c[i] for c in corners), hi)
        and math.isclose((hi - lo) * 1000, dims[i], rel_tol=0, abs_tol=0.0001)
        for i, (lo, hi) in enumerate(zip(*bounds, strict=True))
    )


def valid_display(meta, source_sha=None):
    return (
        isinstance(meta, dict)
        and set(meta) == set(DISPLAY_FIELDS)
        and valid_source(meta)
        and (source_sha is None or meta["sourceSha256"] == source_sha)
        and type(meta.get("proxyFaces")) is int
        and 100_000 < meta["sourceFaces"]
        and 0 < meta["proxyFaces"] < meta["sourceFaces"]
        and meta["proxyFaces"] <= 250_000
        and is_sha(meta.get("proxySha256"))
        and meta["proxySha256"] != meta["sourceSha256"]
    )


def _asset_directory(key):
    """An immutable candidate or historical create operation stays inside its asset."""
    parts = key.split("/")
    if len(parts) > 4 and parts[-3] in {"candidate", "ops", "create"}:
        try:
            UUID(parts[-4])
            if parts[-3] == "create":
                if not parts[-2].isdigit():
                    return key.rsplit("/", 1)[0]
            else:
                UUID(parts[-2])
            return "/".join(parts[:-3])
        except ValueError:
            pass
    return key.rsplit("/", 1)[0]


def safe_retire_key(desc, source):
    """Retire only a known display filename inside that exact immutable asset root."""
    if not isinstance(desc, dict) or not isinstance(source, dict) or desc.get("role") != ROLE:
        return None
    key, original = desc.get("key"), source.get("key")
    if (
        not isinstance(key, str)
        or not isinstance(original, str)
        or key == original
        or not re.fullmatch(r"[A-Za-z0-9_./-]{1,1024}", key)
        or any(x in {"", ".", ".."} for x in key.split("/"))
        or not re.fullmatch(r"(?:[A-Za-z0-9_-]+\.)?display\.glb", key.rsplit("/", 1)[-1])
        or _asset_directory(key) != _asset_directory(original)
    ):
        return None
    return key


def valid_descriptor(desc, source):
    """No caller-supplied source or wildcard path; both descriptors are persisted."""
    if not isinstance(desc, dict) or not isinstance(source, dict):
        return False
    meta = desc.get("displayLod")
    return (
        desc.get("role") == ROLE
        and desc.get("contentType") == "model/gltf-binary"
        and source.get("contentType") == "model/gltf-binary"
        and is_sha(source.get("sha256"))
        and valid_display(meta, source["sha256"])
        and meta["proxySha256"] == desc.get("sha256")
        and type(desc.get("bytes")) is int
        and 0 < desc["bytes"] <= GLB_LIMIT
        and isinstance(desc.get("key"), str)
        and isinstance(source.get("key"), str)
        and desc["key"] != source["key"]
        and safe_retire_key(desc, source) is not None
    )


def descriptor(extras, source):
    """Exactly one matching immutable source-bound derivative, else optional miss."""
    if not isinstance(extras, list):
        return None
    matches = [
        d
        for d in extras
        if isinstance(d, dict) and d.get("role") == ROLE and valid_descriptor(d, source)
    ]
    return matches[0] if len(matches) == 1 else None


def decode_receipt(value, source_sha=None):
    if not isinstance(value, dict) or set(value) != set(SOURCE_FIELDS) | {"status", "lod"}:
        raise invalid()
    if not valid_source(value) or (
        source_sha is not None and value["sourceSha256"] != source_sha
    ):
        raise invalid()
    if not isinstance(value["status"], str):
        raise invalid()
    if value["status"] in {"not_needed", "unavailable"}:
        if value["lod"] is not None:
            raise invalid()
        return None
    lod = value["lod"]
    if (
        value["status"] != "ready"
        or not isinstance(lod, dict)
        or set(lod) != {"faces", "sha256", "bytes", "base64"}
    ):
        raise invalid()
    meta = {
        **{k: value[k] for k in SOURCE_FIELDS},
        "proxyFaces": lod["faces"],
        "proxySha256": lod["sha256"],
    }
    size, encoded = lod["bytes"], lod["base64"]
    if not (
        valid_display(meta, source_sha)
        and type(size) is int
        and 28 <= size <= GLB_LIMIT
        and isinstance(encoded, str)
        and len(encoded) == 4 * ((size + 2) // 3)
    ):
        raise invalid()
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise invalid() from None
    if (
        len(raw) != size
        or raw[:4] != b"glTF"
        or struct.unpack_from("<II", raw, 4) != (2, size)
        or digest(raw) != meta["proxySha256"]
    ):
        raise invalid()
    # Persist only the renderer's explicitly marked private display derivative.
    # Validate the binding before storage; later scene admission rechecks it.
    try:
        chunk_size, chunk_type = struct.unpack_from("<II", raw, 12)
        if (
            chunk_type != 0x4E4F534A
            or not 0 < chunk_size <= 4 * 1024**2
            or chunk_size + 20 > size
        ):
            raise ValueError

        def unique(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError
            return result

        document = json.loads(raw[20 : 20 + chunk_size], object_pairs_hook=unique)
        marker = document["asset"]["extras"]["workbenchDisplayLod"]
        if marker != {k: v for k, v in meta.items() if k != "proxySha256"}:
            raise ValueError
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError, struct.error):
        raise invalid() from None
    return raw, meta


async def optional_build(render, raw, original_faces):
    """Attempt one bounded private computation only for known dense static GLBs."""
    if type(original_faces) is not int or original_faces <= 100_000:
        return None
    from workshop_api.render_client_v1 import render_deadline

    outer = render_deadline.get()
    # Do not exhaust the parent budget for the optional derivative. Preserve
    # half of the remaining deadline for authoritative uploads/commit.
    if outer is not None and outer <= monotonic():
        return None
    token = render_deadline.set((monotonic() + outer) / 2 if outer is not None else None)
    try:
        sha = await to_thread.run_sync(digest, raw)
        result = await render(
            "lod-build", {"asset": raw}, sourceSha256=sha, allow_integrity_retry=False
        )
        decoded = await to_thread.run_sync(decode_receipt, result, sha)
        if decoded is None:
            return None
        proxy, meta = decoded
        if meta["sourceFaces"] != original_faces:
            raise invalid()
        return (ROLE, "display.glb", proxy, "model/gltf-binary", {"displayLod": meta})
    except HTTPException as exc:
        LOG.info(
            "Optional GLB display derivative unavailable; original retained (%s).",
            exc.status_code,
        )
        return None
    finally:
        render_deadline.reset(token)


def display_options_fit(opts):
    # The existing private multipart options contract bounds UTF-8 JSON bytes.
    try:
        return (
            len(json.dumps(opts, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            <= OPTIONS_LIMIT
        )
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return False
