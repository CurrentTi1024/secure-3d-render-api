"""Production V2.3 metadata and protected preview routes; SQL schema is explicit."""

import asyncio
import base64
import hashlib
import io
import json
import random
import re
import unicodedata
from functools import wraps
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from PIL import Image
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
    model_validator,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ..access_policy import POLICY_GROUP
from ..preview_views import ORTHOGONAL_VIEWS, PREVIEW_VIEWS, available_views
from ..protected_png import validate_png_container, validate_provider_preview
from ..render_response import _png as verify_render_png
from ..render_response import valid_number, validate_render_data
from ..robot_library_import import _detect
from ..robot_library_upload import InvalidRobotUpload
from .identity import (
    Principal,
    fresh_identity,
    recheck_admin,
    recheck_workspace,
    require_admin,
    require_workspace,
)

VIEWS = ORTHOGONAL_VIEWS
PUBLIC_GROUPS = ("vendor", "category")
PNG_LIMIT = 8 * 1024**2
MODEL_LIMIT = 32 * 1024**2
MAX_PAGE = 100000
MIME = {"glb": "model/gltf-binary", "urdf": "application/xml", "zip": "application/zip",
        "7z": "application/x-7z-compressed", "assembly_json": "application/json"}


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Page(Body):
    page: StrictInt = Field(default=1, ge=1, le=MAX_PAGE)
    pageSize: Literal[9, 18, 36] = 9


class ConfigQuery(Page):
    group: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    keyword: str = Field(default="", max_length=128)
    includeInactive: StrictBool = False


class RequestIdBody(Body):
    requestId: UUID
    _new_id_ok: bool = PrivateAttr(default=False)

    @model_validator(mode="wrap")
    @classmethod
    def check_new_id(cls, raw, handler):
        result = handler(raw)
        value = raw.get("requestId") if isinstance(raw, dict) else result.requestId
        result._new_id_ok = result.requestId.version == 4 and str(result.requestId) == str(value)
        return result


class Mutation(RequestIdBody):
    expectedRevision: StrictInt = Field(ge=0, le=2**53 - 1)


class ConfigUpsert(RequestIdBody):
    id: UUID | None = None
    group: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    key: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")
    displayName: str = Field(min_length=1, max_length=256)
    value: dict = Field(default_factory=dict)
    active: StrictBool = True
    expectedRevision: StrictInt | None = Field(default=None, ge=0, le=2**53 - 1)


class ConfigDelete(Mutation):
    id: UUID


class RuntimeChanges(Body):
    workerMaxActive: StrictInt | None = Field(default=None, ge=0, le=1000)
    maxActive: StrictInt | None = Field(default=None, ge=0, le=10000)
    maxStarts: StrictInt | None = Field(default=None, ge=0, le=1000)
    windowSeconds: StrictInt | None = Field(default=None, ge=1, le=86400)
    leaseSeconds: StrictInt | None = Field(default=None, ge=30, le=3600)
    heartbeatSeconds: StrictInt | None = Field(default=None, ge=1, le=300)
    pollSeconds: StrictInt | None = Field(default=None, ge=1, le=300)
    busyBaseSeconds: StrictInt | None = Field(default=None, ge=1, le=60)
    busyMaxSeconds: StrictInt | None = Field(default=None, ge=1, le=60)
    busyAlertSeconds: StrictInt | None = Field(default=None, ge=1, le=86400)
    busyCooldownSeconds: StrictInt | None = Field(default=None, ge=1, le=3600)
    executeDeadlineSeconds: StrictInt | None = Field(default=None, ge=1, le=120)
    dispatchGrantWindowSeconds: StrictInt | None = Field(default=None, ge=2, le=300)
    reconcileAfterSeconds: StrictInt | None = Field(default=None, ge=1, le=86400)
    reconcileIntervalSeconds: StrictInt | None = Field(default=None, ge=1, le=3600)
    providerProtocol: Literal["receipt_v23", "callback_v24"] | None = None
    admissionOpen: StrictBool | None = None


class RuntimeUpdate(Mutation):
    scope: Literal["global", "image_video", "text"]
    changes: RuntimeChanges


class AssetList(Page):
    scope: Literal["single", "assembly", "library", "published"]
    keyword: str = Field(default="", max_length=128)
    categoryId: UUID | None = None
    vendorIds: list[UUID] = Field(default_factory=list, max_length=100)
    excludeAssetId: UUID | None = None
    includeUnlisted: StrictBool = False


class AssetAddress(Body):
    # Shared with editor/open; admin-only draft flags must never enter editor.
    assetId: UUID
    source: Literal["workspace", "library"] = "workspace"


class AssetDetailAddress(AssetAddress):
    includeUnlisted: StrictBool = False


class Preview(AssetDetailAddress):
    expectedRevision: StrictInt = Field(ge=0, le=2**53 - 1)
    view: Literal["front", "back", "left", "right", "top", "bottom", "iso"]
    thumbnail: StrictBool = False


class AssetRename(Mutation):
    assetId: UUID
    name: str = Field(min_length=1, max_length=128)


class AssetDelete(Mutation):
    assetId: UUID


class Reference(Mutation):
    assetId: UUID
    referenceUrl: str | None = Field(max_length=2048)


class LibraryUpdate(Mutation):
    assetId: UUID
    name: str = Field(min_length=1, max_length=256)
    vendorId: UUID
    categoryId: UUID
    referenceUrl: str | None = Field(max_length=2048)


class Visibility(Mutation):
    assetId: UUID
    visible: StrictBool


def success(data):
    return {"code": 0, "message": "Success", "data": jsonable_encoder(data)}


def failure(code, msg):
    raise HTTPException(code, msg)


def fingerprint(body, *, actor: str, operation: str):
    raw = json.dumps(
        [actor, operation, body.model_dump(mode="json")],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def jsonstr(v):
    return json.dumps(
        v, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    )


def normalized_name(value, *, limit=128):
    value = unicodedata.normalize("NFKC", value).strip()
    if not 1 <= len(value) <= limit or any(
        not c.isprintable() or c in '\\/<>:*?"|' for c in value
    ):
        failure(422, "Enter a valid model name.")
    return value


def _norm(v):
    return " ".join(unicodedata.normalize("NFKC", v).split()).casefold()


async def lock_names(session, workspace):
    await session.execute(
        text("""
        SELECT pg_advisory_xact_lock(hashtextextended('workshop-name:' || CAST(CAST(:id AS uuid) AS text),0))
    """),
        {"id": workspace},
    )


async def assert_name_available(session, workspace, name, skip=None, *, skip_job=None):
    rows = (
        await session.execute(
            text("""
        SELECT a.id,a.name,e.job_id FROM workbench.assets a
        LEFT JOIN workbench.job_execute_log e ON e.id=a.attempt_id
        WHERE a.workspace_id=:workspace AND a.state IN ('staging','pending_review','saved')
          AND a.deleted_at IS NULL
        UNION ALL
        SELECT j.id,j.name,j.id AS job_id FROM workbench.generation_jobs j
        WHERE j.workspace_id=:workspace AND j.input_state='uploading'
          AND j.upload_lease_until>clock_timestamp()
    """),
            {"workspace": workspace},
        )
    ).all()
    if any(r.id != skip and (skip_job is None or r.job_id != skip_job)
           and _norm(r.name) == _norm(name) for r in rows):
        failure(409, "This model name is already in use in the workspace.")


async def lock_library_names(session):
    # Shared by uploads, retries, metadata edits and deletes.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('workshop-library-names',0))"))


async def assert_library_name_available(session, vendor, category, name, *, skip=None):
    rows = (await session.execute(text("""
        SELECT id,name FROM workbench.robot_library_assets
        WHERE vendor_id=:vendor AND category_id=:category AND deleted_at IS NULL
          AND creation_state IN ('staging','ready')
    """), {"vendor": vendor, "category": category})).all()
    if any(r.id != skip and _norm(r.name) == _norm(name) for r in rows):
        failure(409, "This model name is already in use in this vendor and category.")


def _replay(row, body, p, digest):
    if row["last_mutation_id"] == body.requestId:
        if row["last_mutation_actor"] != p.nt or row["last_mutation_fingerprint"] != digest:
            failure(409, "This request ID is already used for another operation.")
        return row["last_mutation_result"]
    return None


def _check_new_request(body):
    if not body._new_id_ok:
        failure(422, "A canonical UUIDv4 request ID is required.")


def _check_revision(row, expected):
    if row["revision"] != expected:
        failure(409, "The object has changed. Refresh before saving.")


def _config_name(row):
    value = row["value_json"]
    if not isinstance(value, dict):
        failure(502, "Stored configuration metadata is invalid.")
    name = value.get("displayName", row["config_key"])
    if not isinstance(name, str) or not 0 < len(name) <= 256 or not name.isprintable():
        failure(502, "Stored configuration metadata is invalid.")
    return name


def _config_item(row, *, public=False):
    name = _config_name(row)
    return {
        "id": str(row["id"]),
        "group": row["config_group"],
        "key": row["config_key"],
        "displayName": name,
        "value": {"displayName": name} if public else row["value_json"],
        "revision": row["revision"],
        "active": row["deleted_at"] is None,
    }


def _runtime_item(row):
    return {
        "scope": row["scope"],
        "revision": row["revision"],
        **{public: row[sql] for public, sql in RUNTIME_FIELDS.items()},
    }


RUNTIME_FIELDS = {
    "workerMaxActive": "worker_max_active",
    "maxActive": "max_active",
    "maxStarts": "max_starts",
    "windowSeconds": "window_seconds",
    "leaseSeconds": "lease_seconds",
    "heartbeatSeconds": "heartbeat_seconds",
    "pollSeconds": "poll_seconds",
    "busyBaseSeconds": "busy_base_seconds",
    "busyMaxSeconds": "busy_max_seconds",
    "busyAlertSeconds": "busy_alert_seconds",
    "busyCooldownSeconds": "busy_cooldown_seconds",
    "executeDeadlineSeconds": "execute_deadline_seconds",
    "dispatchGrantWindowSeconds": "dispatch_grant_window_seconds",
    "reconcileAfterSeconds": "reconcile_after_seconds",
    "reconcileIntervalSeconds": "reconcile_interval_seconds",
    "providerProtocol": "provider_protocol",
    "admissionOpen": "admission_open",
}


def public_display_stats(meta):
    keys = ("approximate", "originalTriangles", "renderedTriangles")
    if (
        type(meta.get("approximate")) is bool
        and type(meta.get("originalTriangles")) is int
        and type(meta.get("renderedTriangles")) is int
        and 0 < meta["renderedTriangles"] <= min(meta["originalTriangles"], 1_000_000)
        and 0 < meta["originalTriangles"] <= 3_000_000
        and meta["approximate"] == (meta["renderedTriangles"] < meta["originalTriangles"])
    ):
        return {key: meta[key] for key in keys}
    return {}


def _manifest_views(row, *, strict=False):
    """Validate committed allocation and roles, not just advertised view names."""
    keys, manifest = row.get("preview_keys"), row.get("file_manifest")
    fmt, model = row.get("format"), row.get("model_key")
    valid = isinstance(keys, dict) and isinstance(manifest, dict) and fmt in MIME
    if valid:
        names = set(keys)
        valid = names in (set(ORTHOGONAL_VIEWS), set(PREVIEW_VIEWS))
        valid = valid and set(manifest) == names | {"model"}
        if valid:
            allocated = {"model": model, **keys}
            for role, key in allocated.items():
                desc = manifest[role]
                expected = MIME[fmt] if role == "model" else "image/png"
                if not _desc_valid(desc, content_type=expected,
                                   limit=MODEL_LIMIT if role == "model" else PNG_LIMIT) or desc["key"] != key:
                    valid = False
                    break
            if valid:
                valid = len(set(allocated.values())) == len(allocated)
    if not valid:
        if strict:
            failure(502, "Stored model manifest is invalid.")
        return []
    return available_views(manifest, keys)


def _dims(value):
    if (not isinstance(value, list) or len(value) != 3 or
            not all(valid_number(x) and 1e-6 <= x <= 1e10 for x in value)):
        failure(502, "Stored model dimensions are invalid.")
    return value


def _stats(meta, *, strict):
    result = public_display_stats(meta)
    if strict and any(k in meta for k in ("approximate", "originalTriangles", "renderedTriangles")) and not result:
        failure(502, "Stored model display metadata is invalid.")
    return result


def _rig_meta(rig, preset):
    if rig is None:
        links, controls = [], []
    else:
        if not isinstance(rig, dict):
            failure(502, "Stored model rig is invalid.")
        validate_render_data("rig", rig, strict=True)
        links, controls = rig["links"], rig["controls"]
    ranges = {c["name"]: (c["lower"], c["upper"]) for c in controls}
    if not isinstance(preset, dict) or len(preset) > 256 or any(
            name not in ranges or not valid_number(v) or not ranges[name][0] <= v <= ranges[name][1]
            for name, v in preset.items()):
        failure(502, "Stored model joint preset is invalid.")
    return {"links": links, "controls": controls, "jointPreset": preset}


def _unique_json(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate metadata field")
    return result


def _library_meta(data, fmt):
    try:
        meta = json.loads(data, object_pairs_hook=_unique_json)
        if not isinstance(meta, dict) or meta.get("format") != fmt:
            raise ValueError
        if meta.get("render_model") != (None if fmt == "glb" else "render.glb"):
            raise ValueError
        if fmt != "glb" and meta.get("rig") is None:
            raise ValueError
        if fmt == "glb" and meta.get("rig") is not None:
            raise ValueError
        result = {"dimensionsMm": _dims(meta["dimensions_mm"]),
                  **_stats(meta, strict=True), **_rig_meta(meta.get("rig"), {})}
    except (ValueError, KeyError, TypeError, RecursionError, UnicodeError):
        failure(502, "Stored model metadata is invalid.")
    return result


def _library_extras(row, *, required=False):
    extras = row.get("extra_files")
    if not isinstance(extras, list):
        failure(502, "Stored model extra files are invalid.")
    found = {}
    primary = {row["model_key"], *row["preview_keys"].values()}
    for desc in extras:
        if not isinstance(desc, dict):
            failure(502, "Stored model extra files are invalid.")
        role = desc.get("role")
        if role not in ("metadata", "derived_glb") or role in found:
            failure(502, "Stored model extra files are invalid.")
        expected, limit = ("application/json", 256*1024) if role == "metadata" else (MIME["glb"], MODEL_LIMIT)
        if not _desc_valid(desc, content_type=expected, limit=limit) or desc["key"] in primary:
            failure(502, "Stored model extra files are invalid.")
        primary.add(desc["key"])
        found[role] = desc
    expected_roles = {"metadata"} if row["format"] == "glb" else {"metadata", "derived_glb"}
    if (required and set(found) != expected_roles) or not set(found) <= expected_roles:
        failure(502, "Stored model extra files are incomplete.")
    return found


def _model_format(raw, fmt):
    try:
        if _detect(raw) != fmt:
            raise ValueError
    except (InvalidRobotUpload, ValueError):
        failure(502, "Stored model format is invalid.")


def _metadata(row, library=False, *, detail=False, show_visibility=False):
    source = "library" if library else row["source"]
    kind = "single" if library else row["kind"]
    out = {
        "id": str(row["id"]),
        "kind": kind,
        "source": source,
        "name": row["name"],
        "format": "assembly" if row["format"] == "assembly_json" else row["format"],
        "revision": row["revision"],
        "availableViews": _manifest_views(row, strict=detail),
        "calibrated": library,
        "locked": library,
        "editable": not library and row["editable"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if library:
        out.update(
            {
                "vendorId": str(row["vendor_id"]),
                "categoryId": str(row["category_id"]),
                "vendor": row.get("vendor_slug"),
                "category": row.get("category_slug"),
                "vendorName": row.get("vendor_name"),
                "categoryName": row.get("category_name"),
                "referenceUrl": row["reference_url"],
            }
        )
        if show_visibility:
            out.update(visible=row["visible"], status="published" if row["visible"] else "unlisted")
        metadata_entry = next(
            (v for v in row["extra_files"] if isinstance(v, dict) and v.get("role") == "metadata"), {}
        )
        out.update(_stats(metadata_entry, strict=detail))
    else:
        d = row.get("dimensions")
        if d is None:
            d = {}
        if not isinstance(d, dict):
            failure(502, "Stored model metadata is invalid.")
        out.update(_stats(d, strict=detail))
        for field, source_field in (("dimensionsMm", "dimensionsMm" if "dimensionsMm" in d else "dimensions_mm"),
                                    ("baseDimensionsMm", "baseDimensionsMm")):
            if source_field in d:
                try:
                    out[field] = _dims(d[source_field])
                except HTTPException:
                    if detail:
                        raise
        out["calibrated"] = d.get("calibrated") is True
        out["locked"] = not row["editable"]
        if detail:
            out.update(_rig_meta(d.get("rig"), row["joint_preset"]))
    return out


LIBRARY_SELECT = """
SELECT a.*, v.config_key AS vendor_slug, c.config_key AS category_slug,
 v.value_json->>'displayName' AS vendor_name,c.value_json->>'displayName' AS category_name
FROM workbench.robot_library_assets a
JOIN workbench.common_configs v ON v.id=a.vendor_id AND v.config_group='vendor'
JOIN workbench.common_configs c ON c.id=a.category_id AND c.config_group='category'
"""


def _desc_valid(desc, *, content_type=None, limit=MODEL_LIMIT):
    return (
        isinstance(desc, dict)
        and isinstance(desc.get("key"), str)
        and re.fullmatch(r"[A-Za-z0-9_./-]{1,1024}", desc["key"]) is not None
        and not any(x in ("", ".", "..") for x in desc["key"].split("/"))
        and type(desc.get("bytes")) is int
        and 0 < desc["bytes"] <= limit
        and isinstance(desc.get("sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", desc["sha256"])
        and isinstance(desc.get("etag"), str)
        and 0 < len(desc["etag"]) <= 256
        and isinstance(desc.get("contentType"), str)
        and (content_type is None or desc["contentType"] == content_type)
    )


async def get_verified(storage, bucket, desc, *, content_type=None, limit=MODEL_LIMIT):
    if storage is None:
        failure(503, "Object storage is not configured.")
    if bucket != storage.bucket or not _desc_valid(
        desc, content_type=content_type, limit=limit
    ):
        failure(502, "Stored object metadata is invalid.")
    try:
        raw = await storage.get(bucket, desc["key"], limit)
    except FileNotFoundError:
        failure(502, "Stored object could not be verified.")
    except (OSError, TimeoutError):
        failure(503, "Object storage is temporarily unavailable.")
    except ValueError:
        failure(502, "Stored object could not be verified.")
    data = raw.data
    if (
        not isinstance(data, bytes)
        or len(data) != desc["bytes"]
        or hashlib.sha256(data).hexdigest() != desc["sha256"]
        or raw.content_type.split(";", 1)[0].lower() != desc["contentType"].lower()
    ):
        failure(502, "Stored object integrity verification failed.")
    return data


def _png(data, thumbnail):
    try:
        validate_png_container(data, limit=PNG_LIMIT)
        with Image.open(io.BytesIO(data), formats=["PNG"]) as im:
            if (
                im.n_frames != 1
                or not 0 < im.width <= 8192
                or not 0 < im.height <= 8192
                or im.width * im.height > 16_777_216
            ):
                raise ValueError
            im.verify()
        with Image.open(io.BytesIO(data), formats=["PNG"]) as im:
            im.load()
            if thumbnail:
                im.thumbnail((320, 224))
                buf = io.BytesIO()
                im.save(buf, "PNG")
                return buf.getvalue()
        return data
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        failure(502, "Stored preview is invalid.")


def _reference(value):
    if value is None:
        return None
    if any(c.isspace() or not c.isprintable() or c == chr(92) for c in value):
        failure(422, "Reference URL must be an absolute HTTP or HTTPS URL.")
    try:
        url = urlsplit(value)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.password is not None
        ):
            raise ValueError
        _ = url.port
    except ValueError:
        failure(422, "Reference URL must be an absolute HTTP or HTTPS URL.")
    return value


async def asset_row(session, p, ident, source, *, allow_admin_unlisted=False, lock=False):
    if source == "library":
        query = (
            LIBRARY_SELECT
            + " WHERE a.id=:id AND a.deleted_at IS NULL AND a.creation_state='ready'"
        )
        if not (allow_admin_unlisted and p.is_admin):
            query += " AND a.visible"
        if lock:
            query += " FOR UPDATE OF a"
        row = (await session.execute(text(query), {"id": ident})).mappings().one_or_none()
    else:
        workspace = require_workspace(p)
        query = """SELECT * FROM workbench.assets WHERE id=:id AND workspace_id=:workspace
                   AND state='saved' AND deleted_at IS NULL"""
        if lock:
            query += " FOR UPDATE"
        row = (
            (await session.execute(text(query), {"id": ident, "workspace": workspace}))
            .mappings()
            .one_or_none()
        )
    if row is None:
        failure(404, "Model not found.")
    return row


async def _check_asset_access(session, p, source, include_unlisted):
    await recheck_workspace(session, p, write=False)
    if include_unlisted:
        require_admin(p)
        if source != "library":
            failure(422, "Unlisted models are only available in Robot Library.")
        if p.owns_active_team:
            await recheck_admin(session, p)


def _retry_read_snapshot(handler):
    """Retry only a read-only REPEATABLE READ handler on PostgreSQL 40001.

    A concurrent role watermark or roster UPDATE can invalidate an otherwise
    authorized read's snapshot at SELECT FOR SHARE. Preserve both the locks
    and snapshot consistency: the failed transaction has fully unwound before
    retry, and the original Principal must pass the live authorization guard
    again. Never wrap mutation handlers or retry an authorization denial.
    Up to five jittered retries (maximum 465ms total backoff) accommodate
    consecutive concurrent official identity watermark refreshes.
    """
    @wraps(handler)
    async def run(*args, **kwargs):
        for attempt in range(6):
            try:
                return await handler(*args, **kwargs)
            except DBAPIError as exc:
                sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
                if sqlstate != "40001" or attempt == 5:
                    raise
                await asyncio.sleep(0.01 * (2 ** attempt) * random.uniform(0.5, 1.5))

    return run


def create_metadata_router(db, identity, storage=None, *, surface_cut_enabled=False):
    router = APIRouter(prefix="/api/workbench/v1")
    reader = identity.resolve if hasattr(identity, "resolve") else identity
    png_slots = CapacityLimiter(2)
    protected_io = asyncio.BoundedSemaphore(2)

    async def acquire_protected_io():
        try:
            async with asyncio.timeout(3):
                await protected_io.acquire()
        except TimeoutError:
            failure(503, "Protected model read capacity is busy.")
        try:
            yield
        finally:
            protected_io.release()

    @router.post("/access/context")
    async def context(_: Body, p: Principal = Depends(reader)):
        return success(
            {
                "actorNt": p.nt,
                "actorName": p.actor_name,
                "readOnly": p.read_only,
                "isAdmin": p.is_admin,
                "role": p.role,
                "isSuperAdmin": p.is_super_admin,
                "actorUserId": p.actor_user_id,
                "actorDepartmentId": p.actor_department_id,
                "actorDepartmentName": p.actor_department_name,
                "workspaces": list(p.workspaces),
                "activeWorkspaceId": str(p.workspace_id) if p.workspace_id else None,
                "permissions": {
                    "canRead": p.can_read,
                    "canEdit": p.can_edit,
                    "canSubmitRegistration": p.can_submit_registration,
                },
                "libraryAdmin": bool(p.is_admin and p.can_read),
                "features": {"surfaceCut": bool(surface_cut_enabled and p.can_edit)},
            }
        )

    @router.post("/config/query")
    @_retry_read_snapshot
    async def config_query(body: ConfigQuery, p: Principal = Depends(reader)):
        if body.group == POLICY_GROUP:
            failure(403, "This configuration is operator-managed.")
        if (
            body.includeInactive or (body.group is not None and body.group not in PUBLIC_GROUPS)
        ) and not p.is_admin:
            failure(403, "Administrator access is required.")
        groups = [body.group] if body.group else ([] if p.is_admin else list(PUBLIC_GROUPS))
        filters = [
            "config_group<>:policy_group",
            "(:all_groups OR config_group = ANY(CAST(:groups AS text[])))",
            "(:inactive OR deleted_at IS NULL)",
            "(strpos(lower(config_key), lower(:keyword))>0 OR strpos(lower(coalesce(value_json->>'displayName','')),lower(:keyword))>0 OR :keyword='')",
        ]
        params = {
            "policy_group": POLICY_GROUP,
            "all_groups": p.is_admin and not body.group,
            "groups": groups,
            "inactive": body.includeInactive,
            "keyword": body.keyword.strip(),
            "off": (body.page - 1) * body.pageSize,
            "size": body.pageSize,
        }
        sql = " FROM workbench.common_configs WHERE " + " AND ".join(filters)
        async with db.transaction() as s:
            await s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            await recheck_workspace(s, p, write=False)
            if p.is_admin and p.owns_active_team:
                await recheck_admin(s, p)
            total = await s.scalar(text("SELECT count(*)" + sql), params)
            rows = (
                (
                    await s.execute(
                        text(
                            "SELECT *"
                            + sql
                            + " ORDER BY config_group,config_key,id LIMIT :size OFFSET :off"
                        ),
                        params,
                    )
                )
                .mappings()
                .all()
            )
        return success(
            {
                "items": [_config_item(r, public=not p.is_admin) for r in rows],
                "total": total,
                "page": body.page,
                "pageSize": body.pageSize,
            }
        )

    @router.post("/config/upsert")
    async def config_upsert(body: ConfigUpsert, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        if body.group == POLICY_GROUP:
            failure(403, "This configuration is operator-managed.")
        name = " ".join(unicodedata.normalize("NFKC", body.displayName).split())
        if not name or len(name) > 256 or any(not c.isprintable() for c in name):
            failure(422, "Enter a valid configuration display name.")
        value = {**body.value, "displayName": name}
        encoded = jsonstr(value)
        if len(encoded.encode()) > 8192:
            failure(422, "Configuration value is too large.")
        digest = fingerprint(body, actor=p.nt, operation="config/upsert")
        try:
            async with db.transaction() as s:
                await recheck_admin(s, p, write=True)
                await s.execute(
                    text(
                        "SELECT pg_advisory_xact_lock(hashtextextended('workshop-config:' || :g,0))"
                    ),
                    {"g": body.group},
                )
                if body.id is None:
                    if body.expectedRevision is not None:
                        failure(422, "Do not set a revision for creation.")
                    key = body.key
                    if key is None:
                        stem = re.sub(
                            r"[^a-z0-9]+",
                            "-",
                            unicodedata.normalize("NFKD", name)
                            .encode("ascii", "ignore")
                            .decode()
                            .lower(),
                        ).strip("-")[:80]
                        key = stem or hashlib.sha256(name.encode()).hexdigest()[:20]
                    row = (
                        (
                            await s.execute(
                                text(
                                    "SELECT * FROM workbench.common_configs WHERE config_group=:g AND config_key=:k FOR UPDATE"
                                ),
                                {"g": body.group, "k": key},
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if row:
                        replay = _replay(row, body, p, digest)
                        if replay is not None:
                            return success(replay)
                        failure(409, "This configuration key already exists.")
                    _check_new_request(body)
                    ident = uuid4()
                    oldrev = None
                else:
                    row = (
                        (
                            await s.execute(
                                text(
                                    "SELECT * FROM workbench.common_configs WHERE id=:id AND config_group=:g FOR UPDATE"
                                ),
                                {"id": body.id, "g": body.group},
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if row is None:
                        failure(404, "Configuration not found.")
                    replay = _replay(row, body, p, digest)
                    if replay is not None:
                        return success(replay)
                    _check_new_request(body)
                    _check_revision(row, body.expectedRevision)
                    key = row["config_key"]
                    if body.key is not None and body.key != key:
                        failure(422, "Configuration keys cannot be changed.")
                    ident, oldrev = row["id"], row["revision"]
                if body.group in PUBLIC_GROUPS:
                    others = (
                        (
                            await s.execute(
                                text(
                                    "SELECT id,value_json FROM workbench.common_configs WHERE config_group=:g"
                                ),
                                {"g": body.group},
                            )
                        )
                        .mappings()
                        .all()
                    )
                    if any(
                        r["id"] != ident
                        and _norm(r["value_json"].get("displayName", "")) == _norm(name)
                        for r in others
                    ):
                        failure(409, "This configuration display name already exists.")
                rev = 0 if oldrev is None else oldrev + 1
                result = {
                    "id": str(ident),
                    "group": body.group,
                    "key": key,
                    "displayName": name,
                    "value": value,
                    "revision": rev,
                    "active": body.active,
                }
                params = {
                    "id": ident,
                    "g": body.group,
                    "k": key,
                    "v": encoded,
                    "a": p.nt,
                    "rid": body.requestId,
                    "fp": digest,
                    "receipt": jsonstr(result),
                    "active": body.active,
                }
                if oldrev is None:
                    sql = """INSERT INTO workbench.common_configs(id,config_group,config_key,value_json,created_by,updated_by,deleted_by,deleted_at,last_mutation_id,last_mutation_actor,last_mutation_fingerprint,last_mutation_result)
                    VALUES(:id,:g,:k,CAST(:v AS jsonb),:a,:a,CASE WHEN :active THEN NULL ELSE :a END,CASE WHEN :active THEN NULL ELSE clock_timestamp() END,:rid,:a,:fp,CAST(:receipt AS jsonb))"""
                else:
                    sql = """UPDATE workbench.common_configs SET value_json=CAST(:v AS jsonb),revision=revision+1,updated_by=:a,updated_at=clock_timestamp(),deleted_by=CASE WHEN :active THEN NULL ELSE :a END,deleted_at=CASE WHEN :active THEN NULL ELSE clock_timestamp() END,last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""
                await s.execute(text(sql), params)
        except IntegrityError:
            failure(409, "This configuration key already exists.")
        return success(result)

    @router.post("/config/delete")
    async def config_delete(body: ConfigDelete, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        digest = fingerprint(body, actor=p.nt, operation="config/delete")
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            # Discover group without a row lock; acquire in same order as upsert.
            group = await s.scalar(
                text("SELECT config_group FROM workbench.common_configs WHERE id=:id"),
                {"id": body.id},
            )
            if group is None:
                failure(404, "Configuration not found.")
            if group == POLICY_GROUP:
                failure(403, "This configuration is operator-managed.")
            await s.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended('workshop-config:' || :g,0))"
                ),
                {"g": group},
            )
            row = (
                (
                    await s.execute(
                        text("SELECT * FROM workbench.common_configs WHERE id=:id FOR UPDATE"),
                        {"id": body.id},
                    )
                )
                .mappings()
                .one()
            )
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
            result = {"id": str(body.id), "revision": row["revision"] + 1, "active": False}
            await s.execute(
                text(
                    """UPDATE workbench.common_configs SET deleted_by=:a,deleted_at=coalesce(deleted_at,clock_timestamp()),updated_by=:a,updated_at=clock_timestamp(),revision=revision+1,last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""
                ),
                {
                    "id": body.id,
                    "a": p.nt,
                    "rid": body.requestId,
                    "fp": digest,
                    "receipt": jsonstr(result),
                },
            )
        return success(result)

    @router.post("/runtime/query")
    async def runtime_query(_: Body, p: Principal = Depends(reader)):
        require_admin(p)
        async with db.transaction() as s:
            await recheck_admin(s, p)
            rows = (
                (
                    await s.execute(
                        text("SELECT * FROM workbench.job_runtime_config ORDER BY scope")
                    )
                )
                .mappings()
                .all()
            )
        if {r["scope"] for r in rows} != {"global", "image_video", "text"}:
            failure(503, "Generation runtime configuration is unavailable.")
        return success({"items": [_runtime_item(r) for r in rows]})

    @router.post("/runtime/update")
    async def runtime_update(body: RuntimeUpdate, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        changes = body.changes.model_dump(exclude_unset=True)
        if not changes or any(v is None for v in changes.values()):
            failure(422, "Provide at least one non-null runtime setting.")
        digest = fingerprint(body, actor=p.nt, operation="runtime/update")
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            # Worker and editor take global before source; same order prevents deadlocks.
            locked = (
                (
                    await s.execute(
                        text("""SELECT * FROM workbench.job_runtime_config WHERE scope='global' OR scope=:scope
                ORDER BY CASE WHEN scope='global' THEN 0 ELSE 1 END FOR UPDATE"""),
                        {"scope": body.scope},
                    )
                )
                .mappings()
                .all()
            )
            row = next((x for x in locked if x["scope"] == body.scope), None)
            if row is None:
                failure(503, "Generation runtime configuration is unavailable.")
            if row["last_request_id"] == body.requestId:
                if row["last_request_fingerprint"] != digest:
                    failure(409, "This request ID is already used for another operation.")
                return success(row["last_request_result"])
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
            values = {**_runtime_item(row), **changes, "revision": row["revision"] + 1}
            if 2 * values["heartbeatSeconds"] >= values["leaseSeconds"]:
                failure(422, "Heartbeat interval must be less than half the lease duration.")
            if (
                values["busyBaseSeconds"] > values["busyMaxSeconds"]
                or values["executeDeadlineSeconds"] >= values["dispatchGrantWindowSeconds"]
            ):
                failure(422, "Invalid retry or dispatch deadline settings.")
            if (
                body.scope == "global"
                and {"providerProtocol", "admissionOpen"} & changes.keys()
            ):
                failure(
                    422,
                    "Provider protocol and admission gate apply only to generation sources.",
                )
            switching = values["providerProtocol"] != row["provider_protocol"]
            if switching:
                if (
                    row["max_active"]
                    or values["maxActive"]
                    or row["admission_open"]
                    or values["admissionOpen"]
                ):
                    failure(
                        409,
                        "Close source admission and drain all jobs before protocol change.",
                    )
                unfinished = await s.scalar(
                    text("""SELECT EXISTS (SELECT 1 FROM workbench.generation_jobs j
                  WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
                  AND (j.input_state='uploading' OR EXISTS(
                  SELECT 1 FROM workbench.job_execute_log e WHERE e.job_id=j.id AND e.finished_at IS NULL)))"""),
                    {"scope": body.scope},
                )
                if unfinished:
                    failure(409, "Generation source jobs or uploads are still active.")
                # Shared ledger already counts both protocols. Text cutover preserves
                # complete history and cannot pause Image; retain historical Image barrier.
                if body.scope == "image_video":
                    await s.execute(
                        text("""UPDATE workbench.job_runtime_config SET rate_paused_until=greatest(
                    rate_paused_until,clock_timestamp()+make_interval(secs=>window_seconds))""")
                    )
            if values["windowSeconds"] > row["window_seconds"]:
                await s.execute(
                    text("""UPDATE workbench.job_runtime_config SET rate_paused_until=greatest(
                  rate_paused_until,clock_timestamp()+make_interval(secs=>:window)) WHERE scope=:scope"""),
                    {"window": values["windowSeconds"], "scope": body.scope},
                )
            pairs = ", ".join(f"{RUNTIME_FIELDS[k]}=:{k}" for k in changes)
            await s.execute(
                text(
                    "UPDATE workbench.job_runtime_config SET "
                    + pairs
                    + ",revision=revision+1,updated_by=:actor,updated_at=clock_timestamp(),last_request_id=:rid,last_request_fingerprint=:fp,last_request_result=CAST(:receipt AS jsonb) WHERE scope=:scope"
                ),
                {
                    **changes,
                    "actor": p.nt,
                    "rid": body.requestId,
                    "fp": digest,
                    "receipt": jsonstr(values),
                    "scope": body.scope,
                },
            )
        return success(values)

    @router.post("/asset/list")
    @_retry_read_snapshot
    async def asset_list(body: AssetList, p: Principal = Depends(reader)):
        needle = body.keyword.strip()
        if body.includeUnlisted:
            require_admin(p)
            if body.scope != "library":
                failure(422, "Unlisted models are only available in Robot Library.")
        params = {
            "include_unlisted": body.includeUnlisted,
            "key": needle,
            "category": body.categoryId,
            "vendors": body.vendorIds,
            "all_vendors": not body.vendorIds,
            "exclude": body.excludeAssetId,
            "off": (body.page - 1) * body.pageSize,
            "size": body.pageSize,
        }
        async with db.transaction() as s:
            await s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            await _check_asset_access(s, p, "library" if body.scope == "library" else "workspace", body.includeUnlisted)
            if body.scope == "library":
                # Shared visibility/search scope; each facet ignores only its own selection.
                common = """ FROM workbench.robot_library_assets a
                    JOIN workbench.common_configs v ON v.id=a.vendor_id AND v.config_group='vendor'
                    JOIN workbench.common_configs c ON c.id=a.category_id AND c.config_group='category'
                    WHERE a.deleted_at IS NULL AND (a.visible OR :include_unlisted) AND a.creation_state='ready' AND
                    (CAST(:exclude AS uuid) IS NULL OR a.id<>:exclude) AND
                    (:key='' OR strpos(lower(a.name),lower(:key))>0)"""
                base = common + " AND (CAST(:category AS uuid) IS NULL OR a.category_id=:category)"
                chosen = " AND (:all_vendors OR a.vendor_id=ANY(CAST(:vendors AS uuid[])))"
                total = await s.scalar(text("SELECT count(*)" + base + chosen), params)
                fields = "SELECT a.*, v.config_key AS vendor_slug,c.config_key AS category_slug,v.value_json->>'displayName' AS vendor_name,c.value_json->>'displayName' AS category_name"
                rows = (
                    (
                        await s.execute(
                            text(
                                fields
                                + base
                                + chosen
                                + " ORDER BY a.updated_at DESC,a.id DESC LIMIT :size OFFSET :off"
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .all()
                )
                counts = (await s.execute(text(
                    "SELECT 'vendor' AS config_group,a.vendor_id AS id,count(*) AS count"
                    + base + " GROUP BY a.vendor_id UNION ALL "
                    + "SELECT 'category' AS config_group,a.category_id AS id,count(*) AS count"
                    + common + chosen + " GROUP BY a.category_id"
                ), params)).mappings().all()
                facet_counts = {(r["config_group"], r["id"]): r["count"] for r in counts}
                configs = (
                    (
                        await s.execute(
                            text("""SELECT id,config_group,config_key,value_json FROM workbench.common_configs cc
                    WHERE config_group IN ('vendor','category') AND (deleted_at IS NULL OR EXISTS
                      (SELECT 1 FROM workbench.robot_library_assets a WHERE a.deleted_at IS NULL AND (a.visible OR :include_unlisted) AND a.creation_state='ready'
                       AND (a.vendor_id=cc.id OR a.category_id=cc.id))) ORDER BY config_key,id"""),
                            params
                        )
                    )
                    .mappings()
                    .all()
                )

                def option(r):
                    return {
                        "id": str(r["id"]),
                        "slug": r["config_key"],
                        "displayName": _config_name(r),
                        "count": facet_counts.get((r["config_group"], r["id"]), 0),
                    }

                extra = {
                    "categories": [
                        option(r) for r in configs if r["config_group"] == "category"
                    ],
                    "vendors": [option(r) for r in configs if r["config_group"] == "vendor"],
                    "vendorFacets": [
                        option(r) for r in configs if r["config_group"] == "vendor"
                        and facet_counts.get(("vendor", r["id"]), 0) > 0
                    ],
                }
            else:
                if body.categoryId or body.vendorIds:
                    failure(422, "Category and vendor filters apply to Robot Library only.")
                params.update(workspace=require_workspace(p), scope=body.scope)
                base = """ FROM workbench.assets WHERE workspace_id=:workspace AND state='saved'
                   AND deleted_at IS NULL AND (CAST(:exclude AS uuid) IS NULL OR id<>:exclude)
                   AND ((:scope='published' AND published_ref IS NOT NULL) OR
                        (:scope<>'published' AND kind=:scope AND published_ref IS NULL))
                   AND (:key='' OR strpos(lower(name),lower(:key))>0)"""
                total = await s.scalar(text("SELECT count(*)" + base), params)
                rows = (
                    (
                        await s.execute(
                            text(
                                "SELECT *"
                                + base
                                + " ORDER BY updated_at DESC,id DESC LIMIT :size OFFSET :off"
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .all()
                )
                extra = {}
        return success(
            {
                "items": [_metadata(r, body.scope == "library", show_visibility=body.includeUnlisted) for r in rows],
                "total": total,
                "page": body.page,
                "pageSize": body.pageSize,
                **extra,
            }
        )

    @router.post("/asset/detail", dependencies=[Depends(acquire_protected_io)])
    async def asset_detail(
        body: AssetDetailAddress, request: Request, p: Principal = Depends(reader)
    ):
        async with db.transaction() as s:
            await _check_asset_access(s, p, body.source, body.includeUnlisted)
            row = await asset_row(s, p, body.assetId, body.source, allow_admin_unlisted=body.includeUnlisted)
        result = _metadata(row, body.source == "library", detail=True, show_visibility=body.includeUnlisted)
        if body.source == "library":
            # Ingest metadata is private and only the approved scalar rig/dimensions are projected.
            extra = _library_extras(row).get("metadata")
            if extra:
                data = await get_verified(storage, row["bucket"], extra,
                                          content_type="application/json", limit=256*1024)
                result.update(_library_meta(data, row["format"]))
        p = await fresh_identity(identity, request, p, admin=body.includeUnlisted)
        async with db.transaction() as s:
            await _check_asset_access(s, p, body.source, body.includeUnlisted)
            latest = await asset_row(s, p, body.assetId, body.source, allow_admin_unlisted=body.includeUnlisted)
            if any(latest.get(k) != row.get(k) for k in
                   ("revision", "file_manifest", "preview_keys", "extra_files", "format", "dimensions", "joint_preset")):
                failure(409, "The model has changed.")
        return success(result)

    @router.post("/asset/preview", response_class=Response, dependencies=[Depends(acquire_protected_io)])
    async def preview(body: Preview, request: Request, p: Principal = Depends(reader)):
        async with db.transaction() as s:
            await _check_asset_access(s, p, body.source, body.includeUnlisted)
            row = await asset_row(s, p, body.assetId, body.source, allow_admin_unlisted=body.includeUnlisted)
            _check_revision(row, body.expectedRevision)
        names = _manifest_views(row, strict=True)
        if body.view not in names:
            failure(404, "Preview view not available.")
        desc = row["file_manifest"].get(body.view)
        if not isinstance(desc, dict) or desc.get("key") != row["preview_keys"].get(body.view):
            failure(502, "Stored preview metadata is invalid.")
        data = await get_verified(
            storage, row["bucket"], desc, content_type="image/png", limit=PNG_LIMIT
        )
        def decode_preview():
            if len(names) == len(PREVIEW_VIEWS):
                if body.source == "workspace" and row["source"] == "ai":
                    try:
                        validate_provider_preview(data, require_visible=True)
                    except ValueError:
                        failure(502, "Stored preview is invalid.")
                else:
                    verify_render_png(base64.b64encode(data).decode("ascii"), (512,360), catalog_quality=body.source == "library")
                if not body.thumbnail:
                    # The strict path already decoded and verified the original PNG.
                    return data
            return _png(data, body.thumbnail)
        image = await to_thread.run_sync(decode_preview, limiter=png_slots)
        p = await fresh_identity(identity, request, p, admin=body.includeUnlisted)
        async with db.transaction() as s:
            await _check_asset_access(s, p, body.source, body.includeUnlisted)
            again = await asset_row(s, p, body.assetId, body.source, allow_admin_unlisted=body.includeUnlisted)
            if (
                again["revision"] != row["revision"]
                or again["file_manifest"] != row["file_manifest"]
                or again["preview_keys"] != row["preview_keys"]
            ):
                failure(409, "The model has changed. Refresh the preview.")
        return Response(
            image,
            media_type="image/png",
            headers={"Cache-Control": "private,no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.post("/asset/rename")
    async def asset_rename(body: AssetRename, p: Principal = Depends(reader)):
        workspace = require_workspace(p, write=True)
        name = normalized_name(body.name)
        digest = fingerprint(body, actor=p.nt, operation="asset/rename")
        async with db.transaction() as s:
            await recheck_workspace(s, p)
            await lock_names(s, workspace)
            row = await asset_row(s, p, body.assetId, "workspace", lock=True)
            if not row["editable"] or row["published_ref"] is not None:
                failure(403, "This model cannot be renamed.")
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
            if await s.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM workbench.asset_write_ops WHERE asset_id=:id AND finished_at IS NULL)"
                ),
                {"id": body.assetId},
            ):
                failure(409, "This model is currently being saved.")
            name = row["kind"].upper() + "-" + name
            await assert_name_available(s, workspace, name, skip=body.assetId)
            result = {"id": str(body.assetId), "revision": row["revision"] + 1}
            await s.execute(
                text("""UPDATE workbench.assets SET name=:name,revision=revision+1,updated_at=clock_timestamp(),
                last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""),
                {
                    "id": body.assetId,
                    "name": name,
                    "rid": body.requestId,
                    "a": p.nt,
                    "fp": digest,
                    "receipt": jsonstr(result),
                },
            )
        return success(result)

    @router.post("/asset/delete")
    async def asset_delete(body: AssetDelete, p: Principal = Depends(reader)):
        workspace = require_workspace(p, write=True)
        digest = fingerprint(body, actor=p.nt, operation="asset/delete")
        async with db.transaction() as s:
            await recheck_workspace(s, p)
            row = (
                (
                    await s.execute(
                        text(
                            "SELECT * FROM workbench.assets WHERE id=:id AND workspace_id=:w AND state='saved' FOR UPDATE"
                        ),
                        {"id": body.assetId, "w": workspace},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                failure(404, "Model not found.")
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            if row["deleted_at"] is not None:
                failure(404, "Model not found.")
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
            if row["published_ref"] is not None:
                failure(403, "Published models cannot be deleted.")
            if await s.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM workbench.asset_write_ops WHERE asset_id=:id AND finished_at IS NULL)"
                ),
                {"id": body.assetId},
            ):
                failure(409, "This model is currently being saved.")
            result = {"id": str(body.assetId), "revision": row["revision"] + 1, "deleted": True}
            await s.execute(
                text("""UPDATE workbench.assets SET deleted_by=:a,deleted_at=clock_timestamp(),updated_at=clock_timestamp(),revision=revision+1,
                last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""),
                {
                    "id": body.assetId,
                    "rid": body.requestId,
                    "a": p.nt,
                    "fp": digest,
                    "receipt": jsonstr(result),
                },
            )
        return success(result)

    @router.post("/library/update")
    async def library_update(body: LibraryUpdate, p: Principal = Depends(reader)):
        from .creation import _stock_options

        require_admin(p, write=True)
        name = normalized_name(body.name, limit=256)
        ref = _reference(body.referenceUrl)
        digest = fingerprint(body, actor=p.nt, operation="library/update")
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            await lock_library_names(s)
            row = await asset_row(s, p, body.assetId, "library", allow_admin_unlisted=True, lock=True)
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
            await _stock_options(s, body.vendorId, body.categoryId)
            await assert_library_name_available(s, body.vendorId, body.categoryId, name, skip=body.assetId)
            result = {
                "id": str(body.assetId), "revision": row["revision"] + 1,
                "name": name, "vendorId": str(body.vendorId), "categoryId": str(body.categoryId),
                "referenceUrl": ref,
            }
            # Immutable storage allocation: changing taxonomy does not move files,
            # invalidate existing saved assembly pins, or change publication state.
            await s.execute(text("""
                UPDATE workbench.robot_library_assets
                SET name=:name,vendor_id=:vendor,category_id=:category,reference_url=:ref,
                    revision=revision+1,updated_by=:actor,updated_at=clock_timestamp(),
                    last_mutation_id=:rid,last_mutation_actor=:actor,
                    last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb)
                WHERE id=:id
            """), {
                "id": body.assetId, "name": name, "vendor": body.vendorId, "category": body.categoryId,
                "ref": ref, "actor": p.nt, "rid": body.requestId,
                "fp": digest, "receipt": jsonstr(result),
            })
        return success(result)

    @router.post("/library/delete")
    async def library_delete(body: AssetDelete, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        digest = fingerprint(body, actor=p.nt, operation="library/delete")
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            await lock_library_names(s)
            row = (await s.execute(text("""
                SELECT * FROM workbench.robot_library_assets
                WHERE id=:id AND creation_state='ready' FOR UPDATE
            """), {"id": body.assetId})).mappings().one_or_none()
            if row is None:
                failure(404, "Model not found.")
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            if row["deleted_at"] is not None:
                failure(404, "Model not found.")
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
            result = {"id": str(body.assetId), "revision": row["revision"] + 1, "deleted": True}
            await s.execute(text("""
                UPDATE workbench.robot_library_assets
                SET visible=false,visibility_changed_by=:actor,visibility_changed_at=clock_timestamp(),
                    deleted_by=:actor,deleted_at=clock_timestamp(),
                    revision=revision+1,updated_by=:actor,updated_at=clock_timestamp(),
                    last_mutation_id=:rid,last_mutation_actor=:actor,
                    last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb)
                WHERE id=:id
            """), {
                "id": body.assetId, "actor": p.nt, "rid": body.requestId,
                "fp": digest, "receipt": jsonstr(result),
            })
        return success(result)

    @router.post("/library/reference")
    async def reference(body: Reference, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        url = _reference(body.referenceUrl)
        digest = fingerprint(body, actor=p.nt, operation="library/reference")
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            row = await asset_row(
                s, p, body.assetId, "library", allow_admin_unlisted=True, lock=True
            )
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
            result = {
                "id": str(body.assetId),
                "revision": row["revision"] + 1,
                "referenceUrl": url,
            }
            await s.execute(
                text("""UPDATE workbench.robot_library_assets SET reference_url=:url,revision=revision+1,updated_by=:a,updated_at=clock_timestamp(),
                last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""),
                {
                    "id": body.assetId,
                    "url": url,
                    "rid": body.requestId,
                    "a": p.nt,
                    "fp": digest,
                    "receipt": jsonstr(result),
                },
            )
        return success(result)

    @router.post("/library/visibility", dependencies=[Depends(acquire_protected_io)])
    async def visibility(body: Visibility, request: Request, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        digest = fingerprint(body, actor=p.nt, operation="library/visibility")
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            row = await asset_row(s, p, body.assetId, "library", allow_admin_unlisted=True)
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
        if body.visible:
            if storage is None:
                failure(503, "Object storage is not configured.")
            views = _manifest_views(row, strict=True)
            extras = _library_extras(row, required=True)
            for role, desc in row["file_manifest"].items():
                data = await get_verified(
                    storage, row["bucket"], desc,
                    content_type=MIME[row["format"]] if role == "model" else "image/png",
                    limit=MODEL_LIMIT if role == "model" else PNG_LIMIT,
                )
                if role == "model":
                    _model_format(data, row["format"])
                elif len(views) == 7:
                    await to_thread.run_sync(lambda: verify_render_png(base64.b64encode(data).decode("ascii"), (512,360), catalog_quality=True), limiter=png_slots)
                else:
                    await to_thread.run_sync(_png, data, False, limiter=png_slots)
            for role, desc in extras.items():
                data = await get_verified(storage, row["bucket"], desc,
                                          content_type=desc["contentType"], limit=256*1024 if role == "metadata" else MODEL_LIMIT)
                if role == "metadata":
                    _library_meta(data, row["format"])
                else:
                    _model_format(data, "glb")
        p = await fresh_identity(identity, request, p, admin=True)
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            await lock_library_names(s)
            latest = await asset_row(
                s, p, body.assetId, "library", allow_admin_unlisted=True, lock=True
            )
            replay = _replay(latest, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_new_request(body)
            _check_revision(latest, body.expectedRevision)
            if (
                any(latest[k] != row[k] for k in ("file_manifest", "extra_files", "preview_keys", "model_key", "format", "vendor_id", "category_id", "bucket"))
            ):
                failure(409, "The model has changed. Refresh before saving.")
            if body.visible:
                await assert_library_name_available(s, latest["vendor_id"], latest["category_id"], latest["name"], skip=body.assetId)
                act = (
                    (
                        await s.execute(
                            text(
                                "SELECT id FROM workbench.common_configs WHERE ((id=:vendor AND config_group='vendor') OR (id=:category AND config_group='category')) AND deleted_at IS NULL ORDER BY id FOR SHARE"
                            ),
                            {"vendor": latest["vendor_id"], "category": latest["category_id"]},
                        )
                    )
                    .scalars()
                    .all()
                )
                if len(act) != 2:
                    failure(409, "Vendor or category has been disabled.")
            result = {
                "id": str(body.assetId),
                "revision": latest["revision"] + 1,
                "visible": body.visible,
                "status": "published" if body.visible else "unlisted",
                "ready": True,
            }
            await s.execute(
                text("""UPDATE workbench.robot_library_assets SET visible=:visible,visibility_changed_by=:a,visibility_changed_at=clock_timestamp(),revision=revision+1,updated_by=:a,updated_at=clock_timestamp(),
                last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""),
                {
                    "id": body.assetId,
                    "visible": body.visible,
                    "rid": body.requestId,
                    "a": p.nt,
                    "fp": digest,
                    "receipt": jsonstr(result),
                },
            )
        return success(result)

    return router
