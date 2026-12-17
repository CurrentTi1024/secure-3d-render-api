"""Resolve versioned assets and immutable scene references."""

import copy
import hashlib
import uuid

from fastapi import HTTPException

from .assets import find, interaction_file, path, visible_asset
from .store import get, put


def archive(key, state, item):
    state.setdefault("history", {}).setdefault(item["id"], {})[str(item["version"])] = (
        copy.deepcopy(item)
    )
    previous = path(key, item)
    item["objectId"] = uuid.uuid4().hex
    if item.get("sourceFile"):
        filename = item["sourceFile"]
        put(path(key, item) + filename, get(previous + filename), "application/octet-stream")
    item.pop("proxyDigest", None)


def metadata(a):
    return {
        k: a[k]
        for k in (
            "id",
            "version",
            "name",
            "source",
            "dimensions",
            "calibrated",
            "locked",
            "controls",
            "links",
            "category",
        )
        if k in a
    } | {"editable": "manifest" in a}


def versioned(s, n):
    current = find(s["assets"], n.assetId)
    if current["version"] == n.assetVersion:
        return current
    old = s.get("history", {}).get(n.assetId, {}).get(str(n.assetVersion))
    if not old:
        raise HTTPException(409, "The referenced asset version is unavailable.")
    return old


def resolve_scene(key, s, scene, preview=False, allowed_deleted=frozenset()):
    nodes, binaries, rigs = [], {}, []
    if len({n.id for n in scene.instances}) != len(scene.instances):
        raise HTTPException(422, "Duplicate instance ID.")
    for n in scene.instances:
        a = versioned(s, n)
        current = find(s["assets"], n.assetId)
        if current.get("deleted") and (n.assetId, n.assetVersion) not in allowed_deleted:
            raise HTTPException(404, "The referenced asset is unavailable for new instances.")
        if a.get("manifest"):
            raise HTTPException(422, "Expand the assembly before adding it.")
        if n.dimensionsMm and (a["locked"] or a["source"] in ("library", "assembly")):
            raise HTTPException(403, "This model has locked dimensions.")
        dimensions = n.dimensionsMm or a["dimensions"]
        if min(dimensions) < 0.01:
            raise HTTPException(422, "Dimensions must be at least 0.01 mm.")
        ref = a["id"] + "-" + str(a["version"])
        if ref not in binaries:
            if a.get("sourceFile") and "links" in a:
                data = get(path(key, a) + a["sourceFile"])
                digest = a["sourceDigest"]
                rigs.append(ref)
            else:
                data = interaction_file(key, a) if preview else None
                digest = a["proxyDigest"] if data else a["digest"]
                data = data or get(path(key, a) + "model.glb")
            if hashlib.sha256(data).hexdigest() != digest:
                raise HTTPException(409, "Asset integrity check failed.")
            binaries[ref] = data
        original = a["sourceDimensions"] if ref in rigs else a["dimensions"]
        if ref in rigs and n.dimensionsMm and not a["locked"]:
            native = a["dimensions"]
            scale = [x / y for x, y in zip(n.dimensionsMm, native)]
            if not max(scale) - min(scale) <= max(scale) * 1e-4:
                raise HTTPException(422, "Articulated URDF dimensions require uniform scale.")
        nodes.append(
            dict(
                id=n.id,
                asset=ref,
                position=n.positionMm,
                rotation=n.rotationDeg,
                joints=n.joints,
                parentId=n.parentId,
                linkId=n.linkId,
                scale=[x / y for x, y in zip(dimensions, original)],
            )
        )
    return binaries, dict(nodes=nodes, rigs=rigs)


def pinned_deleted(s, draft_id):
    if not draft_id:
        return set()
    a = visible_asset(s, draft_id)
    return {
        (n["assetId"], n["assetVersion"]) for n in a.get("manifest", {}).get("instances", [])
    }
