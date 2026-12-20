"""Compatibility routes for the original editor."""

import copy

from fastapi import APIRouter, Depends, HTTPException

from ..assets import asset, files, find, name_for, node, path, save_file, visible_asset
from ..auth import DEMO, editor, identity
from ..render_client import public_frame, worker
from ..scenes import archive, require_native_scale
from ..schemas import Edit, Frame
from ..store import get, project

router = APIRouter()


def public(s, role):
    assets = [
        {
            k: a[k]
            for k in (
                "id",
                "name",
                "dimensions",
                "version",
                "locked",
                "source",
                "calibrated",
            )
        }
        for a in s["assets"]
        if not a.get("deleted")
        and not a.get("componentOnly")
        and (role == "editor" or (a["source"] == "assembly" and "manifest" not in a))
    ]
    return dict(
        assets=assets,
        nodes=s["nodes"] if role == "editor" else [],
        revision=s["revision"],
        role=role,
        demo=DEMO,
        canUndo=bool(s["undo"]),
        canRedo=bool(s["redo"]),
    )


@router.get("/api/state")
def state(who=Depends(identity)):
    with project(who[0]) as s:
        return public(s, who[1])


@router.post("/api/edit")
def change(e: Edit, key=Depends(editor)):
    selected = ""
    with project(key, e.revision) as s:
        act = e.action
        nodes = s["nodes"]
        if act in ("add", "remove", "pose"):
            s["undo"] = (s["undo"] + [copy.deepcopy(nodes)])[-30:]
            s["redo"] = []
        if act == "demo":
            if not DEMO or s["assets"]:
                raise HTTPException(401)
            for code, name, x in [
                ("chamber", "Chamber A", -480),
                ("arm", "Robot A", 530),
            ]:
                a = asset(
                    key,
                    s,
                    name,
                    worker("demo", name=code),
                    "library" if code == "arm" else "sample",
                    True,
                )
                if code == "arm":
                    a["category"] = "arm"
                nodes.append(node(a, x))
        elif act == "add":
            if len(nodes) >= 24:
                raise HTTPException(422, "A scene can contain up to 24 instances.")
            n = node(visible_asset(s, e.id))
            nodes.append(n)
            selected = n["id"]
        elif act == "remove":
            nodes.remove(find(nodes, e.id))
        elif act == "pose":
            find(nodes, e.id).update(position=e.position, rotation=e.rotation)
            selected = e.id
        elif act in ("undo", "redo"):
            if not s[act]:
                raise HTTPException(409, "No history is available.")
            s["redo" if act == "undo" else "undo"].append(nodes)
            s["nodes"] = s[act].pop()
        elif act == "rename":
            target = visible_asset(s, e.id)
            if target.get("libraryStorage") is not None:
                raise HTTPException(403, "Standard library models cannot be renamed.")
            target["name"] = name_for(s, e.name, e.id)
        elif act == "resize":
            a = visible_asset(s, e.id)
            if a["locked"]:
                raise HTTPException(
                    403, "Library assets and assembly snapshots have locked dimensions."
                )
            if min(e.dimensions) < 0.01:
                raise HTTPException(422, "Dimensions must be positive.")
            require_native_scale(a, e.dimensions)
            data = get(path(key, a) + "model.glb")
            result = worker("resize", {"asset": data}, dimensions=e.dimensions)
            archive(key, s, a)
            save_file(key, a, result)
            a.update(calibrated=True, version=a["version"] + 1)
        elif act == "submit":
            if not nodes:
                raise HTTPException(422, "Add a model first.")
            name = name_for(s, e.name)
            data = worker("export", files(key, s), nodes=nodes)
            a = asset(
                key,
                s,
                name,
                data,
                "assembly",
                all(find(s["assets"], n["asset"])["calibrated"] for n in nodes),
            )
            a["snapshot"] = [
                dict(n, version=find(s["assets"], n["asset"])["version"]) for n in nodes
            ]
    return {"selected": selected, "revision": e.revision + 1}


@router.post("/api/frame")
def frame(f: Frame, key=Depends(editor)):
    with project(key) as s:
        if f.revision != s["revision"]:
            raise HTTPException(409, "The frame is outdated. Refresh the view.")
    if not s["nodes"]:
        raise HTTPException(422, "The scene is empty.")
    if f.selected:
        find(s["nodes"], f.selected)
    options = f.model_dump(exclude={"previewRotation", "interactive"})
    if f.previewRotation is not None:
        if not f.selected or f.points:
            raise HTTPException(422, "Select one instance to preview rotation.")
        # Mutate only the in-memory read snapshot, never the saved project.
        find(s["nodes"], f.selected)["rotation"] = f.previewRotation
        options["selected"] = ""  # A single composited image suffices while dragging.
    preview = (f.interactive or f.previewRotation is not None) and not f.points
    result = public_frame(
        worker("frame", files(key, s, preview=preview), nodes=s["nodes"], **options)
    )
    if "distance" in result:
        result["calibrated"] = all(
            find(s["assets"], n["asset"])["calibrated"] for n in s["nodes"]
        )
    return result
