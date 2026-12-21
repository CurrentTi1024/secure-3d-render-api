"""Resolve versioned assets and immutable scene references."""

import copy
import hashlib
import uuid

from fastapi import HTTPException

from .assets import find, interaction_file, path, visible_asset
from .library_categories import library_category
from .store import get, put
from .vendor_metadata import library_vendor


def archive(key, state, item, *, relocate=True):
    state.setdefault("history", {}).setdefault(item["id"], {})[str(item["version"])] = (
        copy.deepcopy(item)
    )
    if not relocate:
        return
    previous = path(key, item)
    item["objectId"] = uuid.uuid4().hex
    if item.get("sourceFile"):
        filename = item["sourceFile"]
        put(path(key, item) + filename, get(previous + filename), "application/octet-stream")
    item.pop("proxyDigest", None)


def metadata(a, categories=None, vendors=None):
    out = {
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
    if a["source"] == "library":
        out["category"] = library_category(a, categories)
        ident, label = library_vendor(a)
        out["vendor"] = ident
        out["vendorName"] = (vendors or {}).get(ident, label)
        if a.get("referenceUrl"):
            out["referenceUrl"] = a["referenceUrl"]
    return out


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
    index = {n.id: n for n in scene.instances}
    if len(index) != len(scene.instances):
        raise HTTPException(422, "Duplicate instance ID.")
    for n in scene.instances:
        if bool(n.parentId) != bool(n.linkId):
            raise HTTPException(422, "An attachment needs a parent and a link.")
        trail, current = {n.id}, n
        while current.parentId:
            if current.parentId in trail:
                raise HTTPException(422, "Assembly attachments contain a cycle.")
            trail.add(current.parentId)
            current = index.get(current.parentId)
            if current is None:
                raise HTTPException(422, "Attachment parent is not in this scene.")
    total = 0
    for n in scene.instances:
        a = versioned(s, n)
        current = find(s["assets"], n.assetId)
        if current.get("deleted") and (n.id, n.assetId, n.assetVersion) not in allowed_deleted:
            raise HTTPException(404, "The referenced asset is unavailable for new instances.")
        if a.get("manifest"):
            raise HTTPException(422, "Expand the assembly before adding it.")
        if n.dimensionsMm and (a["locked"] or a["source"] in ("library", "assembly")):
            raise HTTPException(403, "This model has locked dimensions.")
        if n.dimensionsMm:
            require_native_scale(a, n.dimensionsMm)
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
            total += len(data)
            if total > 64 * 1024**2:
                raise HTTPException(413, "The scene exceeds 64 MiB.")
            binaries[ref] = data
        original = a["sourceDimensions"] if ref in rigs else a["dimensions"]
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
        (n["id"], n["assetId"], n["assetVersion"])
        for n in a.get("manifest", {}).get("instances", [])
    }


def require_native_scale(asset, dimensions):
    if asset.get("sourceFile") and "links" in asset:
        ratios = [x / y for x, y in zip(dimensions, asset["dimensions"], strict=True)]
        if max(ratios) - min(ratios) > max(ratios) * 1e-4:
            raise HTTPException(422, "Articulated URDF dimensions require uniform scale.")


def require_joint_preset(item, joints):
    if not joints:
        return
    if not (item.get("sourceFile") and "links" in item):
        raise HTTPException(422, "Only native URDF models support a joint preset.")
    controls = {control["name"]: control for control in item.get("controls", [])}
    for name, value in joints.items():
        control = controls.get(name)
        if not control or not control["lower"] <= value <= control["upper"]:
            raise HTTPException(422, "A joint is unknown or outside its allowed range.")
