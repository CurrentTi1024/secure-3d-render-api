"""Explicitly gated static GLB surface clipping, with a fenced atomic asset replacement."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID, uuid4

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator
from sqlalchemy import text

from workshop_api.preview_views import PREVIEW_VIEWS
from workshop_api.render_response import validate_render_data

from .creation import base_root
from .editor import ASSET_NS, MIME, _id, _write_set, display_stats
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
        return (
            set(recipe) == PRISM_FIELDS | {"algorithm", "sourceSha256"}
            and valid_prism_fields({key: recipe[key] for key in PRISM_FIELDS})
        )
    return (
        recipe.get("algorithm") == ALGORITHM
        and set(recipe) == {"algorithm", "sourceSha256", "cutterMinM", "cutterMaxM"}
        and vec(recipe["cutterMinM"], 20)
        and vec(recipe["cutterMaxM"], 20)
        and all(b - a >= 0.0001 for a, b in zip(recipe["cutterMinM"], recipe["cutterMaxM"]))
    )


class CutCancel(CutTarget):
    previewId: UUID


class CutApply(CutCancel):
    requestId: UUID


def editable_asset(row, p):
    """No library/pinned/assembly or published edit, and no unexpected scale/auxiliary files."""
    if (
        row["kind"] != "single"
        or row["format"] != "glb"
        or not row["editable"]
        or row["published_ref"]
        or row["source"] != "ai"
        or row["attempt_id"] is None
        or row["assembly_dependencies"]
        or row["extra_files"]
        or row["joint_preset"]
        or row["scale_xyz"] != [1, 1, 1]
    ):
        failure(422, "Only a saved, editable, unscaled Image/Video-to-CAD GLB is supported.")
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
    return p.admin_role_create_time if p.may_delegate_workspace and not p.owns_active_team else None


async def require_image_video_source(session, row, p):
    # Fail closed for uploads, text-derived GLBs and unknown legacy provenance.
    # The relational generation job, not a UI-supplied type or asset name, is authoritative.
    eligible = await session.scalar(text("""
        SELECT EXISTS(
          SELECT 1 FROM workbench.job_execute_log e
          JOIN workbench.generation_jobs j ON j.id=e.job_id AND j.workspace_id=e.workspace_id
          WHERE e.id=:attempt AND e.workspace_id=:w AND e.state='succeeded'
            AND j.source_type IN ('image','video'))
    """), {"attempt": row["attempt_id"], "w": p.workspace_id})
    if eligible is not True:
        failure(422, "Only Image/Video-to-CAD GLBs support surface editing.")


async def load_target(session, p, target, *, lock=False):
    row = await asset_row(session, p, target.assetId, "workspace", lock=lock)
    if row["revision"] != target.expectedRevision:
        failure(409, "The model has changed. Refresh before editing.")
    editable_asset(row, p)
    await require_image_video_source(session, row, p)
    return row


def require_stable_anchor(result):
    # Existing scene pose anchors are floor-centred. Avoid silently changing
    # geometry placement; initial product subset keeps all original extrema.
    if any(abs(v) > 1e-8 for v in result["anchorCompensationM"]):
        failure(422, "This cut would change the model origin. Keep its outer bounds.")


async def _mark_failed(db, opid, owner):
    """A failed pre-commit attempt cannot publish; existing GC retires only its owned prefix."""
    async with db.transaction() as s:
        await s.execute(
            text("""
              UPDATE workbench.asset_write_ops SET state='failed',
                error_code='CUT_REJECTED',error_message='Surface cut did not commit.',
                finished_at=clock_timestamp(),updated_at=clock_timestamp(),
                gc_after=clock_timestamp()+interval '1 hour',lease_owner=NULL,lease_until=NULL
              WHERE id=:id AND state='writing' AND lease_owner=:owner
            """),
            {"id": opid, "owner": owner},
        )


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


def create_surface_cut_router(db, identity, storage, renderer, *, enabled=False):
    router = APIRouter(prefix="/api/workbench/v1/editor")
    reader = identity.resolve if hasattr(identity, "resolve") else identity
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

    def gate():
        if not enabled:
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
        if not enabled or not p.can_edit:
            return success({"enabled": False})
        gate()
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
        gate()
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
            return success({
                "assetId": str(body.assetId),
                "revision": body.expectedRevision,
                **{key: result[key] for key in (
                    "view", "projectionId", "width", "height", "spanM", "centerM",
                    "right", "up", "depthMaxMm", "imagePng", "boundsMinM", "boundsMaxM",
                )},
            })

    @router.post("/surface-cut-preview")
    async def preview(
        body: CutPreview | CutPrismPreview, request: Request, p: Principal = Depends(reader)
    ):
        gate()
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
            preview_id = uuid4()
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                latest = await load_target(s, p, body, lock=True)
                if latest["file_manifest"]["model"]["sha256"] != recipe["sourceSha256"]:
                    failure(409, "The model has changed. Refresh before editing.")
                active = await s.scalar(
                    text("""
                    SELECT EXISTS(SELECT 1 FROM workbench.asset_write_ops
                    WHERE asset_id=:id AND finished_at IS NULL)
                """),
                    {"id": body.assetId},
                )
                if active:
                    failure(409, "This model is currently being saved.")
                # One draft per actor/workspace across tabs. Atomic replacement invalidates
                # any previous receipt. No render PNG or model bytes are stored in PostgreSQL.
                expiry = await s.scalar(
                    text("""
                    INSERT INTO workbench.surface_cut_intents
                      (id,asset_id,workspace_id,actor_nt,admin_role_create_time,source_revision,source_sha,
                       derived_sha,recipe,result_faces,created_at,expires_at)
                    VALUES (:id,:a,:w,:nt,:role_time,:rev,:src,:dst,CAST(:recipe AS jsonb),:faces,
                            statement_timestamp(),statement_timestamp()+interval '5 minutes')
                    ON CONFLICT(workspace_id,actor_nt) DO UPDATE SET id=EXCLUDED.id,
                       asset_id=EXCLUDED.asset_id,admin_role_create_time=EXCLUDED.admin_role_create_time,
                       source_revision=EXCLUDED.source_revision,
                       source_sha=EXCLUDED.source_sha,derived_sha=EXCLUDED.derived_sha,
                       recipe=EXCLUDED.recipe,result_faces=EXCLUDED.result_faces,
                       created_at=EXCLUDED.created_at,expires_at=EXCLUDED.expires_at
                    RETURNING expires_at
                """),
                    {
                        "id": preview_id,
                        "a": body.assetId,
                        "w": workspace,
                        "nt": p.nt,
                        "role_time": delegated_role_time(p),
                        "rev": body.expectedRevision,
                        "src": recipe["sourceSha256"],
                        "dst": result["derivedSha256"],
                        "recipe": jsonstr(recipe),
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

    @router.post("/surface-cut-cancel")
    async def cancel(body: CutCancel, p: Principal = Depends(reader)):
        gate()
        workspace = require_workspace(p, write=True)
        async with db.transaction() as s:
            await recheck_workspace(s, p)
            await s.execute(
                text("""
                DELETE FROM workbench.surface_cut_intents
                WHERE id=:id AND asset_id=:a AND workspace_id=:w AND actor_nt=:nt
                  AND source_revision=:rev
            """),
                {
                    "id": body.previewId,
                    "a": body.assetId,
                    "w": workspace,
                    "nt": p.nt,
                    "rev": body.expectedRevision,
                },
            )
        # No cross-team/actor intent-existence oracle; cancel is idempotent.
        return success({"cancelled": True})

    @router.post("/surface-cut-apply")
    async def apply(body: CutApply, request: Request, p: Principal = Depends(reader)):
        gate()
        workspace = require_workspace(p, write=True)
        fp = fingerprint(body, actor=p.nt, operation="editor/surface-cut-apply")
        opid = _id(ASSET_NS, "surface-cut", str(body.assetId), p.nt, str(body.requestId))
        owner = uuid4()
        async with admitted():
            async with db.transaction() as s:
                await recheck_workspace(s, p)
                await lock_names(s, workspace)
                current = await asset_row(s, p, body.assetId, "workspace", lock=True)
                # Receipt is independent of intent expiry and retained by the write ledger.
                existing = (
                    (
                        await s.execute(
                            text("""
                    SELECT * FROM workbench.asset_write_ops
                    WHERE asset_id=:a AND requested_by=:nt AND request_id=:rid FOR UPDATE
                """),
                            {"a": body.assetId, "nt": p.nt, "rid": body.requestId},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing is not None:
                    if existing["request_fingerprint"] != fp or existing["id"] != opid:
                        failure(409, "This request ID is already used for another operation.")
                    if existing["state"] == "done":
                        return success(
                            {
                                "id": str(body.assetId),
                                "revision": existing["previous_revision"] + 1,
                            }
                        )
                    if existing["state"] == "failed":
                        failure(409, "This cut failed. Refresh and preview again.")
                    failure(
                        409,
                        "This cut is already being saved. Refresh the model before retrying.",
                    )
                if current["revision"] != body.expectedRevision:
                    failure(409, "The model has changed. Refresh before editing.")
                root, desc = editable_asset(current, p)
                await require_image_video_source(s, current, p)
                intent = (
                    (
                        await s.execute(
                            text("""
                    SELECT * FROM workbench.surface_cut_intents
                    WHERE id=:id AND asset_id=:a AND workspace_id=:w AND actor_nt=:nt
                      AND source_revision=:rev AND expires_at>clock_timestamp() FOR UPDATE
                """),
                            {
                                "id": body.previewId,
                                "a": body.assetId,
                                "w": workspace,
                                "nt": p.nt,
                                "rev": body.expectedRevision,
                            },
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if (intent is None or intent["source_sha"] != desc["sha256"]
                    or intent["admin_role_create_time"] != delegated_role_time(p)):
                    failure(409, "The preview has expired or changed. Preview again.")
                active = await s.scalar(
                    text("""
                    SELECT EXISTS(SELECT 1 FROM workbench.asset_write_ops
                    WHERE asset_id=:id AND finished_at IS NULL)
                """),
                    {"id": body.assetId},
                )
                if active:
                    failure(409, "This model is currently being saved.")
                recipe = intent["recipe"]
                if not valid_stored_recipe(recipe, intent["source_sha"]):
                    failure(502, "Stored preview metadata is invalid.")
                expected_sha = intent["derived_sha"]
                faces = intent["result_faces"]
                prefix = root + "/ops/" + str(opid)
                await s.execute(
                    text("""
                    INSERT INTO workbench.asset_write_ops(
                      id,asset_id,request_id,requested_by,request_fingerprint,state,
                      previous_revision,previous_manifest,target_manifest,previous_dependencies,
                      previous_extra_files,previous_metadata,staging_map,lease_owner,lease_until,fence)
                    VALUES(:id,:a,:rid,:nt,:fp,'writing',:rev,CAST(:old AS jsonb),'{}',
                      CAST(:deps AS jsonb),CAST(:extras AS jsonb),CAST(:meta AS jsonb),
                      CAST(:plan AS jsonb),:owner,clock_timestamp()+interval '15 minutes',1)
                """),
                    {
                        "id": opid,
                        "a": body.assetId,
                        "rid": body.requestId,
                        "nt": p.nt,
                        "fp": fp,
                        "rev": body.expectedRevision,
                        "old": jsonstr(current["file_manifest"]),
                        "deps": jsonstr(current["assembly_dependencies"]),
                        "extras": jsonstr(current["extra_files"]),
                        "meta": jsonstr(current["dimensions"] or {}),
                        "plan": jsonstr({"prefix": prefix, "operation": "surface-cut"}),
                        "owner": owner,
                    },
                )
                await s.execute(
                    text("DELETE FROM workbench.surface_cut_intents WHERE id=:id"),
                    {"id": body.previewId},
                )

            # The commit of the claim consumes the receipt. No external IO while row locks held.
            async def guard():
                async with db.transaction() as s:
                    found = await s.scalar(
                        text("""
                        UPDATE workbench.asset_write_ops
                        SET lease_until=clock_timestamp()+interval '15 minutes',updated_at=clock_timestamp()
                        WHERE id=:id AND lease_owner=:o AND state='writing' AND lease_until>clock_timestamp()
                        RETURNING id
                    """),
                        {"id": opid, "o": owner},
                    )
                    if found is None:
                        failure(409, "Surface cut ownership has expired.")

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
                        cacheScope=str(workspace),
                    ),
                    limiter=threads,
                )
                def verified_display():
                    validate_render_data("preview-views", display, interaction_proxy=True, strict=True)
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
                model, keys, manifest, _ = await _write_set(
                    storage, current["bucket"], prefix, "glb", derivative, views, guard=guard,
                    view_names=PREVIEW_VIEWS
                )
                p = await fresh_identity(identity, request, p, write=True)
                committing = True
                async with db.transaction() as s:
                    await recheck_workspace(s, p)
                    await lock_names(s, workspace)
                    latest = await load_target(s, p, body, lock=True)
                    if latest["file_manifest"] != current["file_manifest"]:
                        failure(409, "The model has changed.")
                    lease = await s.scalar(
                        text("""
                        SELECT id FROM workbench.asset_write_ops WHERE id=:id AND lease_owner=:o
                        AND state='writing' AND lease_until>clock_timestamp() FOR UPDATE
                    """),
                        {"id": opid, "o": owner},
                    )
                    if lease is None:
                        failure(409, "Surface cut ownership has expired.")
                    revision = latest["revision"] + 1
                    params = {
                        "id": body.assetId,
                        "model": model,
                        "keys": jsonstr(keys),
                        "manifest": jsonstr(manifest),
                        "meta": jsonstr(meta),
                        "rev": revision,
                        "op": opid,
                        "o": owner,
                    }
                    await s.execute(
                        text("""
                        UPDATE workbench.assets SET model_key=:model,preview_keys=CAST(:keys AS jsonb),
                        file_manifest=CAST(:manifest AS jsonb),dimensions=CAST(:meta AS jsonb),
                        revision=:rev,updated_at=clock_timestamp() WHERE id=:id
                    """),
                        params,
                    )
                    await s.execute(
                        text("""
                        UPDATE workbench.asset_write_ops SET state='done',
                        target_manifest=CAST(:manifest AS jsonb),target_metadata=CAST(:meta AS jsonb),
                        finished_at=clock_timestamp(),updated_at=clock_timestamp(),lease_owner=NULL,
                        lease_until=NULL,gc_after=clock_timestamp()+interval '1 hour'
                        WHERE id=:op AND lease_owner=:o
                    """),
                        params,
                    )
                return success({"id": str(body.assetId), "revision": revision})
            except BaseException as exc:
                if not committing or isinstance(exc, HTTPException):
                    # No attempted commit (or an explicit in-transaction rejection): retire only the fenced candidate.
                    # Cancellation/process interruption is handled by the existing stale writer sweeper.
                    try:
                        await asyncio.shield(_mark_failed(db, opid, owner))
                    except BaseException:
                        pass
                # Commit response can be ambiguous. Never mark/delete candidate after commit began;
                # retry same requestID resolves a persisted receipt or needs recovery.
                raise

    return router
