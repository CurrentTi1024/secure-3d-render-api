"""Explicitly gated static GLB surface clipping, with a fenced atomic asset replacement."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator
from sqlalchemy import text

from workshop_api.preview_views import PREVIEW_VIEWS
from workshop_api.render_response import validate_render_data
from workshop_api.runtime_policy import feature_enabled

from . import display_lod, file_ops
from .creation import base_root
from .editor import (
    MIME,
    _canonical_manifest,
    _model_properties,
    _write_set,
    display_stats,
    render_cache_scope,
)
from .identity import Principal, fresh_identity, recheck_workspace, require_workspace
from .metadata import (
    Body,
    asset_row,
    failure,
    fingerprint,
    get_verified,
    jsonstr,
    lock_names,
    success,
)
from .surface_cut_selection import (
    MAX_DEPTH_MM,
    MIN_DEPTH_MM,
    PRISM_ALGORITHM,
    PRISM_FIELDS,
    finite_number,
    sha256_string,
    valid_prism_fields,
    valid_selection,
)
from .surface_cut_transport import (
    ALGORITHM,
    MAX_GLB,
    SHA,
    decode_surface_views,
    validate_cut_data,
    vec,
)


class CutTarget(Body):
    assetId: UUID
    expectedRevision: StrictInt = Field(ge=0, le=2**53 - 1)


OrthoView = Literal["front", "back", "left", "right", "top", "bottom"]
ReviewView = Literal["front", "back", "left", "right", "top", "bottom", "iso"]


class CutSource(CutTarget):
    view: OrthoView


class CutPreview(CutTarget):
    cutterMinM: tuple[float, float, float]
    cutterMaxM: tuple[float, float, float]
    view: ReviewView

    @field_validator("cutterMinM", "cutterMaxM", mode="before")
    @classmethod
    def coordinate_values(cls, value):
        if not vec(value, 20):
            raise ValueError("Invalid cut coordinates.")
        return value

    @model_validator(mode="after")
    def box_size(self):
        if any(b - a < 0.0001 for a, b in zip(self.cutterMinM, self.cutterMaxM)):
            raise ValueError("The cut box must be at least 0.1 mm in every axis.")
        return self


class BoxSelection(Body):
    shape: Literal["rectangle", "ellipse"]
    bbox: tuple[float, float, float, float]


class PolygonSelection(Body):
    shape: Literal["polygon"]
    points: list[tuple[float, float]] = Field(min_length=3, max_length=64)


class CutPrismPreview(CutTarget):
    selectionView: OrthoView
    projectionId: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")
    selection: Annotated[BoxSelection | PolygonSelection, Field(discriminator="shape")]
    depthMm: float = Field(ge=MIN_DEPTH_MM, le=MAX_DEPTH_MM)
    through: StrictBool
    view: ReviewView

    @field_validator("selection", mode="before")
    @classmethod
    def selection_values(cls, value):
        if not valid_selection(value):
            raise ValueError("Invalid surface selection.")
        return value

    @field_validator("depthMm", mode="before")
    @classmethod
    def depth_value(cls, value):
        if not finite_number(value, MIN_DEPTH_MM, MAX_DEPTH_MM):
            raise ValueError("Invalid cut depth.")
        return value


def make_recipe(body, source_sha):
    if isinstance(body, CutPrismPreview):
        return {
            "algorithm": PRISM_ALGORITHM,
            "sourceSha256": source_sha,
            **body.model_dump(mode="json", include=PRISM_FIELDS),
        }
    return {
        "algorithm": ALGORITHM,
        "sourceSha256": source_sha,
        "cutterMinM": list(body.cutterMinM),
        "cutterMaxM": list(body.cutterMaxM),
    }


def valid_stored_recipe(recipe, source_sha):
    if type(recipe) is not dict or recipe.get("sourceSha256") != source_sha:
        return False
    if not sha256_string(source_sha):
        return False
    if recipe.get("algorithm") == PRISM_ALGORITHM:
        return set(recipe) == PRISM_FIELDS | {
            "algorithm",
            "sourceSha256",
        } and valid_prism_fields({key: recipe[key] for key in PRISM_FIELDS})
    return (
        recipe.get("algorithm") == ALGORITHM
        and set(recipe) == {"algorithm", "sourceSha256", "cutterMinM", "cutterMaxM"}
        and vec(recipe["cutterMinM"], 20)
        and vec(recipe["cutterMaxM"], 20)
        and all(b - a >= 0.0001 for a, b in zip(recipe["cutterMinM"], recipe["cutterMaxM"]))
    )


class CutConfirm(CutTarget):
    previewId: str = Field(min_length=20, max_length=16384)


class CutApply(CutConfirm):
    requestId: UUID


def editable_asset(row, p):
    """No library/pinned/assembly or published edit, and no unexpected scale/auxiliary files."""
    if (
        row["kind"] != "single"
        or row["format"] != "glb"
        or not row["editable"]
        or row["is_competition_registered"]
        or row["source"] not in ("ai", "upload")
        or (row["source"] == "ai") != (row["attempt_id"] is not None)
        or row["assembly_dependencies"]
        or any(not isinstance(d, dict) or d.get("role") != display_lod.ROLE
               for d in row["extra_files"])
        or row["joint_preset"]
        or row["scale_xyz"] != [1, 1, 1]
    ):
        failure(422, "Only a saved, editable, unscaled workspace GLB is supported.")
    try:
        root = base_root(row["model_key"], row["id"])
        desc = row["file_manifest"]["model"]
        if (
            not root.startswith(f"robotic_workshop/3d_workbench/{p.team_id}/")
            or desc["key"] != row["model_key"]
            or not SHA.fullmatch(desc["sha256"])
        ):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        failure(502, "Stored model metadata is invalid.")
    return root, desc


def delegated_role_time(p):
    return (
        p.admin_role_create_time
        if p.may_delegate_workspace and not p.owns_active_team
        else None
    )


async def require_valid_source(session, row, p):
    # Uploaded models are already verified by the protected import route.
    # AI outputs must belong to a succeeded job in the active team.
    if row["source"] == "upload" and row["attempt_id"] is None:
        return
    eligible = await session.scalar(
        text("""
        SELECT EXISTS(
          SELECT 1 FROM workbench.job_execute_log e
          JOIN workbench.generation_jobs j ON j.id=e.job_id
          WHERE e.id=:attempt AND j.team_id=:w AND e.state='succeeded'
            AND j.source_type IN ('image','video','text'))
    """),
        {"attempt": row["attempt_id"], "w": p.team_id},
    )
    if eligible is not True:
        failure(422, "The generated model source is not verified for surface editing.")


async def load_target(session, p, target, *, lock=False):
    row = await asset_row(session, p, target.assetId, "workspace", lock=lock)
    if row["revision"] != target.expectedRevision:
        failure(409, "The model has changed. Refresh before editing.")
    editable_asset(row, p)
    await require_valid_source(session, row, p)
    return row


def require_stable_anchor(result):
    # Existing scene pose anchors are floor-centred. Avoid silently changing
    # geometry placement; initial product subset keeps all original extrema.
    if any(abs(v) > 1e-8 for v in result["anchorCompensationM"]):
        failure(422, "This cut would change the model origin. Keep its outer bounds.")


def _encode_preview(secret, payload):
    value = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    ).rstrip(b"=")
    digest = hmac.digest(secret, b"workbench-cut-v1:" + value, "sha256").hex()
    return value.decode() + "." + digest


def _decode_preview(secret, token, p, body):
    try:
        encoded, signature = token.split(".")
        wire = encoded.encode("ascii")
        expected = hmac.digest(secret, b"workbench-cut-v1:" + wire, "sha256").hex()
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        raw = base64.urlsafe_b64decode(wire + b"=" * ((-len(wire)) % 4))
        value = json.loads(raw)
        if (
            value["asset"] != str(body.assetId)
            or value["team"] != str(p.team_id)
            or value["actor"] != p.nt
            or value["revision"] != body.expectedRevision
            or value["expiry"] <= datetime.now(timezone.utc).timestamp()
        ):
            raise ValueError
        return value
    except (ValueError, TypeError, KeyError, UnicodeError):
        failure(409, "The preview has expired or changed. Preview again.")


async def native_call(fn, limiter):
    """Keep admission occupied until the actual blocking private HTTP call completes."""
    task = asyncio.create_task(to_thread.run_sync(fn, limiter=limiter))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A client-disconnect/cancellation does not abort a running native call.
        # Keep this request admitted rather than allow a flood of abandoned workers.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if task.done() and not task.cancelled():
            task.exception()  # Consume a detached transport failure.
        raise


def surface_signing_secret():
    # Production uses only the Vault-backed internal secret. A dedicated
    # local signing key is allowed in explicit development mode.
    secret = os.environ.get("WORKSHOP_INTERNAL_API_KEY", "").encode()
    if os.getenv("WORKSHOP_ENV") == "development" and len(secret) < 32:
        secret = os.environ.get("WORKSHOP_SURFACE_SIGNING_KEY", "").encode()
    return secret


def create_surface_cut_router(db, identity, storage, renderer, *, enabled=False):
    router = APIRouter(prefix="/api/workbench/v1/editor")
    reader = identity.resolve if hasattr(identity, "resolve") else identity
    secret = surface_signing_secret()
    if enabled and len(secret) < 32:
        raise RuntimeError("Surface editing requires a configured internal signing key.")
    slots = asyncio.Semaphore(2)
    threads = CapacityLimiter(2)

    @asynccontextmanager
    async def admitted():
        try:
            async with asyncio.timeout(1):
                await slots.acquire()
        except TimeoutError:
            raise HTTPException(
                503, "Surface editing capacity is busy.", headers={"Retry-After": "2"}
            )
        try:
            yield
        finally:
            slots.release()

    async def is_enabled():
        async with db.transaction() as tx:
            return await feature_enabled(tx, "surface_edit_enabled", enabled)

    async def gate():
        if not await is_enabled():
            failure(404, "Surface editing is unavailable.")
        if storage is None or renderer is None:
            failure(503, "Surface editing is temporarily unavailable.")

    async def read_source(row, p):
        _, desc = editable_asset(row, p)
        if row["bucket"] != storage.bucket:
            failure(502, "Stored model metadata is invalid.")
        return await get_verified(storage, row["bucket"], desc, content_type=MIME["glb"])

    async def cut(action, raw, **options):
        def call_and_validate():
            value = renderer.surface_cut(action, raw, **options)
            # Revalidate injected clients as well as the concrete HTTP transport.
            # PNG decode and model hashing must remain off the API event loop.
            if action == "surface-cut-derive":
                if (
                    type(value) is not bytes
                    or not 20 <= len(value) <= MAX_GLB
                    or value[:4] != b"glTF"
                    or int.from_bytes(value[4:8], "little") != 2
                    or int.from_bytes(value[8:12], "little") != len(value)
                    or hashlib.sha256(value).hexdigest() != options["expectedDerivedSha256"]
                ):
                    failure(502, "The rendering service returned an invalid derivative.")
                return value
            return validate_cut_data(action, value, options)

        return await native_call(call_and_validate, limiter=threads)

    @router.post("/surface-cut-capability")
    async def capability(body: CutTarget, request: Request, p: Principal = Depends(reader)):
        if not p.can_edit or not await is_enabled():
            return success({"enabled": False})
        await gate()
        async with admitted():
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                try:
                    row = await load_target(s, p, body)
                except HTTPException as exc:
                    if exc.status_code == 422:
                        return success({"enabled": False})
                    raise
            try:
                raw = await read_source(row, p)
                result = await cut(
                    "surface-cut-capability",
                    raw,
                    algorithm=ALGORITHM,
                    sourceSha256=hashlib.sha256(raw).hexdigest(),
                )
            except HTTPException as exc:
                if exc.status_code in (404, 413, 422):
                    return success({"enabled": False})
                raise
            p = await fresh_identity(identity, request, p, write=True)
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                latest = await load_target(s, p, body)
                if latest["file_manifest"]["model"]["sha256"] != result["sourceSha256"]:
                    failure(409, "The model has changed. Refresh before editing.")
            return success(
                {
                    "enabled": True,
                    "boundsMinM": result["boundsMinM"],
                    "boundsMaxM": result["boundsMaxM"],
                }
            )

    @router.post("/surface-cut-source")
    async def source(body: CutSource, request: Request, p: Principal = Depends(reader)):
        """Load a revision-bound orthographic source image without creating an intent."""
        await gate()
        require_workspace(p, write=True)
        async with admitted():
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                row = await load_target(s, p, body)
            raw = await read_source(row, p)
            result = await cut(
                "surface-cut-source",
                raw,
                algorithm=PRISM_ALGORITHM,
                sourceSha256=hashlib.sha256(raw).hexdigest(),
                view=body.view,
            )
            p = await fresh_identity(identity, request, p, write=True)
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                latest = await load_target(s, p, body)
                if latest["file_manifest"]["model"]["sha256"] != result["sourceSha256"]:
                    failure(409, "The model has changed. Refresh before editing.")
            # Deliberately exclude internal digest/algorithm/triangle metadata.
            return success(
                {
                    "assetId": str(body.assetId),
                    "revision": body.expectedRevision,
                    **{
                        key: result[key]
                        for key in (
                            "view",
                            "projectionId",
                            "width",
                            "height",
                            "spanM",
                            "centerM",
                            "right",
                            "up",
                            "depthMaxMm",
                            "imagePng",
                            "boundsMinM",
                            "boundsMaxM",
                        )
                    },
                }
            )

    @router.post("/surface-cut-preview")
    async def preview(
        body: CutPreview | CutPrismPreview, request: Request, p: Principal = Depends(reader)
    ):
        await gate()
        workspace = require_workspace(p, write=True)
        async with admitted():
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                row = await load_target(s, p, body)
            raw = await read_source(row, p)
            recipe = make_recipe(body, hashlib.sha256(raw).hexdigest())
            result = await cut("surface-cut-preview", raw, **recipe, view=body.view)
            require_stable_anchor(result)
            p = await fresh_identity(identity, request, p, write=True)
            expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                latest = await load_target(s, p, body)
                if latest["file_manifest"]["model"]["sha256"] != recipe["sourceSha256"]:
                    failure(409, "The model has changed. Refresh before editing.")
            preview_id = _encode_preview(
                secret,
                {
                    "asset": str(body.assetId),
                    "team": str(workspace),
                    "actor": p.nt,
                    "revision": body.expectedRevision,
                    "expiry": expiry.timestamp(),
                    "recipe": recipe,
                    "derived": result["derivedSha256"],
                    "faces": result["resultFaces"],
                },
            )
            return success(
                {
                    "previewId": str(preview_id),
                    "assetId": str(body.assetId),
                    "revision": body.expectedRevision,
                    "sourceFaces": result["sourceFaces"],
                    "resultFaces": result["resultFaces"],
                    "view": body.view,
                    "previewPng": result["previewPng"],
                    "sourcePreviewPng": result["sourcePreviewPng"],
                    "expiresAt": expiry,
                    "anchorCompensationM": result["anchorCompensationM"],
                }
            )

    @router.post("/surface-cut-apply")
    async def apply(body: CutApply, request: Request, p: Principal = Depends(reader)):
        await gate()
        workspace = require_workspace(p, write=True)
        fp = fingerprint(body, actor=p.nt, operation="editor/surface-cut-apply")
        async with admitted():
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                await lock_names(s, workspace)
                current = await asset_row(s, p, body.assetId, "workspace", lock=True)
                existing = await file_ops.existing_op(
                    s,
                    target_type="asset",
                    target_id=body.assetId,
                    actor=p.nt,
                    request_id=body.requestId,
                    fingerprint=fp,
                )
                if existing:
                    if existing["state"] == "committed":
                        return success(
                            {"id": str(body.assetId), "revision": current["revision"]}
                        )
                    failure(409, "This cut is in progress or failed. Refresh before retrying.")
                if current["revision"] != body.expectedRevision:
                    failure(409, "The model has changed. Refresh before editing.")
                root, desc = editable_asset(current, p)
                await require_valid_source(s, current, p)
                intent = _decode_preview(secret, body.previewId, p, body)
                recipe = intent["recipe"]
                if not valid_stored_recipe(recipe, desc["sha256"]):
                    failure(409, "The preview has expired or changed. Preview again.")
                expected_sha = intent["derived"]
                faces = intent["faces"]
                claim = await file_ops.reserve(
                    s,
                    target_type="asset",
                    target_id=body.assetId,
                    actor=p.nt,
                    request_id=body.requestId,
                    fingerprint=fp,
                    expected_revision=current["revision"],
                    bucket=current["bucket"],
                    root=root,
                )
                prefix = claim.prefix

            async def guard(key=None):
                await file_ops.register_key(db, claim, key)

            committing = False
            try:
                await guard()
                raw = await read_source(current, p)
                derivative = await cut(
                    "surface-cut-derive", raw, **recipe, expectedDerivedSha256=expected_sha
                )
                # Full-size seven PNGs and native dimensions from the actual derived geometry.
                await guard()
                display = await native_call(
                    lambda: renderer.call(
                        "preview-views",
                        {"asset": derivative},
                        allow_integrity_retry=False,
                        nodes=[
                            {
                                "id": "asset",
                                "asset": "asset",
                                "position": [0, 0, 0],
                                "rotation": [0, 0, 0],
                                "scale": [1, 1, 1],
                            }
                        ],
                        rigs=[],
                        interactionProxy=True,
                        cacheScope=render_cache_scope(workspace),
                    ),
                    limiter=threads,
                )

                def verified_display():
                    validate_render_data(
                        "preview-views", display, interaction_proxy=True, strict=True
                    )
                    stats = display_stats(display)
                    if not stats or stats["approximate"] or stats["originalTriangles"] != faces:
                        failure(502, "The derivative could not be rendered exactly.")
                    return stats, decode_surface_views(display, PREVIEW_VIEWS)

                stats, views = await native_call(verified_display, limiter=threads)
                meta = {
                    **(current["dimensions"] or {}),
                    **stats,
                    "dimensionsMm": display["dimensionsMm"],
                    "baseDimensionsMm": display["dimensionsMm"],
                }
                async def lod_render(action, files, **options):
                    return await native_call(lambda: renderer.call(action, files, **options), limiter=threads)

                lod = await display_lod.optional_build(lod_render, derivative, stats["originalTriangles"])
                model, keys, manifest, extras = await _write_set(
                    storage,
                    current["bucket"],
                    prefix,
                    "glb",
                    derivative,
                    views,
                    [lod] if lod else [],
                    guard=guard,
                    view_names=PREVIEW_VIEWS,
                )
                p = await fresh_identity(identity, request, p, write=True)
                committing = True
                async with db.transaction() as s:
                    await recheck_workspace(s, p)
                    if not await feature_enabled(s, "surface_edit_enabled", enabled, lock=True):
                        failure(404, "Surface editing is unavailable.")
                    await lock_names(s, workspace)
                    latest = await load_target(s, p, body, lock=True)
                    if latest["file_manifest"] != current["file_manifest"]:
                        failure(409, "The model has changed.")
                    await file_ops.assert_writing(s, claim)
                    revision = latest["revision"] + 1
                    canonical = _canonical_manifest(manifest, extras, [])
                    previous = _canonical_manifest(
                        current["file_manifest"],
                        current["extra_files"],
                        current["assembly_dependencies"],
                    )
                    await s.execute(
                        text("""
                        UPDATE workbench.assets SET file_manifest=CAST(:manifest AS jsonb),
                        model_properties=CAST(:meta AS jsonb),revision=:rev,
                        updated_at=clock_timestamp(),updated_by=:actor WHERE id=:id
                    """),
                        dict(
                            id=body.assetId,
                            manifest=jsonstr(canonical),
                            meta=jsonstr(_model_properties(meta)),
                            rev=revision,
                            actor=p.nt,
                        ),
                    )
                    await file_ops.commit(s, claim, previous=previous, current=canonical)
                return success({"id": str(body.assetId), "revision": revision})
            except BaseException as exc:
                if not committing or isinstance(exc, HTTPException):
                    # No attempted commit (or an explicit in-transaction rejection): retire only the fenced candidate.
                    # Cancellation/process interruption is handled by the existing stale writer sweeper.
                    try:
                        await asyncio.shield(
                            file_ops.fail(
                                db,
                                claim,
                                code="CUT_REJECTED",
                                message="Surface cut did not commit.",
                            )
                        )
                    except BaseException:
                        pass
                # Commit response can be ambiguous. Never mark/delete candidate after commit began;
                # retry same requestID resolves a persisted receipt or needs recovery.
                raise

    return router
