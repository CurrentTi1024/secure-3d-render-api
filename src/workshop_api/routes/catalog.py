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

from ..assets import asset, find, node, path
from ..auth import DEMO, editor, identity
from ..render_client import worker
from ..scenes import metadata
from ..schemas import MAX_UPLOAD_BYTES
from ..store import get, project, put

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
    with project(key, revision) as s:
        source = "upload" if filename.endswith(".glb") else "urdf"
        if source == "urdf" and filename.endswith(".zip") != data.startswith(b"PK"):
            raise HTTPException(422, "The URDF content does not match its file extension.")
        return {"id": asset(key, s, name, data, source)["id"]}


@router.get("/api/preview/{id}/{view}")
def preview(
    id: str,
    view: Literal["iso", "front", "right", "left", "back", "top"],
    who=Depends(identity),
):
    key, role = who
    with project(key) as s:
        a = find(s["assets"], id)
        if role == "judge" and (a["source"] != "assembly" or "manifest" in a):
            raise HTTPException(404)
        prefix = path(key, a)
        cache = prefix + "previews/" + str(a["version"]) + "-" + view + ".png"
        try:
            image = get(cache)
        except Exception as exc:
            if (
                not isinstance(exc, FileNotFoundError)
                and getattr(exc, "code", "") != "NoSuchKey"
            ):
                raise
            result = worker(
                "frame", {id: get(prefix + "model.glb")}, nodes=[node(a)], view=view
            )
            image = base64.b64decode(result["image"])
            put(cache, image, "image/png")
        return Response(image, media_type="image/png")


@router.get("/api/access")
def access(who=Depends(identity)):
    return {"role": who[1]}


@router.get("/api/catalog")
def catalog(
    scope: Literal["single", "assembly", "library", "all", "published"],
    query: str = "",
    exclude: str = "",
    page: int = 1,
    who=Depends(identity),
):
    key, role = who
    if role == "judge" and scope != "published":
        raise HTTPException(401)
    if page < 1:
        raise HTTPException(422)
    with project(key) as s:
        matches = []
        for a in reversed(s["assets"]):
            if scope == "published":
                if a["source"] == "assembly" and "manifest" not in a:
                    matches.append(metadata(a))
                continue
            if a["id"] == exclude:
                continue
            group = a["source"] if a["source"] in ("library", "assembly") else "single"
            if scope in (group, "all") and query.strip().casefold() in a["name"].casefold():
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
        return metadata(find(s["assets"], id))


@router.get("/api/thumb/{id}")
def thumbnail(id: str, v: int, who=Depends(identity)):
    import io

    from PIL import Image

    key, role = who
    with project(key) as s:
        a = find(s["assets"], id)
        if role == "judge" and (a["source"] != "assembly" or "manifest" in a):
            raise HTTPException(404)
        if a["version"] != v:
            raise HTTPException(409)
        cache = path(key, a) + f"previews/{v}-thumb.png"
        try:
            data = get(cache)
        except Exception as exc:
            if (
                not isinstance(exc, FileNotFoundError)
                and getattr(exc, "code", "") != "NoSuchKey"
            ):
                raise
            image = preview(id, "iso", who)
            with Image.open(io.BytesIO(image.body)) as source:
                source.thumbnail((320, 224))
                out = io.BytesIO()
                source.save(out, "PNG")
                data = out.getvalue()
            put(cache, data, "image/png")
        return Response(data, media_type="image/png")
