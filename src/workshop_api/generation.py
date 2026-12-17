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
from fastapi import Depends, HTTPException, Response
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from .store import get, put, remove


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


class Decision(Input):
    action: Literal["save", "discard"]
    requestId: str = Field(min_length=1, max_length=64)
    expectedRevision: int
    name: str = ""


def install(app, editor, project, asset, name_for, worker, asset_path, node):
    url = os.getenv("AI_URL", "").rstrip("/")
    token = os.getenv("AI_TOKEN", "")

    def call(path, key, payload=None, binary=False):
        if not url or not token:
            raise HTTPException(503, "The generation service is not configured.")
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
            raise HTTPException(
                502, "The generation service returned an invalid response."
            ) from None

    def safe(x):
        if not isinstance(x, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,96}", x):
            raise HTTPException(502, "Invalid generation service identifier.")
        return x

    def sign(k, x):
        return hmac.new(token.encode(), (k + "|" + x).encode(), hashlib.sha256).hexdigest()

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
            raise HTTPException(422, "Invalid key frame.") from None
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
                overlay.putalpha(mask.convert("L").point(lambda n: 112 if n >= 128 else 0))
                overlay.save(out, format="PNG")
        except Exception:
            raise HTTPException(502, "The mask does not match the selected frame.") from None
        return {
            "mask": identifier + "." + sign(key, identifier),
            "preview": base64.b64encode(out.getvalue()).decode(),
        }

    @app.post("/api/generate")
    def generate(body: Generate, key=Depends(editor)):
        with project(key) as s:
            name = name_for(s, body.name)
            if any(
                j["name"].casefold() == name.casefold() and j["status"] == "pending"
                for j in s.get("jobs", {}).values()
            ):
                raise HTTPException(409, "A job with this name is already pending.")
            rev = s["revision"]
        if body.kind == "image":
            mid, _, sig = body.mask.partition(".")
            if not sig.isascii() or not hmac.compare_digest(sig, sign(key, mid)):
                raise HTTPException(403, "Segment the selected frame again.")
            payload = {"maskId": safe(mid)}
        else:
            if not body.prompt.strip():
                raise HTTPException(422, "Enter a description.")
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
                name=name, remote=remote, status="pending", kind=body.kind, payload=payload
            )
        return {"id": job}

    @app.get("/api/tasks")
    def tasks(page: int = 1, status: str = "", key=Depends(editor)):
        if page < 1:
            raise HTTPException(422)
        with project(key) as s:
            rows = [
                dict(
                    id=id,
                    name=j["name"],
                    status="saved" if j["status"] == "succeeded" else j["status"],
                    kind=j["kind"],
                    stage=j.get("stage", j["status"]),
                    error=j.get("error"),
                )
                for id, j in reversed(list(s.get("jobs", {}).items()))
                if not status
                or status == j["status"]
                or status == j.get("stage")
                and j["status"] == "pending"
            ]
            return dict(
                items=rows[(page - 1) * 9 : page * 9],
                total=len(rows),
                page=page,
                pageSize=9,
                revision=s["revision"],
            )

    @app.get("/api/jobs/{job}/preview")
    def preview(job: str, key=Depends(editor)):
        with project(key) as s:
            j = s.get("jobs", {}).get(job)
            if not j or j["status"] != "ready":
                raise HTTPException(404)
            return Response(get(j["preview"]), media_type="image/png")

    @app.post("/api/jobs/{job}/decide")
    def decide(job: str, body: Decision, key=Depends(editor)):
        with project(key) as s:
            j = s.get("jobs", {}).get(job)
            if not j:
                raise HTTPException(404)
            if j.get("decision") == body.model_dump():
                for filename in j["cleanup"]:
                    remove(filename)
                return j["response"]
            if j["status"] != "ready":
                raise HTTPException(409)
        with project(key, body.expectedRevision) as s:
            j = s["jobs"][job]
            candidate = j.pop("candidate")
            cleanup = [j.pop("preview")]
            if body.action == "save":
                candidate["name"] = name_for(s, body.name or j["name"])
                s["assets"].append(candidate)
                j.update(asset=candidate["id"], status="saved")
            else:
                j["status"] = "discarded"
                cleanup.extend(j["objects"])
            j.pop("objects")
            j["decision"] = body.model_dump()
            j["response"] = dict(status=j["status"], assetId=j.get("asset"))
            j["cleanup"] = cleanup
        for filename in cleanup:
            remove(filename)
        return j["response"]

    @app.post("/api/jobs/{job}/retry")
    def retry(job: str, key=Depends(editor)):
        with project(key) as s:
            j = s.get("jobs", {}).get(job)
            if not j or j["status"] != "failed" or not j.get("payload"):
                raise HTTPException(409)
            payload = j["payload"]
            mask = payload.get("maskId", "")
            return_body = Generate(
                name=j["name"],
                kind=j["kind"],
                prompt=payload.get("prompt", ""),
                mask=mask + "." + sign(key, mask) if mask else "",
            )
        return generate(return_body, key)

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
        report = call(path, key)
        status = report.get("status")
        if status in ("queued", "running"):
            if status != j.get("stage"):
                with project(key, rev) as s:
                    s["jobs"][job]["stage"] = status
            return {"status": "pending"}
        if status not in ("succeeded", "failed"):
            raise HTTPException(502)
        data = call(path + "/model", key, binary=True) if status == "succeeded" else None
        with project(key, rev) as s:
            if data is not None:
                candidate = asset(key, {"assets": []}, j["name"], data, j["kind"])
                prefix = asset_path(key, candidate)
                image = worker(
                    "frame",
                    {candidate["id"]: get(prefix + "model.glb")},
                    nodes=[node(candidate)],
                    view="iso",
                )
                preview_key = prefix + "pending.png"
                put(preview_key, base64.b64decode(image["image"]), "image/png")
                objects = [prefix + "model.glb"]
                if candidate.get("sourceFile"):
                    objects.append(prefix + candidate["sourceFile"])
                if candidate.get("proxyDigest"):
                    objects.append(prefix + "interaction.glb")
                status = "ready"
                s["jobs"][job].update(candidate=candidate, preview=preview_key, objects=objects)
            else:
                s["jobs"][job]["error"] = "Generation failed. Check the input and try again."
            s["jobs"][job].update(status=status, stage=status)
        return {"status": status}
