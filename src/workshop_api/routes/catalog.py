"""Catalog, upload, access and preview routes."""

import base64
import re
import uuid
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)

from ..assets import (
    asset,
    name_for,
    node,
    path,
    visible_asset,
)
from ..auth import DEMO, editor, identity
from ..library_categories import library_category
from ..library_taxonomy import (
    BUILTIN_CATEGORIES,
    category_choices,
    option_rows,
    registered,
    vendor_choices,
)
from ..render_client import worker
from ..scenes import metadata, resolve_scene
from ..schemas import DeleteAsset, Instance, Scene
from ..store import get, project, put, staging_objects
from ..uploads import display_name, read_upload
from ..vendor_metadata import VENDOR_PATTERN, library_vendor
from .library_taxonomy import library_admin_attested

router = APIRouter()


@router.post("/api/upload")
def upload(
    file: UploadFile,
    name: str = Form(),
    revision: int = Form(),
    kind: Literal["single", "assembly"] | None = Form(default=None),
    key=Depends(editor),
):
    extension, data = read_upload(file)
    source = "upload" if extension == "glb" else "urdf"
    name = display_name(name)
    if kind is not None:
        body = re.sub(r"^(?:single|assembly)-", "", name, flags=re.IGNORECASE).strip()
        if not body:
            raise HTTPException(422, "Enter a valid model name.")
        name = kind.upper() + "-" + body
    with project(key) as state:
        if state["revision"] != revision:
            raise HTTPException(409, "The project has changed. Refresh before saving.")
    name = name_for(state, name)
    previous_count = len(state["assets"])
    with staging_objects() as staged:
        candidate = (
            _import_assembly(key, state, name, data, source)
            if kind == "assembly"
            else asset(key, state, name, data, source)
        )
        with project(key, revision) as latest:
            latest["assets"].extend(state["assets"][previous_count:])
            # Leave immutable objects intact if the transaction's outcome is uncertain.
            staged.clear()
        return {"id": candidate["id"], "revision": revision + 1}


def _import_assembly(key, state, name, data, source):
    """Create one editable, pinned instance without inventing mating constraints."""
    label = name.removeprefix("ASSEMBLY-")
    component = asset(key, {"assets": []}, label, data, source)
    component["componentOnly"] = True
    state["assets"].append(component)
    scene = Scene(
        schemaVersion=1,
        instances=[
            Instance(
                id=uuid.uuid4().hex,
                assetId=component["id"],
                assetVersion=component["version"],
                name=label,
            )
        ],
    )
    files, options = resolve_scene(key, state, scene)
    draft = asset(key, state, name, worker("export", files, **options), "assembly")
    draft["manifest"] = scene.model_dump(mode="json")
    return draft


@router.get("/api/preview/{id}/{view}")
def preview(
    id: str,
    view: Literal["iso", "front", "right", "left", "back", "top", "bottom"],
    v: int | None = Query(default=None, ge=1),
    who=Depends(identity),
):
    key, role = who
    with project(key) as s:
        a = visible_asset(s, id)
        if role == "judge" and (a["source"] != "assembly" or "manifest" in a):
            raise HTTPException(404)
        if v is not None and a["version"] != v:
            raise HTTPException(409, "The model has changed. Open the preview again.")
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
def access(request: Request, who=Depends(identity)):
    return {
        "role": who[1],
        "libraryAdmin": who[1] == "editor" and library_admin_attested(request),
    }


@router.get("/api/catalog")
def catalog(
    scope: Literal["single", "assembly", "library", "all", "published"],
    query: str = "",
    exclude: str = "",
    category: str | None = Query(default=None, max_length=64),
    page: int = 1,
    pageSize: int = Query(default=9),
    vendor: list[str] | None = Query(default=None),
    who=Depends(identity),
):
    key, role = who
    if role == "judge" and scope != "published":
        raise HTTPException(401)
    if page < 1:
        raise HTTPException(422)
    if pageSize not in (9, 18, 36):
        raise HTTPException(422, "Page size must be 9, 18, or 36.")
    if vendor and (
        scope != "library"
        or len(vendor) > 100
        or any(not re.fullmatch(VENDOR_PATTERN, token) for token in vendor)
    ):
        raise HTTPException(422, "Select valid Robot Library vendor identifiers.")
    selected_vendors = set(vendor or ())
    matching_name = query.strip().casefold()
    with project(key) as s:
        matches = []
        vendor_facets = {}
        categories = category_choices(s) if scope == "library" else BUILTIN_CATEGORIES
        vendors = vendor_choices(s) if scope == "library" else {}
        if category is not None and category not in categories:
            raise HTTPException(422, "Select a category defined for this project.")
        for a in reversed(s["assets"]):
            if a.get("deleted") or a.get("componentOnly"):
                continue
            if scope == "library":
                if a["source"] != "library":
                    continue
            assigned_category = (
                library_category(a, categories) if scope == "library" else a.get("category")
            )
            if (
                a["id"] == exclude
                or (category and assigned_category != category)
                or matching_name not in a["name"].casefold()
            ):
                continue
            if scope == "library":
                vendor_id, fallback = library_vendor(a)
                vendor_facets[vendor_id] = vendors.get(vendor_id, fallback)
                if selected_vendors and vendor_id not in selected_vendors:
                    continue
            if scope == "published":
                if a["source"] == "assembly" and "manifest" not in a:
                    matches.append(metadata(a))
                continue
            group = a["source"] if a["source"] in ("library", "assembly") else "single"
            if scope in (group, "all"):
                matches.append(
                    dict(id=a["id"], name=a["name"])
                    if scope == "all"
                    else metadata(a, categories, vendors)
                )
        response = dict(
            items=matches[(page - 1) * pageSize : page * pageSize],
            total=len(matches),
            page=page,
            pageSize=pageSize,
            revision=s["revision"],
            demo=DEMO and not s["assets"],
        )
        if scope == "library":
            response["categories"] = option_rows(categories, preserve_builtin_order=True)
            response["vendors"] = option_rows(vendors)
            response["vendorFacets"] = option_rows(vendor_facets)
        return response


@router.get("/api/catalog/{id}")
def describe(id: str, key=Depends(editor)):
    with project(key) as s:
        categories, vendors = registered(s, "category"), registered(s, "vendor")
        return metadata(visible_asset(s, id), categories, vendors)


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
