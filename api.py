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
from generation import install
from pydantic import BaseModel, ConfigDict, Field
from store import get, project, put

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
DEMO = os.getenv("LOCAL_DEMO") == "1"
TOKEN = os.environ["WORKER_TOKEN"]
URL = os.getenv("RENDER_URL", "http://127.0.0.1:8921")
if not DEMO and len(os.getenv("GATEWAY_TOKEN", "")) < 24:
    raise RuntimeError("Require trusted ingress")
client = httpx.Client(timeout=45, trust_env=False, headers={"Authorization": "Bearer " + TOKEN})
MAX = 32 * 1024**2


@app.middleware("http")
async def no_store(req: Request, call_next):
    if int(req.headers.get("content-length", 0)) > MAX + 65536:
        return JSONResponse({"detail": "文件过大"}, 413)
    if req.method != "GET" and (
        req.headers.get("sec-fetch-site", "same-origin") not in ("none", "same-origin")
        or req.headers.get("x-workshop") != "1"
    ):
        return JSONResponse({"detail": "请求来源无效"}, 403)
    res = await call_next(req)
    res.headers["Cache-Control"] = "private, no-store"
    res.headers["X-Content-Type-Options"] = "nosniff"
    return res


@app.exception_handler(RequestValidationError)
async def invalid(req, exc):
    return JSONResponse({"detail": "参数超出范围或格式错误"}, 422)


def identity(req: Request):
    if DEMO:
        if req.client.host not in ("127.0.0.1", "::1", "testclient"):
            raise HTTPException(403)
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
        raise HTTPException(403)
    return key, role


def editor(who=Depends(identity)):
    if who[1] != "editor":
        raise HTTPException(403)
    return who[0]


def worker(op, files=None, **opts):
    try:
        if files:
            if sum(map(len, files.values())) > 64 * 1024**2:
                raise HTTPException(413, "场景超过 64 MiB")
            r = client.post(
                URL + "/internal/" + op,
                data={"options": json.dumps(opts)},
                files={k: ("part.glb", v) for k, v in files.items()},
            )
        else:
            r = client.post(URL + "/internal/" + op, json=opts)
    except httpx.HTTPError:
        raise HTTPException(503, "渲染服务暂不可用")
    if not r.is_success:
        if b"No surface" in r.content:
            raise HTTPException(422, "未点中表面，请重试")
        raise HTTPException(
            422 if r.status_code == 422 else 503,
            "模型或场景不受支持" if r.status_code == 422 else "渲染服务暂不可用",
        )
    return r.content if op in ("resize", "export", "demo", "urdf") else r.json()


def find(items, id):
    for item in items:
        if item["id"] == id:
            return item
    raise HTTPException(404, "对象不存在")


def path(key, a):
    folder = "assemblies" if a["source"] == "assembly" else "assets"
    return key.rsplit("/", 1)[0] + "/" + folder + "/" + a["id"] + "/"


def name_for(s, value, skip=""):
    name = unicodedata.normalize("NFKC", value).strip()
    if not 1 <= len(name) <= 64 or re.search(r'[\\/<>:*?"|\x00-\x1f]', name):
        raise HTTPException(422, "请输入有效的模型名称")
    if any(a["name"].casefold() == name.casefold() and a["id"] != skip for a in s["assets"]):
        raise HTTPException(409, "项目内名称重复")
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
    if source == "urdf" or (source == "text" and not data.startswith(b"glTF")):
        original = data
        data = worker("urdf", {"file": original})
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
                raise HTTPException(409, "资产发生变化，请重新加载")
        result[id] = data
        if sum(map(len, result.values())) > 64 * 1024**2:
            raise HTTPException(413, "场景过大")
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
        if role == "editor" or a["source"] == "assembly"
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
        raise HTTPException(415, "仅支持 GLB、URDF 或 URDF ZIP")
    data = file.file.read(MAX + 1)
    if len(data) > MAX:
        raise HTTPException(413)
    with project(key, revision) as s:
        source = "upload" if filename.endswith(".glb") else "urdf"
        if source == "urdf" and filename.endswith(".zip") != data.startswith(b"PK"):
            raise HTTPException(422, "URDF 文件格式不匹配")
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
                raise HTTPException(403)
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
                nodes.append(node(a, x))
        elif act == "add":
            if len(nodes) >= 24:
                raise HTTPException(422, "最多 24 个实例")
            n = node(find(s["assets"], e.id))
            nodes.append(n)
            selected = n["id"]
        elif act == "remove":
            nodes.remove(find(nodes, e.id))
        elif act == "pose":
            find(nodes, e.id).update(position=e.position, rotation=e.rotation)
            selected = e.id
        elif act in ("undo", "redo"):
            if not s[act]:
                raise HTTPException(409, "无历史记录")
            s["redo" if act == "undo" else "undo"].append(nodes)
            s["nodes"] = s[act].pop()
        elif act == "rename":
            find(s["assets"], e.id)["name"] = name_for(s, e.name, e.id)
        elif act == "resize":
            a = find(s["assets"], e.id)
            if a["locked"]:
                raise HTTPException(403, "标准件与组合快照尺寸锁定")
            if min(e.dimensions) < 0.01:
                raise HTTPException(422, "尺寸必须为正数")
            data = get(path(key, a) + "model.glb")
            result = worker("resize", {"asset": data}, dimensions=e.dimensions)
            save_file(key, a, result)
            a.update(calibrated=True, version=a["version"] + 1)
        elif act == "submit":
            if not nodes:
                raise HTTPException(422, "请先添加模型")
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
    view: Literal["iso", "front", "right", "left", "back", "top", "orbit"] = "iso"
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
            raise HTTPException(409, "画面过期，请刷新")
        if not s["nodes"]:
            raise HTTPException(422, "空场景")
        if f.selected:
            find(s["nodes"], f.selected)
        options = f.model_dump(exclude={"previewRotation", "interactive"})
        if f.previewRotation is not None:
            if not f.selected or f.points:
                raise HTTPException(422, "旋转预览需要单一选中实例")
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
    view: Literal["iso", "front", "right", "left", "back", "top"],
    who=Depends(identity),
):
    key, role = who
    with project(key) as s:
        a = find(s["assets"], id)
        if role == "judge" and a["source"] != "assembly":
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


install(app, editor, project, asset, name_for)
