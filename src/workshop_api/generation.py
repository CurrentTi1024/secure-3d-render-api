"""Configurable private inference adapter. Identifiers are scoped to a project."""

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import time
import unicodedata
import uuid
from typing import Literal

import httpx
from fastapi import Depends, HTTPException, Query, Response
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from .store import get, put, remove, staging_objects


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
    name: str = Field(min_length=1, max_length=128)
    requestId: str = Field(default="", max_length=64, pattern=r"^[a-zA-Z0-9_-]*$")
    kind: Literal["image", "text"]
    mask: str = Field(default="", max_length=256)
    prompt: str = Field(default="", max_length=4000)


class Decision(Input):
    action: Literal["save", "discard"]
    requestId: str = Field(min_length=1, max_length=64)
    expectedRevision: int
    name: str = ""


class _LostLease(Exception):
    pass


ORTHOGONAL = frozenset({"front", "back", "left", "right", "top", "bottom"})


View = Literal["iso", "front", "back", "left", "right", "top", "bottom"]
_QUEUED = {"queued": 0, "running": 1}
_LEASE_SECONDS = 240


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
            if binary:
                return bytes(data)
            reply = json.loads(data)
            if not isinstance(reply, dict):
                raise ValueError
            return reply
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

    def snapshot(key, job):
        with project(key) as s:
            current = s.get("jobs", {}).get(job)
            if current is None:
                raise HTTPException(404, "Generation task not found.")
            return current

    def acquire(key, job, kind, attempt=None):
        """Claim one provider submission or finalization without holding locks across I/O."""
        now = time.time()
        with project(key, generation_only=True) as s:
            j = s.get("jobs", {}).get(job)
            if (
                j is None
                or j["status"] != "pending"
                or (attempt is not None and j.get("attempt") != attempt)
                or (kind == "submit" and j.get("remote"))
                or (kind == "finish" and not j.get("remote"))
            ):
                return None
            claim = j.get("lease")
            if claim and claim["until"] > now:
                return None
            if "attempt" not in j:
                # Legacy rows already have provider IDs; a local ID suffices for their lease.
                j["attempt"] = job
                j.setdefault("attemptNumber", 1)
            lease = uuid.uuid4().hex
            j["lease"] = {"token": lease, "until": now + _LEASE_SECONDS}
            return lease, j

    def owns(j, lease, attempt):
        return (
            j is not None
            and j["status"] == "pending"
            and j.get("attempt") == attempt
            and j.get("lease", {}).get("token") == lease
        )

    def release(key, job, lease, attempt, *, failed=False):
        with project(key, generation_only=True) as s:
            j = s.get("jobs", {}).get(job)
            if owns(j, lease, attempt):
                j.pop("lease", None)
                if failed:
                    j.update(
                        status="failed",
                        stage="failed",
                        error="Generation failed. Check the input and try again.",
                    )

    def ensure_submitted(key, job):
        claim = acquire(key, job, "submit")
        if not claim:
            return
        lease, j = claim
        attempt = j["attempt"]
        try:
            remote = safe(
                call(
                    "/reconstruct" if j["kind"] == "image" else "/generate",
                    key,
                    {**j["payload"], "requestId": attempt},
                ).get("jobId")
            )
            with project(key, generation_only=True) as s:
                current = s["jobs"].get(job)
                if owns(current, lease, attempt):
                    current.update(remote=remote, stage="queued")
                    current.pop("lease", None)
        except Exception:
            release(key, job, lease, attempt)
            raise

    @app.post("/api/generate")
    def generate(body: Generate, key=Depends(editor)):
        if not url or not token:
            raise HTTPException(503, "The generation service is not configured.")
        if body.kind == "image":
            mid, _, sig = body.mask.partition(".")
            if not sig.isascii() or not hmac.compare_digest(sig, sign(key, mid)):
                raise HTTPException(403, "Segment the selected frame again.")
            payload = {"maskId": safe(mid)}
        else:
            if not body.prompt.strip():
                raise HTTPException(422, "Enter a description.")
            payload = {"prompt": body.prompt}
        signature = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
        job = uuid.uuid4().hex
        with project(key, generation_only=True) as s:
            requests = s.setdefault("generationRequests", {})
            previous = requests.get(body.requestId) if body.requestId else None
            if previous:
                if previous["signature"] != signature:
                    raise HTTPException(409, "This request ID is already in use.")
                job = previous["id"]
            else:
                name = name_for(s, body.name)
                jobs = s.setdefault("jobs", {})
                if any(
                    j["name"].casefold() == name.casefold() and j["status"] == "pending"
                    for j in jobs.values()
                ):
                    raise HTTPException(409, "A job with this name is already pending.")
                jobs[job] = dict(
                    name=name,
                    status="pending",
                    stage="queued",
                    kind=body.kind,
                    payload=payload,
                    attempt=job,
                    attemptNumber=1,
                )
                if body.requestId:
                    requests[body.requestId] = {"id": job, "signature": signature}
        try:
            ensure_submitted(key, job)
        except HTTPException as exc:
            if exc.status_code not in (502, 503):
                raise
            # The provider may have accepted a timed-out request. Polling resubmits the same
            # idempotency key rather than losing the local job or creating a new remote one.
        return {"id": job}

    def task_row(job, j, state, saved_asset=None):
        row = dict(
            id=job,
            name=j["name"],
            status=state,
            kind=j["kind"],
            stage=j.get("stage", state),
            error=j.get("error"),
        )
        if saved_asset is not None:
            row.update(
                previewAssetId=saved_asset["id"], previewAssetVersion=saved_asset["version"]
            )
            if saved_asset["name"] != j["name"]:
                row["modelName"] = saved_asset["name"]
        return row

    @app.get("/api/jobs/{job}")
    def task_detail(job: str, key=Depends(editor)):
        with project(key) as s:
            j = s.get("jobs", {}).get(job)
            if j is None:
                raise HTTPException(404, "Generation task not found.")
            state = "saved" if j["status"] == "succeeded" else j["status"]
            saved_asset = next(
                (
                    a
                    for a in s["assets"]
                    if state == "saved"
                    and a["id"] == j.get("asset")
                    and not a.get("deleted")
                    and not a.get("componentOnly")
                ),
                None,
            )
            return {**task_row(job, j, state, saved_asset), "revision": s["revision"]}

    @app.get("/api/tasks")
    def tasks(
        page: int = 1,
        pageSize: int = Query(default=9),
        status: str = "",
        source: Literal["", "image", "text"] = "",
        query: str = Query(default="", max_length=128),
        key=Depends(editor),
    ):
        if pageSize not in (9, 18, 36):
            raise HTTPException(422, "Page size must be 9, 18, or 36.")
        if page < 1 or status not in (
            "",
            "pending",
            "queued",
            "running",
            "ready",
            "saved",
            "failed",
            "discarded",
        ):
            raise HTTPException(422, "Unknown task filter or page.")

        def search_key(value):
            return unicodedata.normalize("NFKC", value).strip().casefold()

        keyword = search_key(query)
        page_size = pageSize
        page_start = (page - 1) * page_size
        with project(key) as s:
            rows = []
            total = active_total = 0
            preview_assets = {
                asset["id"]: asset
                for asset in s["assets"]
                if not asset.get("deleted") and not asset.get("componentOnly")
            }
            counts = dict.fromkeys(
                ("", "pending", "queued", "running", "ready", "saved", "discarded", "failed"), 0
            )
            for job, j in reversed(s.get("jobs", {}).items()):
                state = "saved" if j["status"] == "succeeded" else j["status"]
                if state == "pending":
                    active_total += 1
                if source and j["kind"] != source:
                    continue
                saved_asset = preview_assets.get(j.get("asset")) if state == "saved" else None
                model_name = saved_asset["name"] if saved_asset is not None else ""
                if (
                    keyword
                    and keyword not in search_key(j["name"])
                    and keyword not in search_key(model_name)
                ):
                    continue
                stage = j.get("stage", state)
                counts[""] += 1
                if state in counts and state:
                    counts[state] += 1
                if state == "pending" and stage in ("queued", "running"):
                    counts[stage] += 1
                if status and status != state and not (state == "pending" and status == stage):
                    continue
                total += 1
                if total <= page_start or len(rows) >= page_size:
                    continue
                rows.append(task_row(job, j, state, saved_asset))
            return dict(
                items=rows,
                total=total,
                counts=counts,
                activeTotal=active_total,
                page=page,
                pageSize=page_size,
                revision=s["revision"],
            )

    def png_bytes(encoded):
        try:
            data = base64.b64decode(encoded, validate=True)
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError
            return data
        except (ValueError, TypeError):
            raise HTTPException(502, "Invalid generation preview from renderer.") from None

    @app.get("/api/jobs/{job}/preview")
    @app.get("/api/jobs/{job}/preview/{view}")
    def preview(job: str, view: View = "iso", key=Depends(editor)):
        j = snapshot(key, job)
        if j["status"] != "ready":
            raise HTTPException(404, "Generation preview not found.")
        if view == "iso":
            return Response(get(j["preview"]), media_type="image/png")
        candidate = j["candidate"]
        prefix = asset_path(key, candidate)
        cache = prefix + f"pending-{view}.png"
        try:
            data = get(cache)
        except Exception as exc:
            if (
                not isinstance(exc, FileNotFoundError)
                and getattr(exc, "code", "") != "NoSuchKey"
            ):
                raise
            try:
                result = worker(
                    "frame",
                    {candidate["id"]: get(prefix + "model.glb")},
                    nodes=[node(candidate)],
                    view=view,
                )
            except FileNotFoundError:
                raise HTTPException(404, "Generation preview not found.") from None
            data = png_bytes(result["image"])
            with project(key, generation_only=True) as s:
                current = s.get("jobs", {}).get(job)
                if (
                    not current
                    or current["status"] != "ready"
                    or current["preview"] != j["preview"]
                ):
                    raise HTTPException(404, "Generation preview not found.")
                put(cache, data, "image/png")
                if cache not in current["objects"]:
                    current["objects"].append(cache)
        return Response(data, media_type="image/png")

    @app.post("/api/jobs/{job}/decide")
    def decide(job: str, body: Decision, key=Depends(editor)):
        with project(key, generation_only=True) as s:
            j = s.get("jobs", {}).get(job)
            if not j:
                raise HTTPException(404, "Generation task not found.")
            decision = body.model_dump()
            if j.get("decision") == decision:
                cleanup, response = j["cleanup"], j["response"]
            else:
                if j["status"] != "ready" or s["revision"] != body.expectedRevision:
                    raise HTTPException(
                        409, "Refresh the project before reviewing this result."
                    )
                candidate = j.pop("candidate")
                objects = j.pop("objects")
                cleanup = [j.pop("preview")] + [
                    name for name in objects if name.rsplit("/", 1)[-1].startswith("pending-")
                ]
                if body.action == "save":
                    candidate["name"] = name_for(s, body.name or j["name"])
                    s["assets"].append(candidate)
                    j.update(asset=candidate["id"], status="saved", stage="saved")
                    s["revision"] += 1
                else:
                    j.update(status="discarded", stage="discarded")
                    cleanup = list(dict.fromkeys(cleanup + objects))
                response = dict(status=j["status"], assetId=j.get("asset"))
                j.update(decision=decision, response=response, cleanup=cleanup)
        for filename in cleanup:
            try:
                remove(filename)
            except Exception:
                # Committed state is authoritative; the same decision may be replayed to clean
                # up again without creating a second asset or losing the result.
                logging.getLogger(__name__).exception("Deferred generation cleanup failed")
        return response

    @app.post("/api/jobs/{job}/retry")
    def retry(job: str, key=Depends(editor)):
        with project(key, generation_only=True) as s:
            j = s.get("jobs", {}).get(job)
            if not j:
                raise HTTPException(404, "Generation task not found.")
            if j["status"] == "failed" and j.get("payload"):
                j.update(
                    status="pending",
                    stage="queued",
                    error=None,
                    remote=None,
                    attempt=uuid.uuid4().hex,
                    attemptNumber=j.get("attemptNumber", 1) + 1,
                )
                j.pop("lease", None)
            elif j["status"] != "pending" or j.get("attemptNumber", 1) < 2:
                raise HTTPException(409, "Only a failed task can be retried.")
        try:
            ensure_submitted(key, job)
        except HTTPException as exc:
            if exc.status_code not in (502, 503):
                raise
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
        j = snapshot(key, job)
        if j["status"] != "pending":
            return {"status": j["status"]}
        if not j.get("remote"):
            ensure_submitted(key, job)
            j = snapshot(key, job)
            if j["status"] != "pending" or not j.get("remote"):
                return {"status": j["status"]}
        provider = "/jobs/" + safe(j["remote"])
        report = call(provider, key)
        status = report.get("status")
        if not isinstance(status, str):
            raise HTTPException(502, "Unknown generation service state.")
        if status in _QUEUED:
            if _QUEUED[status] > _QUEUED.get(j.get("stage"), -1):
                with project(key, generation_only=True) as s:
                    current = s["jobs"].get(job)
                    if (
                        current
                        and current["status"] == "pending"
                        and current.get("attempt") == j.get("attempt")
                        and current["remote"] == j["remote"]
                        and _QUEUED[status] > _QUEUED.get(current.get("stage"), -1)
                    ):
                        current["stage"] = status
            return {"status": snapshot(key, job)["status"]}
        if status not in ("succeeded", "failed"):
            raise HTTPException(502, "Unknown generation service state.")
        claim = acquire(key, job, "finish", j.get("attempt"))
        if not claim:
            return {"status": snapshot(key, job)["status"]}
        lease, j = claim
        attempt = j["attempt"]
        if status == "failed":
            release(key, job, lease, attempt, failed=True)
            return {"status": snapshot(key, job)["status"]}
        try:
            data = call(provider + "/model", key, binary=True)
            with staging_objects() as candidates:
                candidate = asset(key, {"assets": []}, j["name"], data, j["kind"])
                prefix = asset_path(key, candidate)
                files = {candidate["id"]: get(prefix + "model.glb")}
                nodes = [node(candidate)]
                views = worker("preview-six", files, nodes=nodes).get("views")
                if not isinstance(views, dict) or set(views) != ORTHOGONAL:
                    raise HTTPException(502, "Incomplete generation preview from renderer.")
                for view, image in views.items():
                    put(prefix + f"pending-{view}.png", png_bytes(image), "image/png")
                image = worker("frame", files, nodes=nodes, view="iso")
                preview_key = prefix + "pending.png"
                put(preview_key, png_bytes(image["image"]), "image/png")
                with project(key, generation_only=True) as s:
                    current = s["jobs"].get(job)
                    if not owns(current, lease, attempt):
                        raise _LostLease
                    current.update(
                        candidate=candidate,
                        preview=preview_key,
                        objects=[x for x in candidates if x != preview_key],
                        status="ready",
                        stage="ready",
                    )
                    current.pop("lease", None)
                    # Once writing the reference, a database COMMIT can have an uncertain
                    # outcome. Prefer a possible orphan to deleting an object that is live.
                    candidates.clear()
        except _LostLease:
            pass
        except HTTPException as exc:
            release(key, job, lease, attempt, failed=exc.status_code in (415, 422, 413))
            if exc.status_code not in (415, 422, 413):
                raise
        except Exception:
            release(key, job, lease, attempt)
            raise
        return {"status": snapshot(key, job)["status"]}
