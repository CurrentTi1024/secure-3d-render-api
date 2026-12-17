"""Draft read, frame and save endpoints."""

import hashlib
import uuid

from fastapi import APIRouter, Depends, HTTPException

from ..assets import asset, path, save_file, visible_asset
from ..auth import editor
from ..render_client import public_frame, worker
from ..scenes import archive, metadata, pinned_deleted, resolve_scene, versioned
from ..schemas import DraftFrame, Instance, Save, Scene
from ..store import get, project, staging_objects

router = APIRouter()


@router.get("/api/drafts/{id}")
def draft(id: str, key=Depends(editor)):
    with project(key) as s:
        a = visible_asset(s, id)
        scene = (
            Scene.model_validate(a["manifest"])
            if "manifest" in a
            else Scene(
                schemaVersion=1,
                instances=[
                    Instance(
                        id=uuid.uuid4().hex,
                        assetId=id,
                        assetVersion=a["version"],
                        name=a["name"],
                    )
                ],
            )
        )
        return dict(
            scene=scene,
            revision=s["revision"],
            asset=metadata(a),
            sources=[metadata(versioned(s, n)) for n in scene.instances],
        )


@router.post("/api/drafts/frame")
def draft_frame(body: DraftFrame, key=Depends(editor)):
    with project(key) as s:
        if s["revision"] != body.revision:
            raise HTTPException(
                409, "The project has changed. Your edits are still available locally."
            )
    allowed = pinned_deleted(s, body.draftId)
    data, opts = resolve_scene(
        key, s, body.scene, body.interactive and not body.points, allowed_deleted=allowed
    )
    camera = body.model_dump(
        exclude={"scene", "interactive", "previewRotation", "frameSeq", "draftId"}
    )
    result = public_frame(worker("frame", data, **opts, **camera))
    result["frameSeq"] = body.frameSeq
    result["calibrated"] = all(
        n.dimensionsMm or versioned(s, n)["calibrated"] for n in body.scene.instances
    )
    return result


@router.post("/api/drafts/save")
def save(body: Save, key=Depends(editor)):
    signature = hashlib.sha256(body.model_dump_json().encode()).hexdigest()

    def replay(s):
        previous = s.get("requests", {}).get(body.requestId)
        if previous:
            if previous["signature"] != signature:
                raise HTTPException(409, "This request ID is already in use.")
            return previous["response"]

    with project(key) as s:
        previous = replay(s)
        if previous is not None:
            return previous
        if s["revision"] != body.expectedRevision:
            raise HTTPException(409, "The project has changed. Refresh before saving.")
    try:
        with staging_objects() as pending:
            target = visible_asset(s, body.id) if body.id else None
            scene = body.scene.model_dump(mode="json")
            if body.kind == "single":
                n = body.scene.instances[0]
                if (
                    not target
                    or len(body.scene.instances) != 1
                    or n.assetId != body.id
                    or n.assetVersion != target["version"]
                    or target["locked"]
                    or not n.dimensionsMm
                    or n.parentId
                    or n.linkId
                    or n.joints
                    or any(n.positionMm)
                    or any(n.rotationDeg)
                ):
                    raise HTTPException(
                        422, "Only dimension calibration is allowed for a single model."
                    )
                resolve_scene(key, s, body.scene)
                data = worker(
                    "resize",
                    {"asset": get(path(key, target) + "model.glb")},
                    dimensions=n.dimensionsMm,
                )
                archive(key, s, target)
                save_file(key, target, data)
                target.update(version=target["version"] + 1, calibrated=True)
            else:
                if target and "manifest" not in target:
                    raise HTTPException(403, "Only editable assemblies can be overwritten.")
                if body.kind == "publish" and (not target or scene != target["manifest"]):
                    raise HTTPException(409, "Save the assembly before submitting it.")
                data, options = resolve_scene(
                    key, s, body.scene, allowed_deleted=pinned_deleted(s, body.id)
                )
                model = worker("export", data, **options)
                calibrated = all(
                    n.dimensionsMm or versioned(s, n)["calibrated"]
                    for n in body.scene.instances
                )
                if body.kind == "publish" or not target:
                    target = asset(key, s, body.name, model, "assembly", calibrated)
                else:
                    archive(key, s, target)
                    save_file(key, target, model)
                    target.update(version=target["version"] + 1, calibrated=calibrated)
                target["manifest" if body.kind == "assembly" else "snapshot"] = scene
                if body.kind == "assembly":
                    s["assets"].remove(target)
                    s["assets"].append(target)
            response = dict(
                id=target["id"], version=target["version"], revision=body.expectedRevision + 1
            )
            with project(key, generation_only=True) as latest:
                previous = replay(latest)
                if previous is not None:
                    raise _ReplayedSave(previous)
                if latest["revision"] != body.expectedRevision:
                    raise HTTPException(409, "The project has changed. Refresh before saving.")
                latest["assets"] = s["assets"]
                latest["history"] = s.get("history", {})
                latest["revision"] += 1
                latest.setdefault("requests", {})[body.requestId] = dict(
                    signature=signature, response=response
                )
                pending.clear()  # Preserve published objects if the outcome of COMMIT is uncertain.
    except _ReplayedSave as duplicate:
        return duplicate.response
    return response


class _ReplayedSave(Exception):
    def __init__(self, response):
        self.response = response
