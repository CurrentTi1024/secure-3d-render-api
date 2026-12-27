"""Deliberately synthetic V2.4 upstream for isolated Compose acceptance only.

Never generates real CAD or segmentation. Runs solely as a fixture in the private
Compose network; no production identity, API keys or external storage.
"""

import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import secrets
import struct
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile, ZipInfo

import boto3
import httpx
import uvicorn
from botocore.config import Config
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse
from PIL import Image, ImageDraw, ImageOps
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

VIEWS = {"front", "back", "left", "right", "top", "bottom", "iso"}
MAX_FIXTURE_BYTES = 2 * 1024**2
MAX_SESSIONS = 32
MAX_EXECUTIONS = 512
SESSION_TTL = timedelta(minutes=10)
PUBLIC_A_ROUTES = frozenset({
    "/api/image2cad/v1/image/segment", "/api/image2cad/v1/video/upload", "/api/image2cad/v1/video/segment",
    "/api/image2cad/v1/video/propagate", "/api/image2cad/v1/video/masks", "/api/image2cad/v1/video/close",
})
BUCKET = "workshop-local"
KEY = re.compile(
    r"robotic_workshop/[A-Za-z0-9_-][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*"
)
SHA = re.compile(r"[0-9a-f]{64}")


def success(data):
    return {"code": 0, "message": "Success", "data": data}


def failure(code, message):
    return {"code": code, "message": message, "data": None}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(body):
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def uuid_ok(value):
    try:
        return str(UUID(value)) == value and UUID(value).version == 4
    except (ValueError, TypeError, AttributeError):
        return False


def png(width, height, mode="RGB", view="front"):
    img = Image.new(mode, (width, height), 0 if mode == "L" else (229, 235, 242))
    draw = ImageDraw.Draw(img)
    pad = max(0, min(width, height) // 8)
    draw.rectangle(
        (pad, pad, width - 1 - pad, height - 1 - pad),
        fill=255 if mode == "L" else (69, 115, 175),
    )
    if mode != "L":
        draw.text((pad + 2, pad + 2), "SYNTHETIC fixture: " + view, fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def mask(width, height):
    return base64.b64encode(png(width, height, "L")).decode("ascii")


def glb():
    # Watertight box with nonzero X/Y/Z extents; no external dependencies.
    x, y, z = 0.1, 0.08, 0.06
    points = [
        (0, 0, 0),
        (x, 0, 0),
        (x, y, 0),
        (0, y, 0),
        (0, 0, z),
        (x, 0, z),
        (x, y, z),
        (0, y, z),
    ]
    triangles = [
        (0, 2, 1),
        (0, 3, 2),
        (4, 5, 6),
        (4, 6, 7),
        (0, 1, 5),
        (0, 5, 4),
        (3, 7, 6),
        (3, 6, 2),
        (0, 4, 7),
        (0, 7, 3),
        (1, 2, 6),
        (1, 6, 5),
    ]
    flat = [component for triangle in triangles for i in triangle for component in points[i]]
    blob = struct.pack("<" + "f" * len(flat), *flat)
    doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "buffers": [{"byteLength": len(blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(blob), "target": 34962}
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(flat) // 3,
                "type": "VEC3",
                "min": [0, 0, 0],
                "max": [x, y, z],
            }
        ],
    }
    raw = json_bytes(doc)
    raw += b" " * ((-len(raw)) % 4)
    chunks = (
        struct.pack("<I4s", len(raw), b"JSON")
        + raw
        + struct.pack("<I4s", len(blob), b"BIN\0")
        + blob
    )
    return struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks


def robot_zip():
    urdf = b"""<robot name="synthetic_fixture"><link name="base"><visual><geometry>
<box size=".1 .1 .1"/></geometry></visual></link><link name="arm"><visual><geometry>
<mesh filename="meshes/arm.glb"/></geometry></visual></link>
<joint name="hinge" type="revolute"><parent link="base"/><child link="arm"/>
<origin xyz="0 0 .1"/><axis xyz="0 0 1"/><limit lower="-1" upper="1" effort="1" velocity="1"/></joint></robot>"""
    out = io.BytesIO()
    with ZipFile(out, "w") as archive:
        archive.writestr(ZipInfo("robot.urdf"), urdf)
        archive.writestr(ZipInfo("meshes/arm.glb"), glb())
    return out.getvalue()


def valid_points(points):
    return (
        isinstance(points, list)
        and 1 <= len(points) <= 64
        and all(
            isinstance(p, dict)
            and set(p) == {"x", "y", "positive"}
            and type(p["positive"]) is bool
            and all(type(p[k]) in (int, float) and 0 <= p[k] <= 1 for k in ("x", "y"))
            for p in points
        )
        and any(p["positive"] for p in points)
    )


def make_app(scope):
    if os.environ.get("WORKSHOP_COMPOSE_FIXTURE") != "1":
        raise RuntimeError("Explicit isolated fixture opt-in is required")
    endpoint = os.environ["MINIO_ENDPOINT_URL"]
    bucket = os.environ["MINIO_BUCKET"]
    callback_url = os.environ["WORKSHOP_CALLBACK_URL"]
    if callback_url != "http://api-private:8000/api/workbench/v1/internal/job-callback":
        raise RuntimeError("Fixture callback must remain on the private Compose API service")
    if endpoint != "http://minio:9000" or bucket != BUCKET:
        raise RuntimeError(
            "Fixture requires the exact isolated Compose object-store endpoint and bucket"
        )
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["MINIO_ACCESS_KEY"],
        aws_secret_access_key=os.environ["MINIO_SECRET_KEY"],
        region_name=os.getenv("MINIO_REGION", "us-east-1"),
        config=Config(
            s3={"addressing_style": "path"},
            proxies={},
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 2},
        ),
    )
    from workshop_api.internal_auth import configured_key, matches_key
    api_key = configured_key("WORKSHOP_INTERNAL_API_KEY")
    source = "image_video" if scope == "image" else "text"
    browser_key = configured_key("IMAGE_CAD_BROWSER_API_KEY") if scope == "image" else None
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def require_key(request, call_next):
        path = request.url.path
        browser_route = scope == "image" and path in PUBLIC_A_ROUTES
        expected = browser_key if browser_route else api_key
        if path not in ("/health", "/health/live", "/health/ready") and not matches_key(request.headers, expected):
            return JSONResponse(failure(403, "Private API key required."), status_code=403)
        return await call_next(request)

    sessions = {}
    uploads = {}
    executions = {}
    lock = threading.Lock()
    # Image2CAD permits one GPU generation per pod; Text fixture caps only its own test resources.
    slots = threading.BoundedSemaphore(1 if scope == "image" else 2)
    failed_prompts: set[str] = set()

    def no_browser_credentials(request):
        is_a = scope == "image" and request.url.path in PUBLIC_A_ROUTES
        # OAuth2 Proxy forwards its signed-in session cookie and Authorization to A.
        # A relies exclusively on its browser key; never store or forward these headers.
        return (is_a or not any(h in request.headers for h in ("authorization", "cookie"))) and not any(
            h in request.headers
            for h in (
                "proxy-authorization",
                "x-workspace-id",
                "x-expected-workspace-id",
                "x-workshop",
            )
        )

    def callback(data):
        with httpx.Client(timeout=20, trust_env=False) as c:
            response = c.post(callback_url, json=data, headers={"X-API-Key": api_key, "X-Provider-Source": source})
            response.raise_for_status()
            return response.json()

    def put(key, raw, mime):
        if not isinstance(key, str) or len(key) > 1024 or not KEY.fullmatch(key):
            raise ValueError("Invalid assigned fixture object key")
        s3.put_object(Bucket=bucket, Key=key, Body=raw, ContentType=mime, IfNoneMatch="*")
        return {"key": key, "bytes": len(raw), "sha256": digest(raw), "contentType": mime}

    def finish(body, owner):
        output = body["output"]
        durable = False
        try:
            reply = callback({**owner, "event": "running"})
            if reply["code"] != 0:
                raise RuntimeError("Callback running rejected")
            if scope == "image":
                for role in ("media", "selection"):
                    inp = body["input"]
                    response = s3.get_object(Bucket=bucket, Key=inp[role + "Key"])
                    with response["Body"] as stream:
                        raw = stream.read(MAX_FIXTURE_BYTES + 1)
                    if len(raw) > MAX_FIXTURE_BYTES or digest(raw) != inp[role + "Sha256"]:
                        raise RuntimeError("Fixture input digest mismatch")
            if scope == "text" and re.fullmatch(
                r"Synthetic fail once(?::[a-zA-Z0-9-]{1,64})?", body["input"]["prompt"]
            ):
                # An optional run nonce lets durable retry tests repeat without restarting the mock.
                with lock:
                    fail_prompt = body["input"]["prompt"]
                    fail_now = fail_prompt not in failed_prompts
                    failed_prompts.add(fail_prompt)
                if fail_now:
                    raise RuntimeError("Synthetic requested first-attempt failure")
            time.sleep(0.2)
            if scope == "text" and body["input"]["options"] == {"format": "urdf"}:
                model = robot_zip()
                mime = "application/zip"
            else:
                # Existing historical GLB job retries are compatible with the production contract.
                model = glb()
                mime = "model/gltf-binary"
            reply = callback({**owner, "event": "delivering"})
            if reply["code"] != 0:
                raise RuntimeError("Callback delivering rejected")
            files = [put(output["modelKey"], model, mime)]
            files += [
                put(key, png(512, 360, view=view), "image/png")
                for view, key in output["views"].items()
            ]
            result = {**owner, "event": "succeeded", "files": files}
            put(output["receiptKey"], json_bytes(result), "application/json")
            durable = True
            reply = callback(result)
            if reply["code"] != 0:
                raise RuntimeError("Callback completion rejected")
            print("SYNTHETIC fixture completion", scope, owner["executionId"], flush=True)
        except Exception as exc:
            print("SYNTHETIC fixture processing failed", type(exc).__name__, flush=True)
            # Once success is durable, lost callback delivery is reconciled from the receipt.
            if not durable:
                result = {
                    **owner,
                    "event": "failed",
                    "errorCode": "GENERATION_FAILED",
                    "errorMessage": "Synthetic provider stopped.",
                }
                try:
                    put(output["receiptKey"], json_bytes(result), "application/json")
                    callback(result)
                except Exception:
                    print("SYNTHETIC failure receipt unavailable", flush=True)
        finally:
            slots.release()

    def execute(request: Request, background_tasks: BackgroundTasks, body: dict):
        try:
            if not no_browser_credentials(request) or set(body) != {
                "requestId",
                "dispatchId",
                "sourceType",
                "input",
                "output",
            }:
                return failure(422, "Invalid synthetic fixture dispatch")
            if not uuid_ok(body["requestId"]) or not uuid_ok(body["dispatchId"]):
                return failure(422, "Invalid synthetic fixture IDs")
            if body["sourceType"] not in ({"image", "video"} if scope == "image" else {"text"}):
                return failure(422, "Wrong synthetic fixture source")
            output = body["output"]
            if (
                not isinstance(output, dict)
                or set(output) != {"bucket", "modelKey", "receiptKey", "views"}
                or output["bucket"] != bucket
                or not isinstance(output["views"], dict)
                or set(output["views"]) != VIEWS
            ):
                return failure(422, "Invalid synthetic fixture output")
            keys = {output["modelKey"], output["receiptKey"], *output["views"].values()}
            if len(keys) != 9 or any(
                not isinstance(k, str) or len(k) > 1024 or not KEY.fullmatch(k) for k in keys
            ):
                return failure(422, "Invalid synthetic fixture key")
            inp = body["input"]
            if not isinstance(inp, dict):
                return failure(422, "Invalid synthetic fixture input")
            if scope == "image":
                if (
                    set(inp)
                    != {"bucket", "mediaKey", "selectionKey", "mediaSha256", "selectionSha256"}
                    or inp["bucket"] != bucket
                ):
                    return failure(422, "Invalid synthetic fixture input")
                for role in ("media", "selection"):
                    k, h = inp[role + "Key"], inp[role + "Sha256"]
                    if (
                        not isinstance(k, str)
                        or len(k) > 1024
                        or not KEY.fullmatch(k)
                        or k in keys
                        or not isinstance(h, str)
                        or not SHA.fullmatch(h)
                    ):
                        return failure(422, "Invalid synthetic fixture input")
            elif (
                set(inp) != {"prompt", "options"}
                or not isinstance(inp["prompt"], str)
                or not 1 <= len(inp["prompt"]) <= 32000
                or inp["options"] not in ({"format": "urdf"}, {"format": "glb"})
            ):
                return failure(422, "Invalid synthetic fixture text input")
            ids = (body["requestId"], body["dispatchId"])
            immutable = {k: body[k] for k in ("requestId", "sourceType", "input", "output")}
            fingerprint = digest(json_bytes(immutable))
            with lock:
                previous = executions.get(ids)
                if previous is not None:
                    old, owner = previous
                    return (
                        success({**owner, "state": "accepted"})
                        if old == fingerprint
                        else failure(409, "Synthetic dispatch payload changed.")
                    )
                if len(executions) >= MAX_EXECUTIONS:
                    return success(
                        {
                            "requestId": ids[0],
                            "dispatchId": ids[1],
                            "state": "busy",
                            "retryAfterSeconds": 60,
                        }
                    )
                if not slots.acquire(blocking=False):
                    return success(
                        {
                            "requestId": ids[0],
                            "dispatchId": ids[1],
                            "state": "busy",
                            "retryAfterSeconds": 5,
                        }
                    )
                owner = {"requestId": ids[0], "dispatchId": ids[1], "executionId": str(uuid4())}
                try:
                    grant = callback({**owner, "event": "claim", "requestSha256": fingerprint})
                    if (
                        grant.get("code") != 0
                        or grant.get("data", {}).get("granted") is not True
                    ):
                        slots.release()
                        # Denial is not evidence of preclaim BUSY; let the authority reconcile.
                        return failure(409, "Synthetic claim not granted.")
                    executions[ids] = (fingerprint, owner)
                    background_tasks.add_task(finish, body, owner)
                    return success({**owner, "state": "accepted"})
                except BaseException:
                    slots.release()
                    raise
        except (TypeError, KeyError, ValueError):
            return failure(422, "Invalid synthetic fixture dispatch")
        except Exception as exc:
            print("SYNTHETIC fixture dispatch unavailable", type(exc).__name__, flush=True)
            return JSONResponse(
                failure(503, "Synthetic callback unavailable."), status_code=503
            )

    @app.get("/health")
    @app.get("/health/ready")
    def health():
        return {"code": 0, "message": "Success", "data": {"ready": True}}

    @app.get("/health/live")
    def live():
        return {"code": 0, "message": "Success", "data": {"alive": True}}

    if scope == "text":

        @app.post("/api/text2cad/v1/generation/prompt-check")
        async def prompt_check(request: Request):
            body = await request.json()
            if (
                not isinstance(body, dict)
                or set(body) not in ({"requestId", "messages"}, {"requestId", "messages", "locale"})
                or not no_browser_credentials(request)
                or not uuid_ok(body.get("requestId"))
            ):
                return failure(422, "Invalid synthetic fixture prompt")
            from workshop_api.v24_prompt_check import validate_messages
            try:
                messages = validate_messages(body["messages"])
            except Exception:
                return failure(422, "Invalid synthetic fixture history")
            prompt, latest = messages[0]["content"], messages[-1]["content"]
            first = len(messages) == 1
            if first and prompt == "Checker unavailable":
                return JSONResponse(
                    failure(503, "Synthetic checker unavailable."), status_code=503
                )
            if first and prompt.startswith("Slow295 "):
                await asyncio.sleep(295)
            elif first and prompt.startswith("Slow310 "):
                await asyncio.sleep(310)
            elif first and prompt.startswith("Slow60 "):
                await asyncio.sleep(60)
            elif first and prompt.startswith("Slow80 "):
                await asyncio.sleep(80)
            elif first and prompt.startswith("Slow"):
                await asyncio.sleep(10)
            else:
                await asyncio.sleep(1.5)
            marker = chr(96) * 3
            question = "### Describe the intended joint and dimensions.\n\n" + marker + "single\nA. Revolute joint\nB. Prismatic joint\n" + marker
            if not first and latest == "y":
                stage, feedback = "passed", ""
            elif first and (prompt.startswith(("Needs", "Slow")) or len(prompt.strip()) < 12):
                stage, feedback = "question", question
            elif prompt.startswith("Needs multi") and len(messages) == 3:
                stage, feedback = "question", "### Select requirements.\n\n" + marker + "multi\nA. Flexible surface\nB. Adjustable opening\n" + marker
            elif prompt.startswith("Needs multi") and len(messages) == 5:
                stage, feedback = "question", "### Describe flange dimensions."
            else:
                stage = "confirm"
                feedback = "\n".join(
                    msg["content"].removeprefix("n\n")
                    for msg in messages if msg["role"] == "user"
                )
            return success({"stage": stage, "passed": stage == "passed", "feedback": feedback})

        app.post("/api/text2cad/v1/generation/execute")(execute)
        return app

    app.post("/api/image2cad/v1/reconstruction/execute")(execute)

    async def form_input(request, fields):
        # Image2CAD expects points as a JSON-encoded multipart text field.
        async with request.form(max_files=2, max_fields=3, max_part_size=65536) as form:
            if set(form) != set(fields) or len(form.multi_items()) != len(fields):
                raise ValueError("Invalid multipart fields")
            if not no_browser_credentials(request) or not uuid_ok(form["requestId"]):
                raise ValueError("Unexpected credentials or requestId")
            file = form["file"]
            if (
                not isinstance(file, UploadFile)
                or not file.size
                or file.size > MAX_FIXTURE_BYTES
            ):
                raise ValueError("Fixture upload too large")
            points = None
            if "points" in fields:
                part = form["points"]
                if not isinstance(part, str) or len(part.encode("utf-8")) > 65536:
                    raise ValueError("Points must be a bounded JSON text field")
                points = json.loads(part)
                if not valid_points(points):
                    raise ValueError("Invalid points")
            raw = await file.read(MAX_FIXTURE_BYTES + 1)
            return form["requestId"], points, raw

    @app.post("/api/image2cad/v1/image/segment")
    async def image_segment(request: Request):
        try:
            _rid, _points, raw = await form_input(request, ("requestId", "points", "file"))
            with Image.open(io.BytesIO(raw)) as img:
                if img.format not in {"PNG", "JPEG"} or getattr(img, "n_frames", 1) != 1:
                    raise ValueError("Unsupported image")
                if not 1 <= img.width <= 1024 or not 1 <= img.height <= 1024:
                    raise ValueError("Image dimensions exceed synthetic bounds")
                oriented = ImageOps.exif_transpose(img)
                width, height = oriented.size
            return success(
                {"width": width, "height": height, "maskBase64": mask(width, height)}
            )
        except Exception:
            return failure(
                422, "Synthetic fixture requires a small valid image and positive point."
            )

    def probe_video(raw):
        # Local fixture has deliberately smaller limits than the real provider.
        if raw[4:8] != b"ftyp":
            raise ValueError("Synthetic fixture only accepts small MP4")
        with tempfile.TemporaryDirectory(prefix="workshop-synthetic-") as folder:
            path = Path(folder) / "fixture.mp4"
            path.write_bytes(raw)
            command = [
                "ffprobe",
                "-v",
                "error",
                "-threads",
                "1",
                "-protocol_whitelist",
                "file,pipe",
                "-f",
                "mov",
                "-enable_drefs",
                "0",
                "-select_streams",
                "v:0",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                str(path),
            ]
            info = json.loads(subprocess.check_output(command, timeout=10))
            stream = info["streams"][0]
            width, height = stream["width"], stream["height"]
            if not (1 <= width <= 512 and 1 <= height <= 512):
                raise ValueError("Fixture video dimensions exceed bounds")
            if any(
                side.get("side_data_type") == "Display Matrix"
                and ("rotation" not in side or float(side["rotation"]) != 0)
                for side in stream.get("side_data_list", [])
            ) or float(stream.get("tags", {}).get("rotate", 0)):
                raise ValueError("Unsupported rotation")
            duration = int(Decimal(info["format"]["duration"]) * 1_000_000)
            if not 0 < duration <= 180_000_000:
                raise ValueError("Unsupported video duration")
            # Bounded count; the test doubles do not retain the media or decode arbitrary streams.
            from workshop_api.generation_input import FFprobeDecoder

            decoder = FFprobeDecoder("ffprobe")
            times = []
            partial = bytearray()
            first = None

            def consume(reader, done):
                nonlocal first
                while raw_part := reader.read(65536):
                    partial.extend(raw_part)
                    while b"\n" in partial:
                        line, _, rest = partial.partition(b"\n")
                        partial[:] = rest
                        if not line.strip():
                            continue
                        frame = dict(
                            x.split("=", 1)
                            for x in line.decode("ascii").strip().split("|")
                            if "=" in x
                        )
                        if frame.get("media_type") != "video" or (
                            int(frame["width"]),
                            int(frame["height"]),
                        ) != (width, height):
                            raise ValueError("Invalid frame")
                        pts = int(Decimal(frame["best_effort_timestamp_time"]) * 1_000_000)
                        if first is None:
                            first = pts
                        t = pts - first
                        if (
                            len(times) >= 300
                            or not 0 <= t < duration
                            or (times and t <= times[-1])
                        ):
                            raise ValueError("Invalid fixture timeline")
                        times.append(t)
                    if len(partial) > 4096:
                        raise ValueError("Invalid frame metadata")
                if done and partial.strip():
                    raise ValueError("Incomplete frame metadata")

            decoder._probe(
                "mov",
                str(path),
                [
                    "-select_streams",
                    "v:0",
                    "-show_frames",
                    "-show_entries",
                    "frame=media_type,width,height,best_effort_timestamp_time",
                    "-of",
                    "compact=p=0:nk=0",
                ],
                time.monotonic() + 10,
                consume,
            )
        if not 1 <= len(times) <= 300:
            raise ValueError("Invalid video frame count")
        deltas = [b - a for a, b in zip(times, times[1:])]
        return {
            "width": width,
            "height": height,
            "frameCount": len(times),
            "framePtsUs": times,
            "durationUs": duration,
            "frameRateMode": "constant"
            if not deltas or max(deltas) - min(deltas) <= 1
            else "variable",
            "averageFps": min(240, len(times) * 1_000_000 / duration),
        }

    def expire_sessions():
        now = datetime.now(timezone.utc)
        for key, state in list(sessions.items()):
            if state["expiry"] <= now:
                del sessions[key]
        for key, (_, _, expiry) in list(uploads.items()):
            if expiry + SESSION_TTL <= now:
                del uploads[key]

    @app.post("/api/image2cad/v1/video/upload")
    async def video_upload(request: Request):
        try:
            rid, _points, raw = await form_input(request, ("requestId", "file"))
            fingerprint = digest(raw)
            expire_sessions()
            previous = uploads.get(rid)
            if previous:
                if previous[0] != fingerprint:
                    return failure(409, "Synthetic video request changed.")
                state = sessions.get(previous[1])
                return (
                    success(state["data"])
                    if state
                    else failure(410, "Synthetic video session expired.")
                )
            if len(sessions) >= MAX_SESSIONS or len(uploads) >= 2 * MAX_SESSIONS:
                return failure(503, "Synthetic fixture session capacity exceeded.")
            data = await run_in_threadpool(probe_video, raw)
            # Re-check after the threadpool yield to avoid duplicate sessions and unbounded admission.
            expire_sessions()
            previous = uploads.get(rid)
            if previous:
                if previous[0] != fingerprint:
                    return failure(409, "Synthetic video request changed.")
                state = sessions.get(previous[1])
                return (
                    success(state["data"])
                    if state
                    else failure(410, "Synthetic video session expired.")
                )
            if len(sessions) >= MAX_SESSIONS or len(uploads) >= 2 * MAX_SESSIONS:
                return failure(503, "Synthetic fixture session capacity exceeded.")
            video_id = secrets.token_urlsafe(24)
            expiry = datetime.now(timezone.utc) + SESSION_TTL
            data.update(videoId=video_id, expiresAt=expiry.isoformat().replace("+00:00", "Z"))
            sessions[video_id] = {
                "data": data,
                "revision": 0,
                "expiry": expiry,
                "propagated": False,
                "last_segment": None,
            }
            uploads[rid] = (fingerprint, video_id, expiry)
            return success(data)
        except Exception:
            return failure(422, "Synthetic fixture supports small MP4 up to 300 frames.")

    def video_state(body):
        expire_sessions()
        video_id = body.get("videoId")
        if not isinstance(video_id, str):
            return None
        state = sessions.get(video_id)
        if not state:
            return None
        return state

    def frame(state, index):
        data = state["data"]
        return {
            "frameIndex": index,
            "ptsUs": data["framePtsUs"][index],
            "maskBase64": mask(data["width"], data["height"]),
        }

    @app.post("/api/image2cad/v1/video/segment")
    async def video_segment(request: Request):
        body = await request.json()
        state = video_state(body)
        if not state:
            return failure(410, "Synthetic video session expired.")
        if (
            not no_browser_credentials(request)
            or set(body) != {"requestId", "videoId", "expectedRevision", "frameIndex", "points"}
            or not valid_points(body.get("points"))
            or not uuid_ok(body.get("requestId"))
        ):
            return failure(422, "Invalid synthetic segment.")
        last = state["last_segment"]
        if last and last[0] == body["requestId"]:
            return (
                success(last[2])
                if last[1] == digest(json_bytes(body))
                else failure(409, "Synthetic segment request changed.")
            )
        if (
            type(body.get("expectedRevision")) is not int
            or body["expectedRevision"] != state["revision"]
        ):
            return failure(409, "Synthetic mask revision changed.")
        index = body.get("frameIndex")
        data = state["data"]
        if type(index) is not int or not 0 <= index < data["frameCount"]:
            return failure(422, "Invalid synthetic frame.")
        if state["revision"] >= 100:
            return failure(422, "Synthetic fixture revision limit reached.")
        state["revision"] += 1
        state["propagated"] = False
        result = {
            "objectId": "O1",
            "revision": state["revision"],
            "width": data["width"],
            "height": data["height"],
            "mask": frame(state, index),
        }
        state["last_segment"] = (body["requestId"], digest(json_bytes(body)), result)
        return success(result)

    @app.post("/api/image2cad/v1/video/propagate")
    async def video_propagate(request: Request):
        body = await request.json()
        state = video_state(body)
        if not state:
            return failure(410, "Synthetic video session expired.")
        if (
            not no_browser_credentials(request)
            or set(body) != {"requestId", "videoId", "objectId", "revision"}
            or not uuid_ok(body.get("requestId"))
            or type(body.get("revision")) is not int
            or body["revision"] != state["revision"]
            or body.get("objectId") != "O1"
            or state["revision"] < 1
        ):
            return failure(409, "Synthetic mask revision changed.")
        count = state["data"]["frameCount"]
        state["propagated"] = True
        result = {
            "revision": state["revision"],
            "frameCount": count,
            "validFrameCount": count,
            "canGenerate": count >= 16,
            "selected": [frame(state, i * (count - 1) // 15) for i in range(16)]
            if count >= 16
            else [],
        }
        if count < 16:
            result["reasonCode"] = "INSUFFICIENT_VALID_FRAMES"
        return success(result)

    @app.post("/api/image2cad/v1/video/masks")
    async def video_masks(request: Request):
        body = await request.json()
        state = video_state(body)
        if not state:
            return failure(410, "Synthetic video session expired.")
        if (
            not no_browser_credentials(request)
            or set(body) != {"videoId", "objectId", "revision", "start", "count"}
            or type(body.get("revision")) is not int
            or body["revision"] != state["revision"]
            or body.get("objectId") != "O1"
            or not state["propagated"]
        ):
            return failure(409, "Synthetic mask revision changed.")
        start, count = body.get("start"), body.get("count")
        if (
            type(start) is not int
            or type(count) is not int
            or not 0 <= start <= state["data"]["frameCount"]
            or not 1 <= count <= 30
        ):
            return failure(422, "Invalid synthetic mask range.")
        end = min(start + count, state["data"]["frameCount"])
        data = {
            "revision": state["revision"],
            "items": [frame(state, index) for index in range(start, end)],
        }
        if end < state["data"]["frameCount"]:
            data["nextStart"] = end
        return success(data)

    @app.post("/api/image2cad/v1/video/close")
    async def video_close(request: Request):
        body = await request.json()
        if (
            not no_browser_credentials(request)
            or set(body) != {"videoId"}
            or not isinstance(body["videoId"], str)
        ):
            return failure(422, "Invalid synthetic video close.")
        sessions.pop(body["videoId"], None)
        return success({"done": True})

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope", choices=("image", "text"), required=True)
    args = parser.parse_args()
    uvicorn.run(
        make_app(args.scope), host="0.0.0.0", port=8080, access_log=False, proxy_headers=False
    )
