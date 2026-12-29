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
from zipfile import ZIP_STORED, ZipFile, ZipInfo

import boto3
import httpx
import uvicorn
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageDraw, ImageOps
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

VIEWS = {"front", "back", "left", "right", "top", "bottom", "iso"}
MAX_FIXTURE_BYTES = 2 * 1024**2
MAX_PHOTO_BYTES = 20_000_000  # Provider absolute safety; Workbench DB business limit is independent.
MAX_MULTI_PHOTO_BYTES = 100 * 1024**2
# Bounded ZIP envelope overhead differs from aggregate original media bytes.
MAX_MULTI_FIXTURE_BYTES = MAX_MULTI_PHOTO_BYTES + 64 * 1024
MAX_MULTI_SELECTION_FIXTURE_BYTES = 48 * 1024**2
MAX_VIDEO_FRAME_BUNDLE = 32 * 1024**2
MAX_VIDEO_PROPAGATION_RESPONSE = 96 * 1024**2
MAX_IMAGE_SELECTION_FIXTURE_BYTES = 4 * 1024**2
MAX_EXECUTIONS = 512
SOURCE_TTL = timedelta(minutes=60)
MAX_PREVIEW_BYTES = 32 * 1024**2
# The disposable provider fixture uses a distinct temporary prefix in the local bucket.
VIDEO_PREFIX = "image2cad-fixture/video-sources/"
MAX_VIDEO_JSON = 512 * 1024
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{32}")
PUBLIC_A_ROUTES = frozenset({
    "/api/image2cad/v1/image/segment", "/api/image2cad/v1/video/upload", "/api/image2cad/v1/video/segment",
    "/api/image2cad/v1/video/propagate", "/api/image2cad/v1/video/preview",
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


def validate_multi_image_fixture(archive, selection, *, video=False):
    """Validate Workbench-owned bundle; a synthetic fixture, never SAM3D fusion."""
    from workshop_api.generation_input import strict_json

    meta = strict_json(selection)
    required = {"propagationId", "width", "height", "frameCount", "views"} if video else {"views"}
    if not isinstance(meta, dict) or set(meta) != required or not isinstance(meta["views"], list):
        raise ValueError("Invalid fixture multi-image metadata")
    views = meta["views"]
    if not (len(views) == 16 if video else 2 <= len(views) <= 16):
        raise ValueError("Invalid fixture view count")
    if video and (not uuid_ok(meta["propagationId"]) or type(meta["frameCount"]) is not int
                  or not 16 <= meta["frameCount"] <= 18000
                  or any(type(meta[k]) is not int or not 1 <= meta[k] <= 512 for k in ("width", "height"))):
        raise ValueError("Invalid fixture video frame metadata")
    seen = set()
    previous = (-1, -1)
    total = pixels = 0
    with ZipFile(io.BytesIO(archive)) as z:
        entries = z.infolist()
        if len(entries) != len(views) or z.comment:
            raise ValueError("Invalid fixture archive members")
        for index, (entry, view) in enumerate(zip(entries, views)):
            required_view = {"fileName", "mediaSha256", "maskBase64"} | ({"frameIndex", "ptsUs"} if video else {"width", "height"})
            if not isinstance(view, dict) or set(view) != required_view:
                raise ValueError("Invalid fixture view")
            if video:
                if (type(view["frameIndex"]) is not int or not previous[0] < view["frameIndex"] < meta["frameCount"]
                    or type(view["ptsUs"]) is not int or not previous[1] < view["ptsUs"] <= 180_000_000):
                    raise ValueError("Invalid fixture selected frame")
                previous = (view["frameIndex"], view["ptsUs"])
                view = {**view, "width":meta["width"], "height":meta["height"]}
            if (entry.filename != view["fileName"] or entry.filename not in (f"{index:03}.jpg", f"{index:03}.png")
                    or entry.compress_type != ZIP_STORED or entry.flag_bits & 1
                    or not 0 < entry.file_size <= (MAX_FIXTURE_BYTES if video else MAX_PHOTO_BYTES) or entry.compress_size != entry.file_size):
                raise ValueError("Invalid fixture entry")
            total += entry.file_size
            raw = z.read(entry)
            sha = digest(raw)
            if total > (MAX_VIDEO_FRAME_BUNDLE if video else MAX_MULTI_PHOTO_BYTES) or sha != view["mediaSha256"] or (not video and sha in seen):
                raise ValueError("Invalid fixture image digest")
            seen.add(sha)
            with Image.open(io.BytesIO(raw)) as im:
                expected_format = "JPEG" if entry.filename.endswith(".jpg") else "PNG"
                if im.format != expected_format or getattr(im, "is_animated", False) or (video and im.mode != "RGB"):
                    raise ValueError("Invalid fixture image format")
                if not 1 <= im.width <= 512 or not 1 <= im.height <= 512:
                    raise ValueError("Fixture image dimensions exceed bounds")
                im.verify()
            with Image.open(io.BytesIO(raw)) as im:
                if video and im.getexif().get(274,1) != 1:
                    raise ValueError("Unexpected fixture frame orientation")
                corrected = ImageOps.exif_transpose(im)
                corrected.load()
                if (type(view["width"]) is not int or type(view["height"]) is not int
                        or corrected.size != (view["width"], view["height"])):
                    raise ValueError("Invalid fixture dimensions")
                pixels += corrected.width * corrected.height
                if pixels > 16 * 512**2:
                    raise ValueError("Fixture image pixel budget exceeded")
            if not isinstance(view["maskBase64"], str) or len(view["maskBase64"]) > 2796204:
                raise ValueError("Invalid fixture mask size")
            mask_raw = base64.b64decode(view["maskBase64"], validate=True)
            if not 0 < len(mask_raw) <= MAX_FIXTURE_BYTES:
                raise ValueError("Invalid fixture mask bytes")
            with Image.open(io.BytesIO(mask_raw)) as im:
                if im.format != "PNG" or im.mode != "L" or im.size != (view["width"], view["height"]) or getattr(im, "is_animated", False):
                    raise ValueError("Invalid fixture mask format")
                im.verify()
            with Image.open(io.BytesIO(mask_raw)) as im:
                counts = im.histogram()
                if not counts[255] or sum(counts[1:255]):
                    raise ValueError("Invalid fixture binary mask")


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



def fixture_video_verifier():
    # Only the OAuth2 fixture image contains the adapter and PyJWT dependency.
    # Reuse exactly the validated Dex ID token claims used by the Workbench API.
    from oauth2.workshop_fixture_identity import factory

    return factory()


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

    executions = {}
    lock = threading.Lock()
    # Image2CAD permits one GPU generation per pod; Text fixture caps only its own test resources.
    slots = threading.BoundedSemaphore(1 if scope == "image" else 2)
    # Independent per-replica interactive capacity. This gate is not the
    # reconstruction permit/claim path and must never publish partial work.
    interactive_slots = threading.BoundedSemaphore(2)
    failed_prompts: set[str] = set()

    def no_browser_credentials(request):
        is_a = scope == "image" and request.url.path in PUBLIC_A_ROUTES
        # OAuth2 Proxy forwards its signed-in session cookie and Authorization to A.
        # Image segmentation is unchanged. Video additionally verifies the proxy identity.
        # Never persist or forward the Authorization or Cookie headers.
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
                inp = body["input"]
                video = body["sourceType"] == "video"
                multi = inp["mediaKey"].endswith(".zip")
                if video and not multi:
                    raise ValueError("Legacy original movie input unsupported")
                fetched = {}
                for role in ("media", "selection"):
                    if multi:
                        limit = ((MAX_VIDEO_FRAME_BUNDLE + 64 * 1024 if video else MAX_MULTI_FIXTURE_BYTES) if role == "media" else MAX_MULTI_SELECTION_FIXTURE_BYTES)
                    elif body["sourceType"] == "image":
                        limit = MAX_PHOTO_BYTES if role == "media" else MAX_IMAGE_SELECTION_FIXTURE_BYTES
                    response = s3.get_object(Bucket=bucket, Key=inp[role + "Key"])
                    with response["Body"] as stream:
                        raw = stream.read(limit + 1)
                    if len(raw) > limit or digest(raw) != inp[role + "Sha256"]:
                        raise RuntimeError("Fixture input digest mismatch")
                    fetched[role] = raw
                if multi:
                    validate_multi_image_fixture(fetched["media"], fetched["selection"], video=video)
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
        limit = MAX_PHOTO_BYTES if "points" in fields else MAX_FIXTURE_BYTES
        async with request.form(max_files=2, max_fields=3, max_part_size=65536) as form:
            if set(form) != set(fields) or len(form.multi_items()) != len(fields):
                raise ValueError("Invalid multipart fields")
            if not no_browser_credentials(request) or not uuid_ok(form["requestId"]):
                raise ValueError("Unexpected credentials or requestId")
            file = form["file"]
            if (
                not isinstance(file, UploadFile)
                or not file.size
                or file.size > limit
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
            raw = await file.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Fixture upload too large")
            return form["requestId"], points, raw

    def image_mask(raw):
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in {"PNG", "JPEG"} or getattr(img, "n_frames", 1) != 1:
                raise ValueError("Unsupported image")
            if not 1 <= img.width <= 1024 or not 1 <= img.height <= 1024:
                raise ValueError("Image dimensions exceed synthetic bounds")
            oriented = ImageOps.exif_transpose(img)
            width, height = oriented.size
        return {"width": width, "height": height, "maskBase64": mask(width, height)}

    @app.post("/api/image2cad/v1/image/segment")
    async def image_segment(request: Request):
        if not no_browser_credentials(request):
            return failure(422, "Unexpected credentials.")
        if not interactive_slots.acquire(blocking=False):
            # Admission refused: no body parsing, mask compute, or state write.
            return failure(429, "Image2CAD busy.")
        try:
            _rid, _points, raw = await form_input(request, ("requestId", "points", "file"))
            return success(await run_in_threadpool(image_mask, raw))
        except Exception:
            return failure(
                422, "Synthetic fixture requires a small valid image and positive point."
            )
        finally:
            interactive_slots.release()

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
            # Bounded count; the fixture retains the source in shared MinIO, not local memory.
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

    # This verifier is required only in the real OAuth2 Compose overlay. The
    # non-OAuth local fixture has exactly one development-only synthetic actor;
    # it never attributes identity based on caller-controlled headers.
    verifier = (
        fixture_video_verifier()
        if os.getenv("WORKSHOP_OAUTH2_FIXTURE") == "1"
        else None
    )
    # Upload retains their own ordinary transport/control errors;
    # they never emit the automatic interactive BUSY retry signal.
    video_control_slots = threading.BoundedSemaphore(2)

    class VideoError(Exception):
        def __init__(self, code, message):
            self.code, self.message = code, message

    def invalid():
        return VideoError(422, "Invalid synthetic video request.")

    def gone():
        return VideoError(410, "Synthetic video source expired.")

    async def video_owner(request):
        if not no_browser_credentials(request):
            raise invalid()
        if verifier is not None:
            auth = request.headers.getlist("authorization")
            if len(auth) != 1 or not auth[0].startswith("Bearer ") or len(auth[0]) > 16384:
                raise VideoError(403, "Verified video identity required.")
            claims = await verifier(auth[0][7:])
            if claims is None or not claims.user_id:
                raise VideoError(403, "Verified video identity required.")
            owner = claims.user_id
        elif os.getenv("WORKSHOP_ENV") == "development":
            owner = "isolated-fixture:single-synthetic-actor"
        else:
            raise VideoError(403, "Verified video identity required.")
        return digest(owner.encode("utf-8"))

    async def video_json(request):
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > MAX_VIDEO_JSON:
                raise invalid()
            raw.extend(part)
        try:
            from workshop_api.generation_input import strict_json

            body = strict_json(bytes(raw))
        except Exception:
            raise invalid() from None
        if not isinstance(body, dict):
            raise invalid()
        return body

    def load_bytes(key, limit):
        try:
            response = s3.get_object(Bucket=bucket, Key=key)
            with response["Body"] as stream:
                raw = stream.read(limit + 1)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "404", "NotFound"}:
                return None
            raise
        if len(raw) > limit:
            raise VideoError(503, "Synthetic video artifact exceeds storage bounds.")
        return raw

    def get_json(key, limit=MAX_VIDEO_JSON):
        raw = load_bytes(key, limit)
        try:
            return json.loads(raw) if raw is not None else None
        except (ValueError, UnicodeError):
            raise VideoError(503, "Synthetic video metadata unavailable.") from None

    def create(key, raw, mime="application/json"):
        # Conditional publication. Neither a HEAD followed by overwrite nor a
        # process-local cache can establish authoritative state across replicas.
        try:
            s3.put_object(Bucket=bucket, Key=key, Body=raw, ContentType=mime, IfNoneMatch="*")
            return True
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"PreconditionFailed", "412"}:
                return False
            # Conflict is retryable, not proof that another write committed.
            raise

    def prefix(video_id):
        return VIDEO_PREFIX + digest(video_id.encode("ascii")) + "/"

    def video_source(owner, video_id, *, minimum_remaining=timedelta()):
        if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
            raise invalid()
        base = prefix(video_id)
        state = get_json(base + "source.json")
        if (
            state is None
            or state["owner"] != owner
            or datetime.fromisoformat(state["data"]["expiresAt"]) <= datetime.now(timezone.utc) + minimum_remaining
        ):
            raise gone()
        return state

    def read_source(state):
        raw = load_bytes(prefix(state["data"]["videoId"]) + "source.mp4", MAX_FIXTURE_BYTES)
        if raw is None or digest(raw) != state["mediaSha256"]:
            raise VideoError(503, "Synthetic video source unavailable.")
        # Synthetic processing uses decoded metadata; the real provider decodes
        # this immutable media to rebuild model state on any available Pod.
        return raw

    def validate_prompts(prompts, frame_count, focus=None):
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= 64:
            raise invalid()
        previous = -1
        seen_focus = False
        for entry in prompts:
            if not isinstance(entry, dict) or set(entry) != {"frameIndex", "points"}:
                raise invalid()
            index = entry["frameIndex"]
            if (
                type(index) is not int
                or not previous < index < frame_count
                or not valid_points(entry["points"])
            ):
                raise invalid()
            previous = index
            seen_focus |= index == focus
        if focus is not None and not seen_focus:
            raise invalid()

    def frame(data, index, mask_base64):
        return {
            "frameIndex": index,
            "ptsUs": data["framePtsUs"][index],
            "maskBase64": mask_base64,
        }

    def upload(owner, rid, raw):
        # Per-owner request receipt is immutable. A losing candidate is never
        # reachable through the winning receipt; the disposable fixture bucket
        # is removed at teardown (production must configure a bounded lifecycle).
        receipt_key = VIDEO_PREFIX + "uploads/" + owner + "/" + rid + ".json"
        fingerprint = digest(raw)

        def replay(receipt):
            if receipt["mediaSha256"] != fingerprint:
                raise VideoError(409, "Synthetic video request changed.")
            return video_source(owner, receipt["videoId"])["data"]

        previous = get_json(receipt_key)
        if previous is not None:
            return replay(previous)
        try:
            data = probe_video(raw)
        except Exception:
            # Only media probing is inside this handler; S3 failures are never
            # mislabeled as invalid media.
            raise VideoError(422, "Synthetic fixture supports small MP4 up to 300 frames.") from None
        video_id = secrets.token_urlsafe(24)
        expiry = datetime.now(timezone.utc) + SOURCE_TTL
        data.update(videoId=video_id, expiresAt=expiry.isoformat().replace("+00:00", "Z"))
        state = {"owner": owner, "mediaSha256": fingerprint, "data": data}
        base = prefix(video_id)
        if not create(base + "source.mp4", raw, "video/mp4") or not create(
            base + "source.json", json_bytes(state)
        ):
            raise VideoError(503, "Synthetic video allocation conflict.")
        receipt = {"videoId": video_id, "mediaSha256": fingerprint}
        if create(receipt_key, json_bytes(receipt)):
            return data
        winner = get_json(receipt_key)
        if winner is None:
            raise VideoError(503, "Synthetic upload receipt unavailable.")
        return replay(winner)

    def segment(owner, body):
        if set(body) != {"videoId", "frameIndex", "prompts"}:
            raise invalid()
        state = video_source(owner, body["videoId"])
        data = state["data"]
        index = body["frameIndex"]
        if type(index) is not int or not 0 <= index < data["frameCount"]:
            raise invalid()
        validate_prompts(body["prompts"], data["frameCount"], focus=index)
        video_source(owner, body["videoId"], minimum_remaining=timedelta(seconds=10))
        read_source(state)
        result = {
            "width": data["width"],
            "height": data["height"],
            "mask": frame(data, index, mask(data["width"], data["height"])),
        }
        video_source(owner, body["videoId"])
        return result

    def propagate(owner, body):
        if set(body) != {"requestId", "videoId", "prompts"} or not uuid_ok(body["requestId"]):
            raise invalid()
        video_id, rid = body["videoId"], body["requestId"]
        state = video_source(owner, video_id)
        data = state["data"]
        validate_prompts(body["prompts"], data["frameCount"])
        base = prefix(video_id)
        receipt_key = base + "requests/" + rid + ".json"
        fingerprint = digest(json_bytes(body["prompts"]))

        def replay(receipt):
            if receipt["promptSha256"] != fingerprint:
                raise VideoError(409, "Synthetic propagation request changed.")
            published = get_json(base + "results/" + receipt["propagationId"] + ".json",
                                 limit=MAX_VIDEO_PROPAGATION_RESPONSE)
            if published is None or published["requestId"] != rid:
                raise VideoError(503, "Synthetic propagation result unavailable.")
            video_source(owner, video_id)
            return published["result"]

        previous = get_json(receipt_key)
        if previous is not None:
            return replay(previous)
        video_source(owner, video_id, minimum_remaining=timedelta(seconds=120))
        raw = read_source(state)
        # Synthetic fixed mask; real provider reconstructs request-local tracking
        # state and streams the matching video overlay through an encoder.
        count = data["frameCount"]
        propagation_id = str(uuid4())
        mask_base64 = mask(data["width"], data["height"])
        result = {
            "propagationId": propagation_id,
            "frameCount": count,
            "validFrameCount": count,
            "canGenerate": count >= 16,
            "selected": [],
        }
        if count < 16:
            result["reasonCode"] = "INSUFFICIENT_VALID_FRAMES"
        # The fixture encodes a visibly tinted synthetic target, not SAM output.
        # A real provider must encode the actual per-frame overlays with true PTS.
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            movie = Path(directory) / "preview.mp4"
            source.write_bytes(raw)
            if count >= 16:
                # Decode only the selected source frames, not the colored
                # preview. Original corrected RGB pixels and PTS stay paired.
                indices = [i * (count - 1) // 15 for i in range(16)]
                expr = "+".join(f"eq(n\\,{i})" for i in indices)
                w, h = data["width"], data["height"]
                frame_bytes = w*h*3
                try:
                    decoded = subprocess.check_output([
                        "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                        "-f", "mov", "-enable_drefs", "0", "-i", str(source),
                        "-map", "0:v:0", "-an", "-vf", f"select={expr}",
                        "-frames:v", "16", "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
                        "-threads", "1", "-f", "rawvideo", "pipe:1",
                    ], timeout=30)
                    if len(decoded) != frame_bytes*16:
                        raise ValueError("Invalid extracted RGB frames")
                    total = 0
                    for n, index in enumerate(indices):
                        rgb = Image.frombytes("RGB",(w,h),decoded[n*frame_bytes:(n+1)*frame_bytes])
                        out = io.BytesIO()
                        rgb.save(out,format="PNG")
                        image = out.getvalue()
                        total += len(image)
                        if not 0 < len(image) <= MAX_FIXTURE_BYTES or total > MAX_VIDEO_FRAME_BUNDLE:
                            raise ValueError("Frame image exceeds size budget")
                        result["selected"].append({
                            **frame(data,index,mask_base64),
                            "imageBase64":base64.b64encode(image).decode(),
                            "imageContentType":"image/png",
                        })
                except (OSError,ValueError,subprocess.SubprocessError):
                    raise VideoError(503,"Synthetic frame extraction failed.") from None
            pad = max(0, min(data["width"], data["height"]) // 8)
            try:
                subprocess.run([
                    "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                    "-f", "mov", "-enable_drefs", "0", "-i", str(source),
                    "-map", "0:v:0", "-an", "-vf",
                    f"drawbox=x={pad}:y={pad}:w=iw-{2 * pad}:h=ih-{2 * pad}:color=green@0.45:t=fill,"
                    "scale=trunc(iw*min(1\\,min(1280/iw\\,720/ih))/2)*2:trunc(ih*min(1\\,min(1280/iw\\,720/ih))/2)*2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1", "-bf", "0",
                    "-fps_mode", "passthrough", "-movflags", "+faststart", "-fs", str(MAX_PREVIEW_BYTES), str(movie),
                ], check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                encoded = movie.read_bytes()
                if not 0 < len(encoded) < MAX_PREVIEW_BYTES or encoded[4:8] != b"ftyp":
                    raise ValueError("invalid preview")
                timeline = probe_video(encoded)
                if timeline["frameCount"] != count or any(
                    abs(a - b) > 1000 for a, b in zip(timeline["framePtsUs"], data["framePtsUs"])
                ) or abs(timeline["durationUs"] - data["durationUs"]) > 1000:
                    raise ValueError("preview timeline changed")
            except (OSError, ValueError, subprocess.SubprocessError):
                raise VideoError(503, "Synthetic preview encoding failed.") from None
        if not create(base + "previews/" + propagation_id + ".mp4", encoded, "video/mp4"):
            raise VideoError(503, "Synthetic preview allocation conflict.")
        published = {"requestId": rid, "result": result, "previewBytes": len(encoded), "previewSha256": digest(encoded)}
        if len(json_bytes(published)) > MAX_VIDEO_PROPAGATION_RESPONSE:
            raise VideoError(422, "Synthetic frame response exceeds limit.")
        if not create(base + "results/" + propagation_id + ".json", json_bytes(published)):
            raise VideoError(503, "Synthetic result allocation conflict.")
        video_source(owner, video_id)
        receipt = {"propagationId": propagation_id, "promptSha256": fingerprint}
        if not create(receipt_key, json_bytes(receipt)):
            receipt = get_json(receipt_key)
            if receipt is None:
                raise VideoError(503, "Synthetic propagation receipt unavailable.")
        return replay(receipt)

    def preview(owner, body):
        if set(body) != {"videoId", "propagationId"} or not uuid_ok(body["propagationId"]):
            raise invalid()
        video_id, propagation_id = body["videoId"], body["propagationId"]
        video_source(owner, video_id)
        base = prefix(video_id)
        published = get_json(base + "results/" + propagation_id + ".json", limit=MAX_VIDEO_PROPAGATION_RESPONSE)
        if published is None:
            raise VideoError(404, "Synthetic propagation result not found.")
        receipt = get_json(base + "requests/" + published["requestId"] + ".json")
        if receipt is None or receipt["propagationId"] != propagation_id:
            raise VideoError(404, "Synthetic propagation result not found.")
        raw = load_bytes(base + "previews/" + propagation_id + ".mp4", MAX_PREVIEW_BYTES)
        if (raw is None or raw[4:8] != b"ftyp" or len(raw) != published["previewBytes"]
                or digest(raw) != published["previewSha256"]):
            raise VideoError(503, "Synthetic propagation preview unavailable.")
        video_source(owner, video_id)
        return Response(raw, media_type="video/mp4", headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })

    async def video_operation(request, operation, *, interactive=False, multipart=False):
        try:
            owner = await video_owner(request)
            admission = interactive_slots if interactive else video_control_slots
            if not admission.acquire(blocking=False):
                if interactive:
                    # No operation admitted; do not read source, compute or
                    # create a request receipt before returning this signal.
                    raise VideoError(429, "Image2CAD busy.")
                raise VideoError(503, "Synthetic video control capacity unavailable.")
            try:
                if multipart:
                    try:
                        rid, _, raw = await form_input(request, ("requestId", "file"))
                    except Exception:
                        raise invalid() from None
                    result = await run_in_threadpool(operation, owner, rid, raw)
                else:
                    body = await video_json(request)
                    result = await run_in_threadpool(operation, owner, body)
            finally:
                admission.release()
            return result if isinstance(result, Response) else success(result)
        except VideoError as exc:
            if exc.code == 403:
                return JSONResponse(failure(exc.code, exc.message), status_code=403)
            return failure(exc.code, exc.message)
        except (BotoCoreError, ClientError, OSError):
            return failure(503, "Synthetic video storage unavailable.")

    @app.post("/api/image2cad/v1/video/upload")
    async def video_upload(request: Request):
        return await video_operation(request, upload, multipart=True)

    @app.post("/api/image2cad/v1/video/segment")
    async def video_segment(request: Request):
        return await video_operation(request, segment, interactive=True)

    @app.post("/api/image2cad/v1/video/propagate")
    async def video_propagate(request: Request):
        return await video_operation(request, propagate, interactive=True)

    @app.post("/api/image2cad/v1/video/preview")
    async def video_preview(request: Request):
        return await video_operation(request, preview, interactive=True)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope", choices=("image", "text"), required=True)
    args = parser.parse_args()
    uvicorn.run(
        make_app(args.scope), host="0.0.0.0", port=8080, access_log=False, proxy_headers=False
    )
