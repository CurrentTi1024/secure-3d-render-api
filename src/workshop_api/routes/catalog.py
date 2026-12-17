"""Catalog, upload, access and preview routes."""

import base64
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Response,
    UploadFile,
)

from ..assets import asset, node, path, visible_asset
from ..auth import DEMO, editor, identity
from ..render_client import worker
from ..scenes import metadata, resolve_scene
from ..schemas import MAX_UPLOAD_BYTES, DeleteAsset, Instance, Scene
from ..store import get, project, put, staging_objects

router = APIRouter()


@router.post("/api/upload")
def upload(file: UploadFile, name: str = Form(), revision: int = Form(), key=Depends(editor)):
    filename = (file.filename or "").lower()
    if not filename.endswith((".glb", ".urdf", ".zip")):
        raise HTTPException(
            415,
            "Upload a GLB, a standalone URDF, or a ZIP containing the URDF and its dependencies.",
        )
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413)
    source = "upload" if filename.endswith(".glb") else "urdf"
    if source == "urdf" and filename.endswith(".zip") != data.startswith(b"PK"):
        raise HTTPException(422, "The URDF content does not match its file extension.")
    with project(key) as state:
        if state["revision"] != revision:
            raise HTTPException(409, "The project has changed. Refresh before saving.")
    with staging_objects() as staged:
        candidate = asset(key, state, name, data, source)
        with project(key, revision) as latest:
            latest["assets"].append(candidate)
            staged.clear()
        return {"id": candidate["id"]}


@router.get("/api/preview/{id}/{view}")
def preview(
    id: str,
    view: Literal["iso", "front", "right", "left", "back", "top", "bottom"],
    who=Depends(identity),
):
    key, role = who
    with project(key) as s:
        a = visible_asset(s, id)
        if role == "judge" and (a["source"] != "assembly" or "manifest" in a):
            raise HTTPException(404)
    return Response(asset_image(key, a, view), media_type="image/png")


def asset_image(key, a, view):
    prefix = path(key, a)
    cache = prefix + "previews/" + str(a["version"]) + "-" + view + ".png"
    try:
        image = get(cache)
    except Exception as exc:
        if not isinstance(exc, FileNotFoundError) and getattr(exc, "code", "") != "NoSuchKey":
            raise
        if a.get("jointPreset"):
            scene = Scene(
                schemaVersion=1,
                instances=[
                    Instance(
                        id=a["id"],
                        assetId=a["id"],
                        assetVersion=a["version"],
                        joints=a["jointPreset"],
                    )
                ],
            )
            files, options = resolve_scene(key, {"assets": [a]}, scene)
            result = worker("frame", files, **options, view=view)
        else:
            result = worker(
                "frame", {a["id"]: get(prefix + "model.glb")}, nodes=[node(a)], view=view
            )
        image = base64.b64decode(result["image"])
        put(cache, image, "image/png")
    return image


@router.get("/api/access")
def access(who=Depends(identity)):
    return {"role": who[1]}


@router.get("/api/catalog")
def catalog(
    scope: Literal["single", "assembly", "library", "all", "published"],
    query: str = "",
    exclude: str = "",
    category: Literal["arm", "gripper", "part"] | None = None,
    page: int = 1,
    who=Depends(identity),
):
    key, role = who
    if role == "judge" and scope != "published":
        raise HTTPException(401)
    if page < 1:
        raise HTTPException(422)
    matching_name = query.strip().casefold()
    with project(key) as s:
        matches = []
        for a in reversed(s["assets"]):
            if (
                a.get("deleted")
                or a["id"] == exclude
                or (category and a.get("category") != category)
                or matching_name not in a["name"].casefold()
            ):
                continue
            if scope == "published":
                if a["source"] == "assembly" and "manifest" not in a:
                    matches.append(metadata(a))
                continue
            group = a["source"] if a["source"] in ("library", "assembly") else "single"
            if scope in (group, "all"):
                matches.append(
                    dict(id=a["id"], name=a["name"]) if scope == "all" else metadata(a)
                )
        return dict(
            items=matches[(page - 1) * 9 : page * 9],
            total=len(matches),
            page=page,
            pageSize=9,
            revision=s["revision"],
            demo=DEMO and not s["assets"],
        )


@router.get("/api/catalog/{id}")
def describe(id: str, key=Depends(editor)):
    with project(key) as s:
        return metadata(visible_asset(s, id))


@router.get("/api/thumb/{id}")
def thumbnail(id: str, v: int, who=Depends(identity)):
    import io

    from PIL import Image

    key, role = who
    with project(key) as s:
        a = visible_asset(s, id)
        if role == "judge" and (a["source"] != "assembly" or "manifest" in a):
            raise HTTPException(404)
        if a["version"] != v:
            raise HTTPException(409)
        cache = path(key, a) + f"previews/{v}-thumb.png"
    try:
        data = get(cache)
    except Exception as exc:
        if not isinstance(exc, FileNotFoundError) and getattr(exc, "code", "") != "NoSuchKey":
            raise
        image = asset_image(key, a, "iso")
        with Image.open(io.BytesIO(image)) as source:
            source.thumbnail((320, 224))
            out = io.BytesIO()
            source.save(out, "PNG")
            data = out.getvalue()
        put(cache, data, "image/png")
    return Response(data, media_type="image/png")


@router.post("/api/catalog/{id}/delete")
def delete_asset(id: str, body: DeleteAsset, key=Depends(editor)):
    with project(key, generation_only=True) as s:
        deletions = s.setdefault("catalogDeletes", {})
        previous = deletions.get(body.requestId)
        if previous:
            if previous["id"] != id or previous["expectedRevision"] != body.expectedRevision:
                raise HTTPException(409, "This request ID is already in use.")
            return {"id": id, "revision": previous["revision"]}
        a = visible_asset(s, id)
        if a["source"] == "library":
            raise HTTPException(403, "Standard library models cannot be deleted.")
        if s["revision"] != body.expectedRevision:
            raise HTTPException(409, "The project has changed. Refresh before saving.")
        a["deleted"] = True
        s["nodes"] = [n for n in s["nodes"] if n["asset"] != id]
        for history in ("undo", "redo"):
            s[history] = [[n for n in frame if n["asset"] != id] for frame in s[history]]
        s["revision"] += 1
        deletions[body.requestId] = dict(
            id=id, expectedRevision=body.expectedRevision, revision=s["revision"]
        )
        return {"id": id, "revision": s["revision"]}
