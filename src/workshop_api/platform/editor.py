"""Protected import/editor routes and atomic manifest replacement for V2.4."""

import asyncio
import base64
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from anyio import CapacityLimiter, WouldBlock, move_on_after, to_thread
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import Field, StrictBool, StrictFloat, StrictInt
from sqlalchemy import text

from workshop_api.preview_views import PREVIEW_VIEWS
from workshop_api.render_client_v1 import RenderPickMiss, render_deadline, render_foreground
from workshop_api.render_response import validate_render_data
from workshop_api.robot_library_import import (
    InvalidRobotUpload,
    RenderRobotUploadValidator,
    _detect,
    verify_catalog_png,
)
from workshop_api.runtime_policy import read_editor_timeout

from . import file_ops
from .creation import (
    _stock_options,
    assert_creation,
    base_root,
    claim_creation,
    fail_creation,
    heartbeat_creation,
)
from .identity import (
    Principal,
    fresh_identity,
    recheck_admin,
    recheck_workspace,
    require_admin,
    require_workspace,
)
from .metadata import (
    MODEL_LIMIT,
    PNG_LIMIT,
    VIEWS,
    AssetAddress,
    Body,
    _metadata,
    library_instance_resize_allowed,
    _png,
    _reference,
    assert_name_available,
    asset_row,
    failure,
    fingerprint,
    get_verified,
    jsonstr,
    lock_names,
    normalized_name,
    success,
)

MIME = {
    "glb": "model/gltf-binary",
    "urdf": "application/xml",
    "zip": "application/zip",
    "7z": "application/x-7z-compressed",
    "assembly_json": "application/json",
}
HEX = re.compile(r"^[a-f0-9]{64}$")
ASSET_NS = uuid5(NAMESPACE_URL, "robotic_workshop:asset:create:v23")

EXACT_EXPORT_LIMITS = {
    "Scene triangle budget exceeded",
    "Triangle budget exceeded",
    "Scene texture pixel budget exceeded",
    "Scene vertex or visual budget exceeded",
    "GLB texture budget exceeded",
    "Derived GLB exceeds 32 MiB limit",
    "GLB decoded preview exceeds the safe rendering resource budget.",
}


def exact_capacity(exc):
    return (
        exc.status_code == 422
        and isinstance(exc.detail, str)
        and exc.detail in EXACT_EXPORT_LIMITS
    )


def exact_resize_fallback(exc):
    # Valid preview + original bytes + logical transform remain authoritative.
    # A material-preserving resize can be impossible in the core GLB output
    # format; never reject valid source or silently discard its material data.
    return exact_capacity(exc) or (
        exc.status_code == 422
        and exc.detail == "GLB exact resize would discard original material data."
    )


def detect_upload(data):
    try:
        return _detect(data)
    except InvalidRobotUpload as exc:
        failure(422, str(exc))


async def retire_on_failure(db, claim):
    # Request cancellation or an uncertain DB response must not trigger deletion.
    # A successful commit clears ownership, so this cleanup then becomes a no-op.
    try:
        await asyncio.shield(fail_creation(db, claim))
    except BaseException:
        # Process interruption/DB outage is recovered by the stale-owner sweeper.
        pass


def _id(namespace, *parts):
    return uuid5(namespace, jsonstr(parts))


def render_cache_scope(team_id):
    """Private Render cache requires UUID; derive a namespace, never a DB identity."""
    return str(uuid5(NAMESPACE_URL, "workbench-render-cache:" + str(team_id)))


def _root(p, ident):
    # Stable date derives from UTC+08 first operation. Reservation before object I/O
    # records actual key; never recompute a persisted last-day key on retry.
    date = datetime.now(timezone(timedelta(hours=8))).strftime("%Y/%m/%d")
    return f"robotic_workshop/3d_workbench/{p.team_id}/{date}/assets/{ident}"


def _keys(prefix, fmt, view_names=VIEWS):
    suffix = "assembly.json" if fmt == "assembly_json" else "model." + fmt
    return prefix + "/" + suffix, {v: prefix + "/previews/" + v + ".png" for v in view_names}


def _check_render_deadline():
    deadline = render_deadline.get()
    if deadline is not None and monotonic() >= deadline:
        failure(503, "The rendering operation timed out.")


async def _put(storage, bucket, key, data, mime):
    _check_render_deadline()
    if storage is None:
        failure(503, "Object storage is not configured.")
    sha = hashlib.sha256(data).hexdigest()
    try:
        etag = await storage.put_bytes(bucket, key, data, mime)
        checked = await storage.verify(bucket, key, sha, len(data), mime)
    except ValueError:
        failure(409, "An immutable object has conflicting content.")
    except (OSError, TimeoutError, FileNotFoundError):
        failure(503, "Object storage is temporarily unavailable.")
    _check_render_deadline()
    if not isinstance(checked, str) or not checked or etag != checked:
        failure(502, "Stored object could not be verified.")
    return {"key": key, "bytes": len(data), "sha256": sha, "contentType": mime, "etag": checked}


async def _write_set(
    storage, bucket, prefix, fmt, raw, views, extra=(), guard=None, view_names=VIEWS
):
    model_key, view_keys = _keys(prefix, fmt, view_names)
    if set(views) != set(view_names):
        failure(502, "Incomplete model preview set.")
    if guard:
        await guard(model_key)
    manifest = {"model": await _put(storage, bucket, model_key, raw, MIME[fmt])}
    for v in view_names:
        if guard:
            await guard(view_keys[v])
        manifest[v] = await _put(storage, bucket, view_keys[v], views[v], "image/png")
    extras = []
    for role, filename, data, mime in extra:
        if guard:
            await guard(prefix + "/" + filename)
        desc = await _put(storage, bucket, prefix + "/" + filename, data, mime)
        extras.append({**desc, "role": role})
    return model_key, view_keys, manifest, extras


def _canonical_manifest(manifest, extras, dependencies):
    return {
        "model": manifest["model"],
        "views": {key: value for key, value in manifest.items() if key != "model"},
        "extras": extras,
        "dependencies": dependencies,
    }


def _model_properties(meta, scale=(1, 1, 1), joints=None):
    return {**meta, "scaleXYZ": list(scale), "jointPreset": joints or {}}


async def _read_upload(file, expected):
    if not HEX.fullmatch(expected):
        failure(422, "Invalid media SHA-256.")
    data = await file.read(MODEL_LIMIT + 1)
    if not 0 < len(data) <= MODEL_LIMIT:
        failure(413, "The file exceeds the 32 MiB upload limit.")
    if hashlib.sha256(data).hexdigest() != expected:
        failure(422, "The file checksum does not match.")
    return data


def display_stats(data):
    names = ("approximate", "originalTriangles", "renderedTriangles")
    if not any(k in data for k in names):
        return {}
    if (
        type(data.get("approximate")) is not bool
        or type(data.get("originalTriangles")) is not int
        or type(data.get("renderedTriangles")) is not int
        or not 0 < data["renderedTriangles"] <= min(data["originalTriangles"], 1_000_000)
        or not 0 < data["originalTriangles"] <= 3_000_000
        or data["approximate"] != (data["renderedTriangles"] < data["originalTriangles"])
    ):
        failure(502, "The rendering service returned invalid display metadata.")
    return {k: data[k] for k in names}


def _meta(v):
    try:
        meta = json.loads(v.metadata_json)
        dims = meta["dimensions_mm"]
        if len(dims) != 3 or not all(
            type(x) in (int, float) and math.isfinite(x) and x > 0 for x in dims
        ):
            raise ValueError
        return {
            "dimensionsMm": dims,
            "baseDimensionsMm": dims,
            "rig": meta.get("rig"),
            "calibrated": False,
            **display_stats(meta),
        }
    except (ValueError, KeyError, TypeError):
        failure(502, "The rendering service returned invalid model metadata.")


def _views(data, view_names=VIEWS):
    try:
        if set(data["views"]) != set(view_names):
            raise ValueError
        result = {v: base64.b64decode(data["views"][v], validate=True) for v in view_names}
        for png in result.values():
            if len(png) > PNG_LIMIT:
                raise ValueError
            if view_names == PREVIEW_VIEWS:
                # Static preview dimensions and PNG modes are independent of
                # the calibrated editor viewport; still reject malformed/empty responses.
                verify_catalog_png(png)
            else:
                _png(png, False)
        return result
    except (KeyError, TypeError, ValueError):
        failure(502, "The rendering service returned invalid previews.")


class Pin(Body):
    assemblyId: UUID
    instanceId: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


class Instance(Body):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    assetId: UUID
    assetRevision: StrictInt = Field(ge=0, le=2**53 - 1)
    name: str = Field(default="", max_length=137)
    positionMm: tuple[StrictFloat, StrictFloat, StrictFloat] = (0, 0, 0)
    rotationDeg: tuple[StrictFloat, StrictFloat, StrictFloat] = (0, 0, 0)
    dimensionsMm: tuple[StrictFloat, StrictFloat, StrictFloat] | None = None
    joints: dict[str, StrictFloat] = Field(default_factory=dict, max_length=256)
    parentId: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$|^$")
    linkId: str | None = Field(default=None, max_length=255)
    pin: Pin | None = None


class Scene(Body):
    schemaVersion: Literal[1] = 1
    instances: list[Instance] = Field(max_length=24)


class Frame(Body):
    draftId: UUID | None = None
    draftRevision: StrictInt | None = Field(default=None, ge=0, le=2**53 - 1)
    frameSeq: StrictInt = Field(ge=0, le=2**53 - 1)
    viewport: tuple[Annotated[StrictInt, Field(ge=64, le=1600)],
                    Annotated[StrictInt, Field(ge=64, le=1600)]] = Field(
        default=(1000, 700),
        description="[width,height] raster pixels; product <=700000; replay the displayed viewport for pick/measure.",
    )
    scene: Scene
    view: Literal["iso", "front", "back", "left", "right", "top", "bottom", "orbit"] = "iso"
    azimuth: StrictFloat = Field(default=0, ge=-360, le=360)
    elevation: StrictFloat = Field(default=0, ge=-89.99, le=89.99)
    spanMm: StrictFloat = Field(default=0, ge=0, le=10_000_000)
    centerMm: tuple[StrictFloat, StrictFloat, StrictFloat] = (0, 0, 0)
    selected: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    points: list[tuple[StrictFloat, StrictFloat]] = Field(default_factory=list, max_length=2)
    interactive: StrictBool = False
    exactDisplay: StrictBool = False


class Save(Body):
    kind: Literal["single", "assembly"]
    id: UUID | None = None
    expectedRevision: StrictInt | None = Field(default=None, ge=0, le=2**53 - 1)
    requestId: UUID
    name: str | None = Field(default=None, min_length=1, max_length=128)
    scene: Scene


def _scene_check(scene):
    ids = {n.id for n in scene.instances}
    if len(ids) != len(scene.instances) or not ids:
        failure(422, "The scene is empty or contains duplicate instances.")
    byid = {n.id: n for n in scene.instances}
    for n in scene.instances:
        if bool(n.parentId) != bool(n.linkId) or n.parentId and n.parentId not in ids:
            failure(422, "Invalid scene attachment.")
        seen = {n.id}
        current = n
        while current.parentId:
            if current.parentId in seen:
                failure(422, "Assembly attachments contain a cycle.")
            seen.add(current.parentId)
            current = byid[current.parentId]
        if (n.linkId and any(ord(c) < 32 or ord(c) == 127 for c in n.linkId)) or any(
            not key
            or len(key) > 255
            or any(ord(c) < 32 or ord(c) == 127 for c in key)
            or abs(value) > 1_000_000
            for key, value in n.joints.items()
        ):
            failure(422, "Invalid native link or joint values.")
        if any(abs(v) > 100000 for v in n.positionMm + n.rotationDeg):
            failure(422, "Scene transform is out of range.")
        if n.dimensionsMm and any(not 0.01 <= v <= 100000 for v in n.dimensionsMm):
            failure(422, "Dimensions are out of range.")


def _check_frame_input(body):
    width, height = body.viewport
    if width * height > 700_000:
        failure(422, "Invalid frame viewport.")
    if (body.draftId is None) != (body.draftRevision is None):
        failure(422, "Draft ID and revision must be supplied together.")
    if any(not 0 <= x <= 1 for point in body.points for x in point):
        failure(422, "Invalid pick coordinates.")
    if any(abs(x) > 10_000_000 for x in body.centerMm) or (0 < body.spanMm < 0.01):
        failure(422, "Invalid camera center or span.")
    if body.points and (
        body.exactDisplay or body.spanMm == 0 or "centerMm" not in body.model_fields_set
    ):
        failure(422, "Precision selection requires the current rendered camera.")
    if body.selected and body.selected not in {n.id for n in body.scene.instances}:
        failure(422, "Selected model is not in the scene.")


def create_editor_router(
    db, identity, storage, renderer, *, seven_views=False, strict_render=None
):
    preview_names = PREVIEW_VIEWS if seven_views else VIEWS
    preview_action = "preview-views" if seven_views else "preview-six"
    router = APIRouter(prefix="/api/workbench/v1")
    reader = identity.resolve if hasattr(identity, "resolve") else identity
    capacity = CapacityLimiter(2)
    # Bound source downloads/metadata/render calls together, not just the final
    # private HTTP call. Dependencies hold the slot for the entire route.
    render_io_slots = CapacityLimiter(2)
    foreground_waiters = CapacityLimiter(2)
    strict_wire = (
        bool(getattr(renderer, "strict", False)) if strict_render is None else strict_render
    )

    async def acquire_render_io(request: Request, _principal: Principal = Depends(reader)):
        # Save/import use a bounded longer budget than interactive frame/open.
        foreground = request.url.path.endswith(("/save", "/import", "/upload"))
        async with db.transaction() as tx:
            budget = await read_editor_timeout(tx, foreground=foreground)
        deadline = monotonic() + budget
        token = render_deadline.set(deadline)
        priority_token = render_foreground.set(foreground)
        acquired = False
        try:
            try:
                render_io_slots.acquire_nowait()
                acquired = True
            except WouldBlock:
                if foreground:
                    # Bound both queued request bodies and wall time. No DB
                    # transaction, source loading, or object writes have started.
                    try:
                        foreground_waiters.acquire_nowait()
                    except WouldBlock:
                        pass
                    else:
                        try:
                            with move_on_after(2):
                                await render_io_slots.acquire()
                                acquired = True
                        finally:
                            foreground_waiters.release()
                if not acquired:
                    raise HTTPException(
                        503,
                        "Rendering service busy. Try again later.",
                        headers={"Retry-After": "1"},
                    )
            yield
        finally:
            if acquired:
                render_io_slots.release()
            render_foreground.reset(priority_token)
            render_deadline.reset(token)

    async def load_verified(*args, **kwargs):
        _check_render_deadline()
        data = await get_verified(*args, **kwargs)
        _check_render_deadline()
        return data

    validator = (
        RenderRobotUploadValidator(renderer, display_proxy=True, seven_views=seven_views)
        if renderer is not None
        else None
    )

    async def render(action, files, **opts):
        _check_render_deadline()
        if renderer is None:
            failure(503, "Rendering service is not configured.")
        result = await to_thread.run_sync(
            lambda: renderer.call(action, files, **opts), limiter=capacity
        )
        _check_render_deadline()
        return result

    async def validate_upload(data, cache_scope=None, *, catalog_quality=False):
        if validator is None:
            failure(503, "Rendering service is not configured.")
        try:
            return await validator.validate(
                data, cache_scope=cache_scope, catalog_quality=catalog_quality
            )
        except InvalidRobotUpload as e:
            failure(422, str(e))

    @router.post("/library/upload", dependencies=[Depends(acquire_render_io)])
    async def library_upload(
        request: Request,
        file: UploadFile = File(),
        name: str = Form(max_length=256),
        vendorId: UUID = Form(),
        categoryId: UUID = Form(),
        requestId: UUID = Form(),
        mediaSha256: str = Form(max_length=64),
        referenceUrl: str | None = Form(default=None, max_length=2048),
        assetType: Literal["robot", "fab_static"] = Form(default="robot"),
        p: Principal = Depends(reader),
    ):
        require_admin(p, write=True)
        name = normalized_name(name, limit=256)
        ref = _reference(referenceUrl)
        data = await _read_upload(file, mediaSha256)
        if storage is None:
            failure(503, "Object storage is not configured.")
        fmt = detect_upload(data)
        if assetType == "fab_static" and fmt != "glb":
            failure(422, "Fab environment components must be static GLB models.")
        # Default robot request retains the historical digest for existing
        # idempotent replays. An explicit fab_static upload binds its type.
        fingerprint_input = [p.nt, name, str(vendorId), str(categoryId), mediaSha256, ref]
        if assetType != "robot":
            fingerprint_input.append(assetType)
        digest = hashlib.sha256(jsonstr(fingerprint_input).encode()).hexdigest()
        ident = _id(ASSET_NS, "library", p.nt, str(requestId))
        claim, replay = await claim_creation(
            db,
            p,
            kind="stock",
            ident=ident,
            request_id=requestId,
            fingerprint=digest,
            bucket=storage.bucket,
            name=name,
            fmt=fmt,
            vendor_id=vendorId,
            category_id=categoryId,
            reference_url=ref,
            asset_type=assetType,
            view_names=preview_names,
        )
        if replay is not None:
            return success(replay)

        async def guard(key=None):
            await heartbeat_creation(db, claim, key)

        try:
            await guard()
            v = await validate_upload(data, catalog_quality=True)
            validated_meta = _meta(v)
            if v.file_format != fmt:
                failure(422, "The model format has changed.")
            additions = [("metadata", "metadata.json", v.metadata_json, "application/json")]
            if v.render_glb:
                additions.append(("derived_glb", "render.glb", v.render_glb, MIME["glb"]))
            model, views, manifest, extras = await _write_set(
                storage,
                claim.bucket,
                claim.prefix,
                fmt,
                data,
                v.png_previews,
                additions,
                guard=guard,
                view_names=preview_names,
            )
            for desc in extras:
                if desc.get("role") == "metadata":
                    desc.update(display_stats(validated_meta))
            p = await fresh_identity(identity, request, p, admin=True)
            async with db.transaction() as s:
                await recheck_admin(s, p, write=True)
                await assert_creation(s, claim)
                await _stock_options(s, vendorId, categoryId)
                canonical = _canonical_manifest(manifest, extras, [])
                await s.execute(
                    text("""
                    UPDATE workbench.robot_library_assets SET status='unlisted',
                    file_manifest=CAST(:manifest AS jsonb),updated_at=clock_timestamp(),
                    updated_by=:actor WHERE id=:id
                """),
                    {"id": ident, "manifest": jsonstr(canonical), "actor": p.nt},
                )
                await file_ops.commit(s, claim, current=canonical)
            return success(
                {"id": str(ident), "revision": 0, "status": "unlisted", "ready": True}
            )
        except BaseException:
            await retire_on_failure(db, claim)
            raise

    @router.post("/asset/import", dependencies=[Depends(acquire_render_io)])
    async def team_import(
        request: Request,
        file: UploadFile = File(),
        name: str = Form(max_length=128),
        kind: Literal["single", "assembly"] = Form(),
        requestId: UUID = Form(),
        mediaSha256: str = Form(max_length=64),
        p: Principal = Depends(reader),
    ):
        workspace = require_workspace(p, write=True)
        label = kind.upper() + "-" + normalized_name(name, suffix=True)
        data = await _read_upload(file, mediaSha256)
        if storage is None:
            failure(503, "Object storage is not configured.")
        detected = detect_upload(data)
        digest = hashlib.sha256(
            jsonstr([p.nt, str(workspace), label, kind, mediaSha256]).encode()
        ).hexdigest()
        ident = _id(ASSET_NS, "team", str(workspace), p.nt, str(requestId))
        fmt = detected if kind == "single" else "assembly_json"
        claim, replay = await claim_creation(
            db,
            p,
            kind="team",
            ident=ident,
            request_id=requestId,
            fingerprint=digest,
            bucket=storage.bucket,
            name=label,
            fmt=fmt,
            asset_kind=kind,
            source="upload" if kind == "single" else "assembly",
            view_names=preview_names,
        )
        if replay is not None:
            return success(replay)

        async def guard(key=None):
            await heartbeat_creation(db, claim, key)

        try:
            await guard()
            v = await validate_upload(data, cache_scope=render_cache_scope(workspace))
            if v.file_format != detected:
                failure(422, "The model format has changed.")
            meta = _meta(v)
            deps = []
            if kind == "assembly":
                inst_id = _id(ASSET_NS, str(ident), "source").hex
                await guard(claim.prefix + "/dependencies/source." + v.file_format)
                dep = await _put(
                    storage,
                    claim.bucket,
                    claim.prefix + "/dependencies/source." + v.file_format,
                    data,
                    MIME[v.file_format],
                )
                deps = [
                    {
                        **dep,
                        "assetId": str(ident),
                        "assetRevision": 0,
                        "source": "workspace",
                        "format": v.file_format,
                        "instanceIds": [inst_id],
                        "metadata": meta,
                        "scale": [1, 1, 1],
                        "jointPreset": {},
                    }
                ]
                scene = {
                    "schemaVersion": 1,
                    "instances": [
                        {
                            "id": inst_id,
                            "assetId": str(ident),
                            "assetRevision": 0,
                            "name": label,
                            "positionMm": [0, 0, 0],
                            "rotationDeg": [0, 0, 0],
                            "joints": {},
                        }
                    ],
                }
                raw = jsonstr(scene).encode()
                additions = (
                    []
                    if meta.get("approximate")
                    else [("merged_glb", "render.glb", v.render_glb or data, MIME["glb"])]
                )
            else:
                raw = data
                additions = (
                    [("derived_glb", "render.glb", v.render_glb, MIME["glb"])]
                    if v.render_glb
                    else []
                )
            model, views, manifest, extras = await _write_set(
                storage,
                claim.bucket,
                claim.prefix,
                fmt,
                raw,
                v.png_previews,
                additions,
                guard=guard,
                view_names=preview_names,
            )
            p = await fresh_identity(identity, request, p, write=True)
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                await lock_names(s, workspace)
                await assert_creation(s, claim)
                await assert_name_available(s, workspace, label, skip=ident)
                canonical = _canonical_manifest(manifest, extras, deps)
                await s.execute(
                    text("""
                    UPDATE workbench.assets SET state='saved',file_manifest=CAST(:manifest AS jsonb),
                    model_properties=CAST(:props AS jsonb),updated_at=clock_timestamp(),
                    updated_by=:actor WHERE id=:id
                """),
                    {
                        "id": ident,
                        "manifest": jsonstr(canonical),
                        "props": jsonstr(_model_properties(meta)),
                        "actor": p.nt,
                    },
                )
                await file_ops.commit(s, claim, current=canonical)
            return success({"id": str(ident), "revision": 0})
        except BaseException:
            await retire_on_failure(db, claim)
            raise

    async def read_scene_row(p, ident, *, write=False):
        async with db.transaction() as s:
            await recheck_workspace(s, p, write=write)
            return await asset_row(s, p, ident, "workspace")

    async def source_meta(row, library, raw, workspace):
        meta = row.get("dimensions") or {}
        preset = row.get("joint_preset") or {}
        scale = row.get("scale_xyz") or [1, 1, 1]
        if library:
            extra = next((d for d in row["extra_files"] if d.get("role") == "metadata"), None)
            if extra:
                try:
                    m = json.loads(
                        await load_verified(
                            storage,
                            row["bucket"],
                            extra,
                            content_type="application/json",
                            limit=256 * 1024,
                        )
                    )
                    meta = {
                        "dimensionsMm": m["dimensions_mm"],
                        "baseDimensionsMm": m["dimensions_mm"],
                        "rig": m.get("rig"),
                        "calibrated": True,
                        **display_stats(m),
                    }
                except (ValueError, KeyError, TypeError):
                    failure(502, "Stored model metadata is invalid.")
        if "dimensionsMm" not in meta or "baseDimensionsMm" not in meta:
            # Geometry validation during user editor operation only, not AI generation.
            rig = None
            if row["format"] != "glb":
                rig = await render("rig", {"file": raw})
            node = {
                "id": "asset",
                "asset": "asset",
                "position": [0, 0, 0],
                "rotation": [0, 0, 0],
            }
            display = await render(
                "preview-six",
                {"asset": raw},
                nodes=[node],
                rigs=["asset"] if rig is not None else [],
                interactionProxy=True,
                cacheScope=render_cache_scope(workspace),
            )
            validate_render_data(
                "preview-six", display, interaction_proxy=True, strict=strict_wire
            )
            base = display["dimensionsMm"]
            meta = {
                "dimensionsMm": meta.get(
                    "dimensionsMm", [v * ratio for v, ratio in zip(base, scale, strict=True)]
                ),
                "baseDimensionsMm": base,
                "rig": rig,
                "calibrated": meta.get("calibrated", library),
                **display_stats(display),
            }
        if row["format"] != "glb":
            # Older generated rows may carry dimensions but lack rig metadata.
            # Recover controls from verified native source, never infer them.
            if not isinstance(meta.get("rig"), dict):
                meta = {**meta, "rig": await render("rig", {"file": raw})}
            validate_render_data("rig", meta["rig"], strict=strict_wire)
        if library:
            # Pin the type in the trusted dependency metadata. Historical
            # pins without a type stay fixed; no browser property grants it.
            meta["assetType"] = row.get("asset_type", "robot")
        return meta, preset, scale

    async def source(p, n):
        if n.pin:
            a = await read_scene_row(p, n.pin.assemblyId)
            if a["format"] != "assembly_json":
                failure(404, "Pinned assembly not found.")
            dep = next(
                (
                    d
                    for d in a["assembly_dependencies"]
                    if n.pin.instanceId in d.get("instanceIds", [])
                    and d.get("assetId") == str(n.assetId)
                    and d.get("assetRevision") == n.assetRevision
                ),
                None,
            )
            if not dep:
                failure(404, "Pinned model not found.")
            raw = await load_verified(
                storage, a["bucket"], dep, content_type=MIME[dep["format"]]
            )
            return (
                raw,
                dep["format"],
                dep["metadata"],
                dep["jointPreset"],
                dep["scale"],
                dep["source"] == "library",
                ("workspace", a["id"], a["revision"], dep),
            )
        async with db.transaction() as s:
            await recheck_workspace(s, p, write=False)
            try:
                row = await asset_row(s, p, n.assetId, "workspace")
            except HTTPException as e:
                if e.status_code != 404:
                    raise
                row = await asset_row(s, p, n.assetId, "library")
                library = True
            else:
                library = False
        if row["revision"] != n.assetRevision:
            failure(409, "The source model has changed. Refresh the model.")
        if row["format"] == "assembly_json":
            failure(422, "Open the assembly and add its component models.")
        raw = await load_verified(
            storage,
            row["bucket"],
            row["file_manifest"]["model"],
            content_type=MIME[row["format"]],
        )
        meta, preset, scale = await source_meta(row, library, raw, require_workspace(p))
        return (
            raw,
            row["format"],
            meta,
            preset,
            scale,
            library,
            (
                "library" if library else "workspace",
                row["id"],
                row["revision"],
                row["file_manifest"]["model"],
            ),
        )

    async def resolve(p, scene):
        _scene_check(scene)
        payloads, rigs, nodes, records, snapshots, wire_aliases = {}, [], [], {}, {}, {}
        for n in scene.instances:
            cache = (
                str(n.assetId),
                n.assetRevision,
                str(n.pin.assemblyId) if n.pin else "",
                n.pin.instanceId if n.pin else "",
            )
            alias = "src_" + hashlib.sha256(jsonstr(cache).encode()).hexdigest()[:24]
            if alias not in records:
                raw, fmt, meta, preset, base_scale, library, snapshot = await source(p, n)
                snapshots[alias] = snapshot
                # Authorization and verification occurred independently above.
                # Wire aliases may share equal bytes, but logical metadata stays separate.
                digest = hashlib.sha256(fmt.encode("ascii") + b"\x00")
                digest.update(raw)
                wire = "src_" + digest.hexdigest()[:60]
                if wire in payloads and payloads[wire] != raw:
                    failure(502, "A verified model identity is ambiguous.")
                if wire not in payloads:
                    payloads[wire] = raw
                    if fmt != "glb":
                        rigs.append(wire)
                    if sum(map(len, payloads.values())) > 64 * 1024**2:
                        failure(413, "The scene exceeds 64 MiB.")
                wire_aliases[alias] = wire
                raw = payloads[wire]
                records[alias] = {
                    "raw": raw,
                    "format": fmt,
                    "metadata": meta,
                    "jointPreset": preset,
                    "scale": base_scale,
                    "source": "library" if library else "workspace",
                    "assetId": str(n.assetId),
                    "assetRevision": n.assetRevision,
                    "instanceIds": [],
                }
            record = records[alias]
            record["instanceIds"].append(n.id)
            meta = record["metadata"]
            scale = record["scale"][:]
            if n.dimensionsMm:
                dims = meta["dimensionsMm"]
                base = meta.get("baseDimensionsMm")
                if (
                    not isinstance(base, list)
                    or len(base) != 3
                    or not all(
                        type(v) in (int, float) and math.isfinite(v) and v > 0 for v in base
                    )
                ):
                    failure(422, "Model calibration baseline is unavailable.")
                if (record["source"] == "library"
                    and not library_instance_resize_allowed(meta.get("assetType"), record["format"])
                    and any(abs(x - y) > 1e-4 for x, y in zip(n.dimensionsMm, dims))):
                    failure(403, "Standard library model dimensions cannot be changed.")
                if record["format"] == "glb":
                    scale = [x / y for x, y in zip(n.dimensionsMm, base)]
                else:
                    scale = [x / y for x, y in zip(n.dimensionsMm, base)]
                    if max(scale) - min(scale) > max(scale) * 1e-4:
                        failure(422, "Articulated models require uniform scale.")
            if not all(math.isfinite(x) and 1e-6 <= x <= 100000 for x in scale):
                failure(422, "Invalid scene scale.")
            joints = {**record["jointPreset"], **n.joints}
            rig = meta.get("rig") or {}
            controls = {x["name"]: x for x in rig.get("controls", [])}
            if any(
                k not in controls or not controls[k]["lower"] <= v <= controls[k]["upper"]
                for k, v in joints.items()
            ):
                failure(422, "A joint is unknown or outside its permitted range.")
            nodes.append(
                {
                    "id": n.id,
                    "asset": wire_aliases[alias],
                    "position": list(n.positionMm),
                    "rotation": list(n.rotationDeg),
                    "scale": scale,
                    "joints": joints,
                    "parentId": n.parentId or "",
                    "linkId": n.linkId or "",
                }
            )
        by_instance = {
            inst: record for record in records.values() for inst in record["instanceIds"]
        }
        for n in scene.instances:
            if n.parentId and n.linkId not in (
                (by_instance[n.parentId]["metadata"].get("rig") or {}).get("links", [])
            ):
                failure(422, "Invalid scene attachment link.")
        instance_sources = {
            instance_id: snapshots[alias]
            for alias, rec in records.items()
            for instance_id in rec["instanceIds"]
        }
        return payloads, {"nodes": nodes, "rigs": rigs}, records, instance_sources

    @router.post("/editor/open", dependencies=[Depends(acquire_render_io)])
    async def editor_open(body: AssetAddress, request: Request, p: Principal = Depends(reader)):
        if body.source != "workspace":
            failure(403, "Select a library model from the catalog.")
        row = await read_scene_row(p, body.assetId, write=True)
        meta = _metadata(row, detail=True)
        if row["format"] == "assembly_json":
            raw = await load_verified(
                storage,
                row["bucket"],
                row["file_manifest"]["model"],
                content_type="application/json",
            )
            try:
                scene = Scene.model_validate_json(raw)
            except ValueError:
                failure(502, "Stored assembly is invalid.")
            sources = []
            for n in scene.instances:
                dep = next(
                    (
                        d
                        for d in row["assembly_dependencies"]
                        if n.id in d.get("instanceIds", [])
                        and d.get("assetId") == str(n.assetId)
                        and d.get("assetRevision") == n.assetRevision
                    ),
                    None,
                )
                if dep is None:
                    failure(502, "Stored assembly dependency is absent.")
                n.pin = Pin(assemblyId=body.assetId, instanceId=n.id)
                md = dep["metadata"]
                rig = md.get("rig") or {}
                sources.append(
                    {
                        "id": str(n.assetId),
                        "revision": n.assetRevision,
                        "name": n.name,
                        "kind": "single",
                        "source": "library" if dep["source"] == "library" else "upload",
                        "format": dep["format"],
                        "dimensionsMm": md["dimensionsMm"],
                        **(
                            {"baseDimensionsMm": md["baseDimensionsMm"]}
                            if "baseDimensionsMm" in md
                            else {}
                        ),
                        "calibrated": md.get("calibrated", False),
                        "locked": dep["source"] == "library",
                        "editable": False,
                        **({
                            "assetType": md.get("assetType", "robot"),
                            "instanceResizeAllowed": library_instance_resize_allowed(
                                md.get("assetType"), dep["format"]
                            ),
                        } if dep["source"] == "library" else {}),
                        "links": rig.get("links", []),
                        "controls": rig.get("controls", []),
                        "jointPreset": dep["jointPreset"],
                        **display_stats(md),
                    }
                )
        else:
            raw = await load_verified(
                storage,
                row["bucket"],
                row["file_manifest"]["model"],
                content_type=MIME[row["format"]],
            )
            md, preset, _ = await source_meta(row, False, raw, require_workspace(p))
            rig = md.get("rig") or {}
            meta.update(
                dimensionsMm=md["dimensionsMm"],
                baseDimensionsMm=md["baseDimensionsMm"],
                links=rig.get("links", []),
                controls=rig.get("controls", []),
                jointPreset=preset,
                **display_stats(md),
            )
            scene = Scene(
                instances=[
                    Instance(
                        id=uuid4().hex,
                        assetId=body.assetId,
                        assetRevision=row["revision"],
                        name=row["name"],
                        joints=preset,
                    )
                ]
            )
            sources = [meta]
        p = await fresh_identity(identity, request, p, write=True)
        latest = await read_scene_row(p, body.assetId, write=True)
        if latest["revision"] != row["revision"]:
            failure(409, "The model has changed.")
        return success(
            {
                "asset": meta,
                "scene": scene.model_dump(mode="json"),
                "sources": sources,
                "editable": p.can_edit and row["editable"],
            }
        )

    async def check_scene_access(session, p, scene, snapshots):
        """Recheck exact resolved identities; no object or remote identity I/O."""
        for n in scene.instances:
            scope, ident, revision, expected = snapshots[n.id]
            try:
                row = await asset_row(session, p, ident, scope)
            except HTTPException as exc:
                if exc.status_code == 404:
                    failure(409, "A source model is no longer available.")
                raise
            if row["revision"] != revision:
                failure(409, "A source model has changed.")
            if n.pin:
                if (
                    row["format"] != "assembly_json"
                    or expected not in row["assembly_dependencies"]
                ):
                    failure(409, "A pinned source has changed.")
            elif row["file_manifest"].get("model") != expected:
                failure(409, "A source model has changed.")

    async def lock_scene_sources(s, p, snapshots, target):
        # Target and workspace sources share one globally ordered lock sequence.
        # Separate library rows are acquired only after all team asset row locks.
        workspace = require_workspace(p, write=True)
        team_ids = sorted(
            {
                target,
                *(ident for scope, ident, _, _ in snapshots.values() if scope == "workspace"),
            }
        )
        await s.execute(
            text("""SELECT a.id FROM workbench.assets a JOIN workbench.team_assets t ON t.asset_id=a.id
            WHERE t.team_id=:w AND a.id=ANY(CAST(:ids AS uuid[]))
            ORDER BY a.id FOR UPDATE OF a"""),
            {"w": workspace, "ids": team_ids},
        )
        library_ids = sorted(
            {ident for scope, ident, _, _ in snapshots.values() if scope == "library"}
        )
        if library_ids:
            await s.execute(
                text("""SELECT id FROM workbench.robot_library_assets
                WHERE id=ANY(CAST(:ids AS uuid[])) ORDER BY id FOR UPDATE"""),
                {"ids": library_ids},
            )

    @router.post("/editor/frame", dependencies=[Depends(acquire_render_io)])
    async def editor_frame(body: Frame, request: Request, p: Principal = Depends(reader)):
        async with db.transaction() as s:
            await recheck_workspace(s, p)
        _check_frame_input(body)
        if body.draftId:
            row = await read_scene_row(p, body.draftId)
            if row["revision"] != body.draftRevision:
                failure(409, "The draft has changed. Refresh before editing.")
        files, opts, records, snapshots = await resolve(p, body.scene)
        if body.points or body.exactDisplay:
            # Known original counts permit a cheap explicit rejection instead
            # of loading an oversized mesh into the exact picker. Unknown old
            # counts still go through the authoritative Render validation.
            counts = [
                (r["metadata"].get("originalTriangles"), len(r["instanceIds"]))
                for r in records.values()
            ]
            known = [(count, n) for count, n in counts if type(count) is int and count > 0]
            if (
                any(count > 1_000_000 for count, _ in known)
                or sum(count * n for count, n in known) > 1_500_000
            ):
                failure(
                    422,
                    "The exact selection or measurement exceeds geometry capacity. Isolate a smaller subset or optimize the model.",
                )
        try:
            result = await render(
                "frame",
                files,
                **opts,
                view=body.view,
                azimuth=body.azimuth,
                elevation=body.elevation,
                span=body.spanMm,
                center=list(body.centerMm),
                selected=body.selected or "",
                points=body.points,
                viewport=list(body.viewport),
                **(
                    {
                        "interactionProxy": True,
                        "cacheScope": render_cache_scope(require_workspace(p)),
                    }
                    if not body.points and not body.exactDisplay
                    else {}
                ),
            )
            validate_render_data(
                "frame",
                result,
                interaction_proxy=not body.points and not body.exactDisplay,
                point_count=len(body.points),
                strict=strict_wire or body.exactDisplay,
                options={
                    **opts, "selected": body.selected or "", "view": body.view,
                    "viewport": list(body.viewport),
                },
            )
            if len(body.points) == 1:
                hit = result.get("selected")
                record = next((r for r in records.values() if hit in r["instanceIds"]), None)
                link = result.get("linkId")
                if (
                    record is None
                    or (record["format"] != "glb" and link is None)
                    or (
                        link is not None
                        and link not in ((record["metadata"].get("rig") or {}).get("links", []))
                    )
                ):
                    failure(502, "The rendering service returned an invalid selected model.")
            elif len(body.points) == 2 and set(result) != {"distance"}:
                failure(502, "The rendering service returned an invalid measurement.")
            elif (
                not body.points
                and (strict_wire or body.exactDisplay)
                and result.get("selected") != (body.selected or "")
            ):
                failure(502, "The rendering service returned an invalid selected model.")
        except RenderPickMiss:
            if len(body.points) != 1:
                raise
            result = {}
        except HTTPException as exc:
            if (
                (body.points or body.exactDisplay)
                and exc.status_code == 422
                and exc.detail in ("Scene triangle budget exceeded", "Triangle budget exceeded")
            ):
                failure(
                    422,
                    "The exact selection or measurement exceeds geometry capacity. Isolate a smaller subset or optimize the model.",
                )
            raise
        p = await fresh_identity(identity, request, p, write=True)
        if body.draftId:
            latest = await read_scene_row(p, body.draftId)
            if latest["revision"] != body.draftRevision:
                failure(409, "The draft has changed.")
        async with db.transaction() as s:
            await recheck_workspace(s, p)
            await check_scene_access(s, p, body.scene, snapshots)
        if len(body.points) == 1:
            hit = result.get("selected")
            link = result.get("linkId")
            return success(
                {
                    "frameSeq": body.frameSeq,
                    "hit": {"instanceId": hit, "linkId": link} if hit else None,
                }
            )
        calibrated = all(record["metadata"].get("calibrated") for record in records.values())
        fields = {
            "view": "view",
            "azimuth": "azimuth",
            "elevation": "elevation",
            "image": "imageBase64",
            "background": "backgroundBase64",
            "layer": "layerBase64",
            "span": "spanMm",
            "center": "centerMm",
            "right": "right",
            "up": "up",
            "localRight": "localRight",
            "localUp": "localUp",
            "selected": "selected",
            "linkId": "linkId",
            "distance": "distanceMm",
            "approximate": "approximate",
            "originalTriangles": "originalTriangles",
            "renderedTriangles": "renderedTriangles",
        }
        return success(
            {
                "frameSeq": body.frameSeq,
                "calibrated": calibrated,
                **{dst: result[src] for src, dst in fields.items() if src in result},
            }
        )

    async def preview_display(files, opts, workspace):
        result = await render(
            preview_action,
            files,
            **opts,
            interactionProxy=True,
            cacheScope=render_cache_scope(workspace),
        )
        validate_render_data(preview_action, result, interaction_proxy=True, strict=strict_wire)
        return result

    async def optional_derived(files, opts):
        """Only an optional private acceleration artifact, not assembly authority."""
        try:
            return await render("export", files, **opts)
        except HTTPException as exc:
            if exc.status_code == 413 or exact_capacity(exc):
                # Preview verified the same inputs; capacity is explicit. Retain
                # originals/pins, never substitute a low-poly artifact for geometry.
                return None
            raise

    async def prepare_save(p, body):
        files, opts, records, snapshots = await resolve(p, body.scene)
        if body.kind == "single":
            n = body.scene.instances[0]
            if (
                len(body.scene.instances) != 1
                or n.assetId != body.id
                or n.pin
                or n.parentId
                or n.linkId
                or any(n.positionMm)
                or any(n.rotationDeg)
            ):
                failure(
                    422, "Single model saves support calibration and native joint presets only."
                )
            record = next(iter(records.values()))
            if record["source"] == "library":
                failure(403, "Standard library models cannot be changed.")
            raw, fmt, meta = record["raw"], record["format"], record["metadata"].copy()
            joints = opts["nodes"][0]["joints"]
            scale = opts["nodes"][0]["scale"]
            extra = []
            if fmt == "glb":
                # A legacy/AI row may not yet carry safe display counts. Probe
                # original bounds before attempting a capacity-limited exact resize.
                if "originalTriangles" not in meta:
                    original = await preview_display(files, opts, require_workspace(p))
                    meta.update(display_stats(original))
                dense = meta["originalTriangles"] > 1_000_000
                if n.dimensionsMm and not dense:
                    try:
                        resized = await render(
                            "resize", {"asset": raw}, dimensions=list(n.dimensionsMm)
                        )
                    except HTTPException as exc:
                        # A verified model can exceed exact export budgets even
                        # below 1M faces (textures, vertices, derived file bytes).
                        # Keep source bytes and use the same authoritative logical
                        # scaling as dense files, only for explicit budget errors.
                        if not exact_resize_fallback(exc):
                            raise
                        dense = True
                if n.dimensionsMm and not dense:
                    raw = resized
                    scale = [1, 1, 1]
                    node = {
                        "id": "asset",
                        "asset": "asset",
                        "position": [0, 0, 0],
                        "rotation": [0, 0, 0],
                        "scale": scale,
                    }
                    display = await preview_display(
                        {"asset": raw}, {"nodes": [node], "rigs": []}, require_workspace(p)
                    )
                    meta.update(
                        dimensionsMm=display["dimensionsMm"],
                        baseDimensionsMm=display["dimensionsMm"],
                        calibrated=True,
                    )
                else:
                    # Dense model: full source bytes remain intact. Adjust only the
                    # authoritative scale metadata and render the display-only proxy.
                    display = await preview_display(files, opts, require_workspace(p))
                    meta["dimensionsMm"] = display["dimensionsMm"]
                    if n.dimensionsMm:
                        meta["calibrated"] = True
                views = _views(display, preview_names)
                meta.update(display_stats(display))
            else:
                if n.dimensionsMm:
                    meta.update(dimensionsMm=list(n.dimensionsMm), calibrated=True)
                display = await preview_display(files, opts, require_workspace(p))
                if display["approximate"]:
                    failure(
                        422,
                        "The native model cannot be safely simplified. Isolate a smaller source.",
                    )
                derived = await optional_derived(files, opts)
                if derived is not None:
                    extra = [("derived_glb", "render.glb", derived, MIME["glb"])]
                views = _views(display, preview_names)
                meta.update(display_stats(display))
            return raw, fmt, views, extra, [], meta, scale, joints, snapshots

        # The authority is the assembly JSON plus immutable native/full-resolution
        # dependency pins. A merged GLB is optional; it must never contain display
        # proxy geometry or gate saving an otherwise valid dense assembly.
        display = await preview_display(files, opts, require_workspace(p))
        views = _views(display, preview_names)
        extras = []
        if not display["approximate"]:
            merged = await optional_derived(files, opts)
            if merged is not None:
                extras = [("merged_glb", "render.glb", merged, MIME["glb"])]
        scene = body.scene.model_dump(mode="json")
        for n in scene["instances"]:
            n.pop("pin", None)
        raw = jsonstr(scene).encode()
        meta = {
            "dimensionsMm": display["dimensionsMm"],
            "baseDimensionsMm": display["dimensionsMm"],
            "calibrated": all(r["metadata"].get("calibrated") for r in records.values()),
            **display_stats(display),
        }
        return (
            raw,
            "assembly_json",
            views,
            extras,
            list(records.values()),
            meta,
            [1, 1, 1],
            {},
            snapshots,
        )

    @router.post("/editor/save", dependencies=[Depends(acquire_render_io)])
    async def editor_save(body: Save, request: Request, p: Principal = Depends(reader)):
        workspace = require_workspace(p, write=True)
        if body.kind == "single" and body.id is None:
            failure(422, "Select a single model.")
        if not body.scene.instances:
            failure(422, "Add at least one model first.")
        if body.id is None and (body.expectedRevision is not None or not body.name):
            failure(422, "A new assembly requires a name and no prior revision.")
        if body.id is not None and body.expectedRevision is None:
            failure(422, "A revision is required.")
        if storage is None:
            failure(503, "Object storage is not configured.")
        ident = body.id or _id(ASSET_NS, "assembly", str(workspace), p.nt, str(body.requestId))
        fp = fingerprint(body, actor=p.nt, operation="editor/save")
        existing = body.id is not None
        claim = None
        if not existing:
            if body.requestId.version != 4:
                failure(422, "A new save requires a UUIDv4 request ID.")
            name = "ASSEMBLY-" + normalized_name(body.name, suffix=True)
            claim, replay = await claim_creation(
                db,
                p,
                kind="team",
                ident=ident,
                request_id=body.requestId,
                fingerprint=fp,
                bucket=storage.bucket,
                name=name,
                fmt="assembly_json",
                asset_kind="assembly",
                source="assembly",
                view_names=preview_names,
                require_editable_replay=True,
            )
            if replay is not None:
                return success(replay)
        else:
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                await lock_names(s, workspace)
                row = (
                    (
                        await s.execute(
                            text("""
                    SELECT a.* FROM workbench.assets a JOIN workbench.team_assets t ON t.asset_id=a.id
                    WHERE a.id=:id AND t.team_id=:w FOR UPDATE OF a
                """),
                            {"id": ident, "w": workspace},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None or row["is_deleted"] or row["state"] != "saved":
                    failure(404, "Model not found.")
                if row["is_competition_registered"] or row["kind"] != body.kind:
                    failure(403, "This model cannot be edited.")
                op = await file_ops.existing_op(
                    s,
                    target_type="asset",
                    target_id=ident,
                    actor=p.nt,
                    request_id=body.requestId,
                    fingerprint=fp,
                )
                if op:
                    if op["state"] == "committed":
                        return success({"id": str(ident), "revision": row["revision"]})
                    failure(
                        409,
                        "This save is already in progress or failed; refresh before retrying.",
                    )
                if row["revision"] != body.expectedRevision:
                    failure(409, "The model has changed. Refresh before saving.")
                if not seven_views and "iso" in row["file_manifest"]["views"]:
                    failure(
                        409, "Seven-view rendering is temporarily unavailable. Try again later."
                    )
                if body.requestId.version != 4:
                    failure(422, "A new save requires a UUIDv4 request ID.")
                name = (
                    row["name"]
                    if body.name is None
                    else body.kind.upper() + "-" + normalized_name(body.name, suffix=True)
                )
                await assert_name_available(s, workspace, name, skip=ident)
                try:
                    root = base_root(row["file_manifest"]["model"]["key"], row["id"])
                except (KeyError, ValueError):
                    failure(409, "Stored asset path is inconsistent.")
                if not root.startswith(f"robotic_workshop/3d_workbench/{p.team_id}/"):
                    failure(409, "Stored asset path is inconsistent.")
                claim = await file_ops.reserve(
                    s,
                    target_type="asset",
                    target_id=ident,
                    actor=p.nt,
                    request_id=body.requestId,
                    fingerprint=fp,
                    expected_revision=row["revision"],
                    bucket=row["bucket"],
                    root=root,
                )
        prefix = claim.prefix

        async def guard(key=None):
            _check_render_deadline()
            await file_ops.register_key(db, claim, key)

        try:
            await guard()
            (
                raw,
                fmt,
                views,
                extras,
                records,
                meta,
                scale,
                joints,
                snapshots,
            ) = await prepare_save(p, body)
            deps = []
            for i, rec in enumerate(records):
                await guard(prefix + f"/dependencies/{i}.{rec['format']}")
                dep = await _put(
                    storage,
                    storage.bucket,
                    prefix + f"/dependencies/{i}.{rec['format']}",
                    rec["raw"],
                    MIME[rec["format"]],
                )
                deps.append({**dep, **{k: v for k, v in rec.items() if k != "raw"}})
            model, keys, manifest, extra_files = await _write_set(
                storage,
                storage.bucket,
                prefix,
                fmt,
                raw,
                views,
                extras,
                guard=guard,
                view_names=preview_names,
            )
            p = await fresh_identity(identity, request, p, write=True)
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                await lock_names(s, workspace)
                await lock_scene_sources(s, p, snapshots, ident)
                _check_render_deadline()
                await check_scene_access(s, p, body.scene, snapshots)
                row = (
                    (
                        await s.execute(
                            text("""
                    SELECT a.* FROM workbench.assets a JOIN workbench.team_assets t ON t.asset_id=a.id
                    WHERE a.id=:id AND t.team_id=:w FOR UPDATE OF a
                """),
                            {"id": ident, "w": workspace},
                        )
                    )
                    .mappings()
                    .one()
                )
                if existing:
                    if (
                        row["revision"] != body.expectedRevision
                        or row["is_deleted"]
                        or row["state"] != "saved"
                    ):
                        failure(409, "The model has changed.")
                    if row["is_competition_registered"] or row["kind"] != body.kind:
                        failure(403, "This model cannot be edited.")
                    if not seven_views and "iso" in row["file_manifest"]["views"]:
                        failure(
                            409,
                            "Seven-view rendering is temporarily unavailable. Try again later.",
                        )
                    revision = row["revision"] + 1
                else:
                    await assert_creation(s, claim)
                    revision = 0
                await file_ops.assert_writing(s, claim)
                await assert_name_available(s, workspace, name, skip=ident)
                canonical = _canonical_manifest(manifest, extra_files, deps)
                await s.execute(
                    text("""
                    UPDATE workbench.assets SET name=:name,format=:fmt,state='saved',
                    file_manifest=CAST(:manifest AS jsonb),model_properties=CAST(:props AS jsonb),
                    revision=:rev,updated_at=clock_timestamp(),updated_by=:actor WHERE id=:id
                """),
                    dict(
                        id=ident,
                        name=name,
                        fmt=fmt,
                        manifest=jsonstr(canonical),
                        props=jsonstr(_model_properties(meta, scale, joints)),
                        rev=revision,
                        actor=p.nt,
                    ),
                )
                await file_ops.commit(
                    s, claim, previous=row["file_manifest"], current=canonical
                )
            return success({"id": str(ident), "revision": revision})
        except BaseException:
            if not existing:
                await retire_on_failure(db, claim)
            else:
                try:
                    await asyncio.shield(file_ops.fail(db, claim))
                except BaseException:
                    pass
            raise

    return router
