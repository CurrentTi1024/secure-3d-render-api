"""Configurable private inference adapter. Identifiers are scoped to a project."""

import base64
import hashlib
import hmac
import io
import json
import os
import re
import uuid
from typing import Literal

import httpx
from fastapi import Depends, HTTPException
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Point(Input):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    positive: bool


class Segment(Input):
    frame: str = Field(max_length=8_000_000)
    points: list[Point] = Field(min_length=1, max_length=64)


class Generate(Input):
    name: str
    kind: Literal["image", "text"]
    mask: str = Field(default="", max_length=256)
    prompt: str = Field(default="", max_length=4000)


def install(app, editor, project, asset, name_for):
    url = os.getenv("AI_URL", "").rstrip("/")
    token = os.getenv("AI_TOKEN", "")

    def call(path, key, payload=None, binary=False):
        if not url or not token:
            raise HTTPException(503, "尚未配置内部生成服务")
        try:
            with httpx.stream(
                "GET" if payload is None else "POST",
                url + path,
                json=payload,
                headers={"Authorization": "Bearer " + token, "X-Project": key},
                trust_env=False,
                timeout=45,
            ) as r:
                r.raise_for_status()
                data = bytearray()
                for chunk in r.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 32 * 1024**2:
                        raise ValueError
            return bytes(data) if binary else json.loads(data)
        except Exception:
            raise HTTPException(502, "生成服务响应异常") from None

    def safe(x):
        if not isinstance(x, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,96}", x):
            raise HTTPException(502, "服务标识无效")
        return x

    def sign(k, x):
        return hmac.new(
            token.encode(), (k + "|" + x).encode(), hashlib.sha256
        ).hexdigest()

    @app.post("/api/segment")
    def segment(body: Segment, key=Depends(editor)):
        try:
            data = base64.b64decode(body.frame, validate=True)
            with Image.open(io.BytesIO(data), formats=["JPEG"]) as im:
                if max(im.size) > 2048:
                    raise ValueError
                shape = im.size
                im.verify()
        except Exception:
            raise HTTPException(422, "关键帧格式无效") from None
        reply = call("/segment", key, body.model_dump())
        identifier = safe(reply.get("maskId"))
        try:
            with Image.open(
                io.BytesIO(base64.b64decode(reply["maskPng"], validate=True)),
                formats=["PNG"],
            ) as mask:
                if mask.size != shape:
                    raise ValueError
                out = io.BytesIO()
                overlay = Image.new("RGBA", shape, (0, 170, 255, 0))
                overlay.putalpha(
                    mask.convert("L").point(lambda n: 112 if n >= 128 else 0)
                )
                overlay.save(out, format="PNG")
        except Exception:
            raise HTTPException(502, "掩膜与原帧不匹配") from None
        return {
            "mask": identifier + "." + sign(key, identifier),
            "preview": base64.b64encode(out.getvalue()).decode(),
        }

    @app.post("/api/generate", status_code=202)
    def generate(body: Generate, key=Depends(editor)):
        with project(key) as s:
            name = name_for(s, body.name)
            if any(
                j["name"].casefold() == name.casefold() and j["status"] == "pending"
                for j in s.get("jobs", {}).values()
            ):
                raise HTTPException(409, "已有同名任务")
            rev = s["revision"]
        if body.kind == "image":
            mid, _, sig = body.mask.partition(".")
            if not sig.isascii() or not hmac.compare_digest(sig, sign(key, mid)):
                raise HTTPException(403, "请重新分割")
            payload = {"maskId": safe(mid)}
        else:
            if not body.prompt.strip():
                raise HTTPException(422, "请输入描述")
            payload = {"prompt": body.prompt}
        job = uuid.uuid4().hex
        with project(key, rev) as s:
            remote = safe(
                call(
                    "/reconstruct" if body.kind == "image" else "/generate",
                    key,
                    {**payload, "requestId": job},
                ).get("jobId")
            )
            s.setdefault("jobs", {})[job] = dict(
                name=name, remote=remote, status="pending", kind=body.kind
            )
        return {"id": job}

    @app.get("/api/jobs")
    def jobs(key=Depends(editor)):
        with project(key) as s:
            return [
                {"id": id, "name": j["name"], "status": j["status"]}
                for id, j in s.get("jobs", {}).items()
            ]

    @app.post("/api/jobs/{job}/sync")
    def sync(job: str, key=Depends(editor)):
        with project(key) as s:
            j = s.get("jobs", {}).get(job)
            if j is None:
                raise HTTPException(404)
            if j["status"] != "pending":
                return {"status": j["status"]}
            rev = s["revision"]
        path = "/jobs/" + safe(j["remote"])
        status = call(path, key).get("status")
        if status in ("queued", "running"):
            return {"status": "pending"}
        if status not in ("succeeded", "failed"):
            raise HTTPException(502)
        data = (
            call(path + "/model", key, binary=True) if status == "succeeded" else None
        )
        with project(key, rev) as s:
            if data is not None:
                a = asset(key, s, j["name"], data, j["kind"])
                s["jobs"][job]["asset"] = a["id"]
            s["jobs"][job]["status"] = status
        return {"status": status}
