"""Only public boundary for the editor. Internal worker never receives browser URLs."""

import base64
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import unicodedata
import uuid
from typing import Annotated, Literal

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as RoutingError
from http import HTTPStatus
from generation import install
from pydantic import BaseModel, ConfigDict, Field
from store import get, project, put, staging_objects

class Success(JSONResponse):
    def render(self, content):
        return super().render({"code": 0, "message": "Success", "data": content})


def failure(code, message, *, status=200, headers=None):
    return JSONResponse({"code": code, "message": message, "data": None},
                        status_code=status, headers=headers)


def create_app():
    public = FastAPI(docs_url=None, redoc_url=None, openapi_url=None,
                     default_response_class=Success)

    @public.exception_handler(RequestValidationError)
    async def invalid(req, exc):
        return failure(422, "Invalid request parameters. Check the format and value ranges.")

    @public.exception_handler(HTTPException)
    async def business(req, exc):
        # Explicit application failures. Authentication is a transport-level exception.
        status = 401 if exc.status_code == 401 else 200
        return failure(exc.status_code, exc.detail or HTTPStatus(exc.status_code).phrase,
                       status=status, headers=exc.headers)

    @public.exception_handler(RoutingError)
    async def routing(req, exc):
        return failure(exc.status_code, exc.detail, status=exc.status_code, headers=exc.headers)

    return public


app = create_app()
DEMO = os.getenv("LOCAL_DEMO") == "1"
TOKEN = os.environ["WORKER_TOKEN"]
URL = os.getenv("RENDER_URL", "http://127.0.0.1:8921")
if not DEMO and len(os.getenv("GATEWAY_TOKEN", "")) < 24:
    raise RuntimeError("Require trusted ingress")
client = httpx.Client(timeout=45, trust_env=False, headers={"Authorization": "Bearer " + TOKEN})
MAX = 32 * 1024**2


@app.middleware("http")
async def no_store(req: Request, call_next):
    size = req.headers.get("content-length", "0")
    if not size.isascii() or not size.isdecimal() or len(size) > 18:
        res = failure(400, "Invalid content length.")
    elif int(size) > MAX + 65536:
        res = failure(413, "The file exceeds the 32 MiB upload limit.")
    elif req.method != "GET" and (
        req.headers.get("sec-fetch-site", "same-origin") not in ("none", "same-origin")
        or req.headers.get("x-workshop") != "1"
    ):
        res = failure(401, "Unauthorized request origin.", status=401)
    else:
        res = await call_next(req)
    res.headers["Cache-Control"] = "private, no-store"
    res.headers["X-Content-Type-Options"] = "nosniff"
    return res


def identity(req: Request):
    if DEMO:
        if req.client.host not in ("127.0.0.1", "::1", "testclient"):
            raise HTTPException(401)
        return ("2027/demo/local", "editor")
    if not secrets.compare_digest(
        req.headers.get("x-gateway-token", ""), os.environ["GATEWAY_TOKEN"]
    ):
        raise HTTPException(401)
    key = req.headers.get("x-workshop-project", "")
    role = req.headers.get("x-workshop-role", "")
    if not re.fullmatch(
        r"[0-9]{4}/[a-zA-Z0-9_-]{1,64}/[a-zA-Z0-9_-]{1,64}", key
    ) or role not in ("editor", "judge"):
        raise HTTPException(401)
    return key, role


def editor(who=Depends(identity)):
    if who[1] != "editor":
        raise HTTPException(401)
    return who[0]


def worker(op, files=None, **opts):
    try:
        if files:
            if sum(map(len, files.values())) > 64 * 1024**2:
                raise HTTPException(413, "The scene exceeds 64 MiB.")
            r = client.post(
                URL + "/internal/" + op,
                data={"options": json.dumps(opts)},
                files={k: ("part.glb", v) for k, v in files.items()},
            )
        else:
            r = client.post(URL + "/internal/" + op, json=opts)
    except httpx.HTTPError:
        raise HTTPException(503, "The rendering service is temporarily unavailable.")
    if not r.is_success:
        if r.status_code==422 and "URDF · " in r.text:
            raise HTTPException(422,r.json()["detail"])
        if b"No surface" in r.content:
            raise HTTPException(422, "No surface selected. Try again.")
        raise HTTPException(
            422 if r.status_code == 422 else 503,
            "Unsupported model or scene." if r.status_code == 422 else "The rendering service is temporarily unavailable.",
        )
    return r.content if op in ("resize", "export", "demo", "urdf") else r.json()


def find(items, id):
    for item in items:
        if item["id"] == id:
            return item
    raise HTTPException(404, "Object not found in this project.")


def visible_asset(s, id):
    a = find(s["assets"], id)
    if a.get("deleted"):
        raise HTTPException(404, "Object not found in this project.")
    return a


def path(key, a):
    folder = "assemblies" if a["source"] == "assembly" else "assets"
    return key.rsplit("/", 1)[0] + "/" + folder + "/" + a.get("objectId", a["id"]) + "/"


def name_for(s, value, skip=""):
    name = unicodedata.normalize("NFKC", value).strip()
    if not 1 <= len(name) <= 64 or re.search(r'[\\/<>:*?"|\x00-\x1f]', name):
        raise HTTPException(422, "Enter a valid model name.")
    if any(a["name"].casefold() == name.casefold() and a["id"] != skip and not a.get("deleted") for a in s["assets"]):
        raise HTTPException(409, "This name is already in use in the project.")
    return name


def asset(key, s, name, data, source, calibrated=False):
    a = dict(
        id=uuid.uuid4().hex,
        name=name_for(s, name),
        source=source,
        locked=source in ("library", "assembly"),
        calibrated=calibrated,
        version=1,
    )
    if source == "image" and not data.startswith(b"glTF"):
        raise HTTPException(422, "Image or video reconstruction must return a GLB file.")
    if source == "urdf" or (
        source in ("text", "library") and not data.startswith(b"glTF")
    ):
        original = data
        data = worker("urdf", {"file": original})
        a.update(worker("rig", {"file": original}))
        zipped = original.startswith(b"PK")
        suffix, mime = ("zip", "application/zip") if zipped else ("urdf", "application/xml")
        a["sourceFile"] = "source." + suffix
        a["sourceDigest"] = hashlib.sha256(original).hexdigest()
        save_file(key, a, data)
        a["sourceDimensions"] = a["dimensions"].copy()
        put(path(key, a) + a["sourceFile"], original, mime)
    else:
        save_file(key, a, data)
    s["assets"].append(a)
    return a


def save_file(key, a, data):
    info = worker("inspect", {"asset": data}, interactionProxy=True)
    a["dimensions"] = info["dimensions"]
    a.pop("proxyDigest", None)
    if info.get("proxy"):
        try:
            proxy = base64.b64decode(info["proxy"], validate=True)
            if proxy.startswith(b"glTF") and len(proxy) < len(data):
                put(path(key, a) + "interaction.glb", proxy)
                a["proxyDigest"] = hashlib.sha256(proxy).hexdigest()
        except Exception:
            logging.getLogger(__name__).exception("Optional interaction GLB not saved")
    a["digest"] = hashlib.sha256(data).hexdigest()
    put(path(key, a) + "model.glb", data)


def interaction_file(key, a):
    if a.get("proxyDigest"):
        try:
            data = get(path(key, a) + "interaction.glb")
            if hashlib.sha256(data).hexdigest() == a["proxyDigest"]:
                return data
        except Exception:
            logging.getLogger(__name__).warning("Interaction GLB unavailable")
    return None


def files(key, s, preview=False):
    result = {}
    for id in dict.fromkeys(n["asset"] for n in s["nodes"]):
        a = find(s["assets"], id)
        data = interaction_file(key, a) if preview else None
        if data is None:
            data = get(path(key, a) + "model.glb")
            if hashlib.sha256(data).hexdigest() != a["digest"]:
                raise HTTPException(409, "The asset has changed. Reload it.")
        result[id] = data
        if sum(map(len, result.values())) > 64 * 1024**2:
            raise HTTPException(413, "The scene is too large.")
    return result


def node(a, x=0):
    return dict(id=uuid.uuid4().hex, asset=a["id"], position=[x, 0, 0], rotation=[0, 0, 0])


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
        if not a.get("deleted") and (role == "editor" or (a["source"] == "assembly" and "manifest" not in a))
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


@app.get("/api/state")
def state(who=Depends(identity)):
    with project(who[0]) as s:
        return public(s, who[1])


@app.post("/api/upload")
def upload(file: UploadFile, name: str = Form(), revision: int = Form(), key=Depends(editor)):
    filename = (file.filename or "").lower()
    if not filename.endswith((".glb", ".urdf", ".zip")):
        raise HTTPException(415, "Upload a GLB, a standalone URDF, or a ZIP containing the URDF and its dependencies.")
    data = file.file.read(MAX + 1)
    if len(data) > MAX:
        raise HTTPException(413)
    with project(key, revision) as s:
        source = "upload" if filename.endswith(".glb") else "urdf"
        if source == "urdf" and filename.endswith(".zip") != data.startswith(b"PK"):
            raise HTTPException(422, "The URDF content does not match its file extension.")
        return {"id": asset(key, s, name, data, source)["id"]}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Number = Annotated[float, Field(ge=-100000, le=100000)]
Vec = tuple[Number, Number, Number]
Unit = Annotated[float, Field(ge=0, le=1)]


class Edit(Strict):
    revision: int
    action: Literal[
        "demo", "add", "remove", "pose", "resize", "rename", "undo", "redo", "submit"
    ]
    id: str = ""
    name: str = ""
    position: Vec = (0, 0, 0)
    rotation: Vec = (0, 0, 0)
    dimensions: Vec = (0, 0, 0)


@app.post("/api/edit")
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
            visible_asset(s, e.id)["name"] = name_for(s, e.name, e.id)
        elif act == "resize":
            a = visible_asset(s, e.id)
            if a["locked"]:
                raise HTTPException(403, "Library assets and assembly snapshots have locked dimensions.")
            if min(e.dimensions) < 0.01:
                raise HTTPException(422, "Dimensions must be positive.")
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


class Frame(Strict):
    revision: int
    view: Literal["iso", "front", "right", "left", "back", "top", "bottom", "orbit"] = "iso"
    azimuth: float = Field(default=0, ge=-360, le=360)
    elevation: float = Field(default=0, ge=-89.99, le=89.99)
    span: float = Field(default=0, ge=0, le=1000000)
    center: Vec = (0, 0, 0)
    selected: str = Field(default="", max_length=32)
    interactive: bool = False
    previewRotation: Vec | None = None
    points: list[tuple[Unit, Unit]] = Field(default_factory=list, max_length=2)


@app.post("/api/frame")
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
    result = worker("frame", files(key, s, preview=preview), nodes=s["nodes"], **options)
    if "distance" in result:
        result["calibrated"] = all(
            find(s["assets"], n["asset"])["calibrated"] for n in s["nodes"]
        )
    return result


@app.get("/api/preview/{id}/{view}")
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


install(app, editor, project, asset, name_for, worker, path, node)


class Instance(Strict):
    id: str = Field(pattern="^[a-zA-Z0-9-]{1,32}$")
    assetId: str
    assetVersion: int = Field(ge=1)
    name: str = Field(default="", max_length=64)
    positionMm: Vec = (0, 0, 0)
    rotationDeg: Vec = (0, 0, 0)
    dimensionsMm: Vec | None = None
    parentId: str = ""
    linkId: str = ""
    joints: dict[str, Number] = Field(default_factory=dict, max_length=256)


class Scene(Strict):
    schemaVersion: Literal[1]
    instances: list[Instance] = Field(min_length=1, max_length=24)


class DraftFrame(Frame):
    draftId: str = ""
    scene: Scene
    frameSeq: int = Field(ge=0)


class Save(Strict):
    expectedRevision: int
    requestId: str = Field(pattern="^[a-zA-Z0-9-]{1,64}$")
    kind: Literal["single", "assembly", "publish"]
    id: str = ""
    name: str = ""
    scene: Scene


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


@app.get("/api/access")
def access(who=Depends(identity)):
    return {"role": who[1]}


@app.get("/api/catalog")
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
    with project(key) as s:
        matches = []
        for a in reversed(s["assets"]):
            if a.get("deleted") or category and a.get("category") != category:
                continue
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


def versioned(s, n):
    current = find(s["assets"], n.assetId)
    if current["version"] == n.assetVersion:
        return current
    old = s.get("history", {}).get(n.assetId, {}).get(str(n.assetVersion))
    if not old:
        raise HTTPException(409, "The referenced asset version is unavailable.")
    return old


@app.get("/api/catalog/{id}")
def describe(id: str, key=Depends(editor)):
    with project(key) as s:
        return metadata(visible_asset(s, id))


class DeleteAsset(Strict):
    expectedRevision: int = Field(ge=0)
    requestId: str = Field(pattern="^[a-zA-Z0-9-]{1,64}$")


@app.post("/api/catalog/{id}/delete")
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
        deletions[body.requestId] = dict(id=id, expectedRevision=body.expectedRevision,
                                         revision=s["revision"])
        return {"id": id, "revision": s["revision"]}


@app.get("/api/drafts/{id}")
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


def pinned_deleted(s, draft_id):
    if not draft_id:
        return set()
    a = visible_asset(s, draft_id)
    return {(n["assetId"], n["assetVersion"]) for n in a.get("manifest", {}).get("instances", [])}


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


@app.post("/api/drafts/frame")
def draft_frame(body: DraftFrame, key=Depends(editor)):
    with project(key) as s:
        if s["revision"] != body.revision:
            raise HTTPException(409, "The project has changed. Your edits are still available locally.")
    allowed = pinned_deleted(s, body.draftId)
    data, opts = resolve_scene(key, s, body.scene, body.interactive and not body.points,
                               allowed_deleted=allowed)
    camera = body.model_dump(
        exclude={"scene", "interactive", "previewRotation", "frameSeq", "draftId"}
    )
    result = worker("frame", data, **opts, **camera)
    result["frameSeq"] = body.frameSeq
    result["calibrated"] = all(
        n.dimensionsMm or versioned(s, n)["calibrated"] for n in body.scene.instances
    )
    return result


class _ReplayedSave(Exception):
    def __init__(self, response):
        self.response = response


@app.post("/api/drafts/save")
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
                    raise HTTPException(422, "Only dimension calibration is allowed for a single model.")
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
                data, options = resolve_scene(key, s, body.scene, allowed_deleted=pinned_deleted(s, body.id))
                model = worker("export", data, **options)
                calibrated = all(
                    n.dimensionsMm or versioned(s, n)["calibrated"] for n in body.scene.instances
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


@app.get("/api/thumb/{id}")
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
