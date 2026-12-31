"""Production V2.4 metadata and protected preview routes; SQL schema is explicit."""

import asyncio
import hashlib
import io
import json
import logging
import random
import re
import tempfile
from datetime import datetime
from functools import wraps
from typing import Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import ZIP_STORED, ZipFile

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from PIL import Image
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ..access_policy import POLICY_GROUP
from ..media_policy import read_media_policy
from ..model_names import normalize_name, normalized_key
from ..mount_points import recommended_mounts
from ..preview_views import ORTHOGONAL_VIEWS, PREVIEW_VIEWS, available_views
from ..protected_png import validate_png_container, validate_provider_preview
from ..render_request import MAX_SCENE_INSTANCES
from ..render_response import valid_number, validate_render_data
from ..robot_library_import import _detect
from ..robot_validation import InvalidRobotUpload
from ..runtime_policy import (
    JOB_TIMINGS,
    feature_enabled,
    read_browser_transport_limits,
    read_interactive_retry_base,
)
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
_LOG = logging.getLogger(__name__)
RESOURCE_LINK_GROUP = "robot_library_link"
MIME = {
    "glb": "model/gltf-binary",
    "urdf": "application/xml",
    "zip": "application/zip",
    "7z": "application/x-7z-compressed",
    "assembly_json": "application/json",
}


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Page(Body):
    page: StrictInt = Field(default=1, ge=1, le=MAX_PAGE)
    pageSize: StrictInt = Field(default=9, ge=1, le=36)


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
        result._new_id_ok = result.requestId.version == 4 and str(result.requestId) == str(
            value
        )
        return result


class Mutation(RequestIdBody):
    expectedRevision: StrictInt = Field(ge=0, le=2**53 - 1)


class ConfigUpsert(RequestIdBody):
    id: UUID | None = None
    group: Literal["vendor", "category", "workbench_policy", "maintenance"]
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")
    value: StrictStr | StrictInt | StrictBool
    sortOrder: StrictInt = Field(default=0, ge=0, le=100000)
    active: StrictBool = True
    expectedUpdatedAt: datetime | None = None


class ConfigDelete(RequestIdBody):
    id: UUID
    expectedUpdatedAt: datetime


class RuntimeChanges(Body):
    workerMaxActive: StrictInt | None = Field(default=None, ge=0, le=1000)
    maxActive: StrictInt | None = Field(default=None, ge=0, le=10000)
    admissionOpen: StrictBool | None = None


class RuntimeUpdate(RequestIdBody):
    scope: Literal["global", "image_video", "text"]
    changes: RuntimeChanges
    expectedUpdatedAt: datetime


class AssetList(Page):
    scope: Literal["single", "assembly", "library", "published"]
    assetType: Literal["robot", "fab_static"] | None = None
    keyword: str = Field(default="", max_length=128)
    categoryId: UUID | None = None
    vendorIds: list[UUID] = Field(default_factory=list, max_length=100)
    excludeAssetId: UUID | None = None
    includeUnlisted: StrictBool = False
    includeDeleted: StrictBool = False


class AssetAddress(Body):
    # Shared with editor/open; admin-only draft flags must never enter editor.
    assetId: UUID
    source: Literal["workspace", "library"] = "workspace"


class AssetDetailAddress(AssetAddress):
    includeUnlisted: StrictBool = False
    includeDeleted: StrictBool = False


class Download(AssetAddress):
    expectedRevision: StrictInt = Field(ge=0, le=2**53 - 1)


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


def normalized_name(value, *, limit=128, suffix=False):
    try:
        return normalize_name(value, limit=limit, suffix=suffix)
    except ValueError:
        failure(422, "Enter a valid model name.")


def _norm(v):
    return normalized_key(v)


async def lock_names(session, workspace):
    await session.execute(
        text("""
        SELECT pg_advisory_xact_lock(hashtextextended('workshop-name:' || CAST(:id AS text),0))
    """),
        {"id": workspace},
    )


async def assert_name_available(session, workspace, name, skip=None, *, skip_job=None):
    rows = (
        await session.execute(
            text("""
        SELECT a.id,a.name,e.job_id FROM workbench.assets a
        LEFT JOIN workbench.job_execute_log e ON e.id=a.attempt_id
        JOIN workbench.team_assets ta ON ta.asset_id=a.id
        WHERE ta.team_id=:workspace AND a.state IN ('staging','pending_review','saved')
          AND NOT a.is_deleted
        UNION ALL
        SELECT j.id,j.name,j.id AS job_id FROM workbench.generation_jobs j
        WHERE j.team_id=:workspace AND ((j.input_state='pending' AND EXISTS (SELECT 1 FROM workbench.file_ops f WHERE f.target_type='job_input' AND f.target_id=j.id AND f.state='writing')) OR EXISTS (SELECT 1 FROM workbench.job_execute_log e WHERE e.job_id=j.id AND e.state IN ('queued','dispatching','running','verifying')))
    """),
            {"workspace": workspace},
        )
    ).all()
    if any(
        r.id != skip
        and (skip_job is None or r.job_id != skip_job)
        and _norm(r.name) == _norm(name)
        for r in rows
    ):
        failure(409, "This model name is already in use in the workspace.")


async def lock_library_names(session):
    # Shared by uploads, retries, metadata edits and deletes.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('workshop-library-names',0))")
    )


async def assert_library_name_available(session, vendor, category, name, *, skip=None):
    rows = (
        await session.execute(
            text("""
        SELECT id,name FROM workbench.robot_library_assets
        WHERE vendor_id=:vendor AND category_id=:category AND NOT is_deleted
          AND status IN ('staging','unlisted','published')
    """),
            {"vendor": vendor, "category": category},
        )
    ).all()
    if any(r.id != skip and _norm(r.name) == _norm(name) for r in rows):
        failure(409, "This model name is already in use in this vendor and category.")


def _check_new_request(body):
    if not body._new_id_ok:
        failure(422, "A canonical UUIDv4 request ID is required.")


def _check_revision(row, expected):
    if row["revision"] != expected:
        failure(409, "The object has changed. Refresh before saving.")


def _config_name(row):
    value = row["config_value"]
    if row["config_group"] in PUBLIC_GROUPS:
        if not isinstance(value, str) or not value.strip():
            failure(502, "Stored configuration metadata is invalid.")
        return value
    return row["config_key"]


def _config_item(row, *, public=False):
    return {
        "id": str(row["id"]),
        "group": row["config_group"],
        "key": row["config_key"],
        "displayName": _config_name(row),
        "value": row["config_value"],
        "sortOrder": row["sort_order"],
        "active": row["is_active"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "updatedBy": row["updated_by"],
    }


def _runtime_item(row):
    return {
        "scope": row["scope"],
        "maxActive": row["max_active"],
        "workerMaxActive": row["worker_max_active"],
        "admissionOpen": row["admission_open"],
        "cooldownUntil": row["cooldown_until"],
        "updatedAt": row["updated_at"],
        "updatedBy": row["updated_by"],
    }


def check_stamp(row, stamp):
    if stamp is None or stamp.tzinfo is None or stamp != row["updated_at"]:
        failure(409, "The configuration has changed. Refresh before saving.")


def validate_config_value(group, key, value):
    if group in PUBLIC_GROUPS:
        return (
            normalized_name(value, limit=256)
            if type(value) is str
            else failure(422, "Enter a valid configuration display name.")
        )
    if group == "workbench_policy":
        if key in JOB_TIMINGS:
            if type(value) is not int or not 1 <= value <= JOB_TIMINGS[key]:
                failure(422, "Invalid foreground runtime timing policy.")
            return value
        if key != "global_read_only" or type(value) is not bool:
            failure(422, "Invalid workbench policy.")
    elif group == "maintenance":
        limits = {
            "orphan_grace_hours": (1, 720),
            "job_input_retry_hours": (1, 720),
            "receipt_retention_days": (1, 3650),
            "discarded_retention_days": (1, 3650),
        }
        if key == "gc_run_time":
            if type(value) is not str or not re.fullmatch(
                r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value
            ):
                failure(422, "Enter a valid GC time.")
        elif key in limits:
            low, high = limits[key]
            if type(value) is not int or not low <= value <= high:
                failure(422, "Invalid maintenance setting.")
        else:
            failure(422, "Unknown or system-managed maintenance setting.")
    else:
        failure(422, "Unknown configuration group.")
    return value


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
                if (
                    not _desc_valid(
                        desc,
                        content_type=expected,
                        limit=MODEL_LIMIT if role == "model" else PNG_LIMIT,
                    )
                    or desc["key"] != key
                ):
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
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not all(valid_number(x) and 1e-6 <= x <= 1e10 for x in value)
    ):
        failure(502, "Stored model dimensions are invalid.")
    return value


def _stats(meta, *, strict):
    result = public_display_stats(meta)
    if (
        strict
        and any(k in meta for k in ("approximate", "originalTriangles", "renderedTriangles"))
        and not result
    ):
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
    if (
        not isinstance(preset, dict)
        or len(preset) > 256
        or any(
            name not in ranges
            or not valid_number(v)
            or not ranges[name][0] <= v <= ranges[name][1]
            for name, v in preset.items()
        )
    ):
        failure(502, "Stored model joint preset is invalid.")
    return {"links": links, "controls": controls, "jointPreset": preset,
            "mountPoints": recommended_mounts(links)}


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
        result = {
            "dimensionsMm": _dims(meta["dimensions_mm"]),
            **_stats(meta, strict=True),
            **_rig_meta(meta.get("rig"), {}),
        }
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
        # Display-only derivative is optional; its independently verified bytes
        # are resolved only by ordinary editor frames. Missing/corrupt derivative
        # must not block catalog detail/publication of valid original data.
        if role == "display_glb":
            continue
        if role not in ("metadata", "derived_glb") or role in found:
            failure(502, "Stored model extra files are invalid.")
        expected, limit = (
            ("application/json", 256 * 1024)
            if role == "metadata"
            else (MIME["glb"], MODEL_LIMIT)
        )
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


def library_instance_resize_allowed(asset_type, fmt):
    """Server-owned capability; library storage/edit permissions remain independent."""
    return asset_type == "fab_static" and fmt == "glb"


def _metadata(row, library=False, *, detail=False, show_visibility=False, prepare_display=False):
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
        "updatedBy": row["updated_by"],
        "isDeleted": row["is_deleted"],
        "isCompetitionRegistered": row.get("is_competition_registered", False),
    }
    if library:
        out.update(
            {
                "assetType": row.get("asset_type", "robot"),
                "instanceResizeAllowed": library_instance_resize_allowed(
                    row.get("asset_type", "robot"), row["format"]
                ),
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
            out.update(
                visible=row["visible"], status="published" if row["visible"] else "unlisted"
            )
        metadata_entry = next(
            (
                v
                for v in row["extra_files"]
                if isinstance(v, dict) and v.get("role") == "metadata"
            ),
            {},
        )
        out.update(_stats(metadata_entry, strict=detail))
        if prepare_display:
            from .display_lod import descriptor, known_unusable
            faces = metadata_entry.get("originalTriangles")
            manifest = row.get("file_manifest") or {}
            proxy = descriptor(row["extra_files"], manifest.get("model") if isinstance(manifest,dict) else None)
            out["displayPreparationAvailable"] = (
                row["format"] == "glb" and not row["is_deleted"]
                and (type(faces) is not int or faces > 100_000)
                and (proxy is None or known_unusable(proxy))
            )
    else:
        d = row.get("dimensions")
        if d is None:
            d = {}
        if not isinstance(d, dict):
            failure(502, "Stored model metadata is invalid.")
        out.update(_stats(d, strict=detail))
        for field, source_field in (
            ("dimensionsMm", "dimensionsMm" if "dimensionsMm" in d else "dimensions_mm"),
            ("baseDimensionsMm", "baseDimensionsMm"),
        ):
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
 v.config_value#>>'{}' AS vendor_name,c.config_value#>>'{}' AS category_name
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


def _visible_png(data):
    try:
        validate_provider_preview(data, require_visible=True, limit=PNG_LIMIT)
    except ValueError:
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


def resource_link(row):
    """Map a DB-maintained public link, rejecting unsafe or malformed entries individually."""
    value = row["config_value"]
    if not isinstance(value, dict) or set(value) != {"label", "url"}:
        return None
    label, url = value["label"], value["url"]
    if (not isinstance(label, str) or not 1 <= len(label) <= 256
            or label != label.strip() or not label.isprintable()
            or not isinstance(url, str) or not 1 <= len(url) <= 2048):
        return None
    try:
        _reference(url)
    except HTTPException:
        return None
    return {"id": str(row["id"]), "key": row["config_key"], "label": label, "url": url}


def resource_links(value):
    """One ordered directory; preserve the existing public response contract."""
    if not isinstance(value, list):
        return []
    links = []
    seen_ids, seen_keys = set(), set()
    for entry in value:
        if not isinstance(entry, dict) or entry.get("is_active", True) is not True:
            continue
        key = entry.get("key")
        if not isinstance(key, str) or not key.strip():
            continue
        try:
            ident = (str(UUID(entry["id"])) if "id" in entry else
                     str(uuid5(NAMESPACE_URL, "workbench-robot-library-link:" + key)))
        except (ValueError, AttributeError, TypeError):
            continue
        item = resource_link({"id": ident, "config_key": key,
                              "config_value": {"label": entry.get("label"), "url": entry.get("url")}})
        if item and ident not in seen_ids and key not in seen_keys:
            links.append(item)
            seen_ids.add(ident)
            seen_keys.add(key)
    return links


def normalized_asset_projection(row, *, library=False):
    if row is None:
        return None
    row = dict(row)
    manifest = row.get("file_manifest") or {}
    views = manifest.get("views", {})
    row.update(
        canonical_manifest=manifest,
        file_manifest={"model": manifest.get("model"), **views},
        model_key=(manifest.get("model") or {}).get("key"),
        preview_keys={k: v.get("key") for k, v in views.items()},
        extra_files=manifest.get("extras", []),
        assembly_dependencies=manifest.get("dependencies", []),
    )
    props = row.get("model_properties") or {}
    row.update(
        dimensions=props,
        scale_xyz=props.get("scaleXYZ", [1, 1, 1]),
        joint_preset=props.get("jointPreset", {}),
        editable=not (library or row.get("is_deleted") or row.get("is_competition_registered")),
        visible=row.get("status") == "published",
    )
    return row


async def asset_row(
    session, p, ident, source, *, allow_admin_unlisted=False, include_deleted=False, lock=False
):
    if include_deleted:
        require_admin(p)
    params = {"id": ident}
    if source == "library":
        query = LIBRARY_SELECT + " WHERE a.id=:id AND a.status IN ('published','unlisted')"
        if not ((allow_admin_unlisted or include_deleted) and p.is_admin):
            query += " AND a.status='published'"
    else:
        params["workspace"] = require_workspace(p)
        query = """SELECT a.*, ta.team_id FROM workbench.assets a JOIN workbench.team_assets ta ON ta.asset_id=a.id
           WHERE a.id=:id AND ta.team_id=:workspace AND a.state='saved'"""
    if not include_deleted:
        query += " AND NOT a.is_deleted"
    if lock:
        query += " FOR UPDATE OF a"
    row = (await session.execute(text(query), params)).mappings().one_or_none()
    if row is None:
        failure(404, "Model not found.")
    return normalized_asset_projection(row, library=source == "library")


async def _check_asset_access(session, p, source, include_unlisted, include_deleted=False):
    await recheck_workspace(session, p, write=False)
    if include_unlisted or include_deleted:
        require_admin(p)
        if include_unlisted and source != "library":
            failure(422, "Unlisted models are only available in Robot Library.")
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
                sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(
                    exc.orig, "pgcode", None
                )
                if sqlstate != "40001" or attempt == 5:
                    raise
                await asyncio.sleep(0.01 * (2**attempt) * random.uniform(0.5, 1.5))

    return run


def create_metadata_router(
    db, identity, storage=None, *, surface_cut_enabled=False
):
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
        async with db.transaction() as tx:
            media = await read_media_policy(tx)
            cut = await feature_enabled(tx, "surface_edit_enabled", surface_cut_enabled and p.can_edit)
            retry_base = await read_interactive_retry_base(tx)
            transport = await read_browser_transport_limits(tx)
        effective_multi = media.multi_limits()
        return success(
            {
                "actorNt": p.nt,
                "actorName": p.actor_name,
                "readOnly": p.read_only,
                "isAdmin": p.is_admin,
                "role": p.role,
                "priority": p.priority,
                "isSuperAdmin": p.is_super_admin,
                "actorUserId": p.actor_user_id,
                "actorDepartmentId": p.actor_department_id,
                "actorDepartmentName": p.actor_department_name,
                "workspaces": list(p.workspaces),
                "activeTeamId": p.team_id,
                "permissions": {
                    "canRead": p.can_read,
                    "canEdit": p.can_edit,
                    "canSubmitRegistration": p.can_submit_registration,
                },
                "libraryAdmin": bool(p.is_admin and p.can_read),
                "mediaLimits": {**media.describe(), "interactiveRetryBaseSeconds": retry_base},
                "runtimeLimits": transport,
                "editorLimits": {"maxSceneInstances": MAX_SCENE_INSTANCES},
                "features": {
                    "surfaceCut": cut,
                    "multiImageGeneration": p.can_edit,
                    **({
                        "multiImageMaxImages": effective_multi.max_images,
                        "multiImageMaxBytes": effective_multi.max_bytes,
                    } if p.can_edit else {}),
                },
            }
        )

    @router.post("/config/query")
    @_retry_read_snapshot
    async def config_query(body: ConfigQuery, p: Principal = Depends(reader)):
        if body.group in (POLICY_GROUP, RESOURCE_LINK_GROUP):
            failure(403, "This configuration is operator-managed.")
        if (
            body.includeInactive or (body.group is not None and body.group not in PUBLIC_GROUPS)
        ) and not p.is_admin:
            failure(403, "Administrator access is required.")
        groups = [body.group] if body.group else ([] if p.is_admin else list(PUBLIC_GROUPS))
        filters = [
            "config_group NOT IN (:policy_group,:link_group)",
            "(:all_groups OR config_group = ANY(CAST(:groups AS text[])))",
            "(:inactive OR is_active)",
            "(strpos(lower(config_key), lower(:keyword))>0 OR strpos(lower(coalesce(config_value#>>'{}','')),lower(:keyword))>0 OR :keyword='')",
        ]
        params = {
            "policy_group": POLICY_GROUP,
            "link_group": RESOURCE_LINK_GROUP,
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
        _check_new_request(body)
        if body.group in (POLICY_GROUP, RESOURCE_LINK_GROUP):
            failure(403, "This configuration is operator-managed.")
        async with db.transaction() as tx:
            await recheck_admin(tx, p, write=True)
            await tx.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended('workshop-config:'||:g,0))"
                ),
                {"g": body.group},
            )
            if body.id:
                row = (
                    (
                        await tx.execute(
                            text(
                                "SELECT * FROM workbench.common_configs WHERE id=:id AND config_group=:g FOR UPDATE"
                            ),
                            {"id": body.id, "g": body.group},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if not row:
                    failure(404, "Configuration not found.")
                check_stamp(row, body.expectedUpdatedAt)
                key = row["config_key"]
                if body.key is not None and body.key != key:
                    failure(422, "Configuration keys cannot be changed.")
                ident = body.id
            else:
                if body.expectedUpdatedAt is not None:
                    failure(422, "Do not set a timestamp for creation.")
                key = body.key
                ident = body.requestId
            value = validate_config_value(body.group, key, body.value)
            if body.id is None:
                existing = (
                    (
                        await tx.execute(
                            text(
                                "SELECT * FROM workbench.common_configs WHERE id=:id FOR UPDATE"
                            ),
                            {"id": ident},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing:
                    if (
                        existing["config_group"] == body.group
                        and existing["config_key"] == key
                        and existing["config_value"] == value
                        and existing["is_active"] == body.active
                        and existing["sort_order"] == body.sortOrder
                        and existing["updated_by"] == p.nt
                    ):
                        return success(_config_item(existing))
                    failure(409, "This request ID is already in use.")
            if body.group in PUBLIC_GROUPS:
                others = (
                    (
                        await tx.execute(
                            text(
                                "SELECT id,config_value FROM workbench.common_configs WHERE config_group=:g"
                            ),
                            {"g": body.group},
                        )
                    )
                    .mappings()
                    .all()
                )
                if any(
                    x["id"] != ident and _norm(x["config_value"]) == _norm(value)
                    for x in others
                ):
                    failure(409, "This configuration display name already exists.")
            params = {
                "id": ident,
                "g": body.group,
                "k": key,
                "v": jsonstr(value),
                "a": p.nt,
                "sort": body.sortOrder,
                "active": body.active,
            }
            try:
                if body.id:
                    sql = "UPDATE workbench.common_configs SET config_value=CAST(:v AS jsonb),sort_order=:sort,is_active=:active,updated_at=clock_timestamp(),updated_by=:a WHERE id=:id RETURNING *"
                else:
                    sql = "INSERT INTO workbench.common_configs(id,config_group,config_key,config_value,sort_order,is_active,updated_by) VALUES(:id,:g,:k,CAST(:v AS jsonb),:sort,:active,:a) RETURNING *"
                row = (await tx.execute(text(sql), params)).mappings().one()
            except IntegrityError:
                failure(409, "This configuration key already exists.")
            return success(_config_item(row))

    @router.post("/config/delete")
    async def config_delete(body: ConfigDelete, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        _check_new_request(body)
        async with db.transaction() as tx:
            await recheck_admin(tx, p, write=True)
            row = (
                (
                    await tx.execute(
                        text("SELECT * FROM workbench.common_configs WHERE id=:id FOR UPDATE"),
                        {"id": body.id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not row:
                failure(404, "Configuration not found.")
            if row["config_group"] not in PUBLIC_GROUPS:
                failure(403, "This configuration cannot be disabled.")
            check_stamp(row, body.expectedUpdatedAt)
            result = (
                (
                    await tx.execute(
                        text(
                            "UPDATE workbench.common_configs SET is_active=false,updated_at=clock_timestamp(),updated_by=:a WHERE id=:id RETURNING *"
                        ),
                        {"a": p.nt, "id": body.id},
                    )
                )
                .mappings()
                .one()
            )
            return success(_config_item(result))

    @router.post("/runtime/query")
    async def runtime_query(_: Body, p: Principal = Depends(reader)):
        require_admin(p)
        async with db.transaction() as tx:
            await recheck_admin(tx, p)
            rows = (
                (
                    await tx.execute(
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
        _check_new_request(body)
        changes = body.changes.model_dump(exclude_unset=True)
        if not changes or any(v is None for v in changes.values()):
            failure(422, "Provide at least one non-null runtime setting.")
        if "workerMaxActive" in changes and body.scope != "image_video":
            failure(422, "Per-worker capacity applies to Image/Video only.")
        async with db.transaction() as tx:
            await recheck_admin(tx, p, write=True)
            locked = (
                (
                    await tx.execute(
                        text(
                            "SELECT * FROM workbench.job_runtime_config WHERE scope='global' OR scope=:scope ORDER BY CASE WHEN scope='global' THEN 0 ELSE 1 END FOR UPDATE"
                        ),
                        {"scope": body.scope},
                    )
                )
                .mappings()
                .all()
            )
            row = next((r for r in locked if r["scope"] == body.scope), None)
            if row is None:
                failure(503, "Generation runtime configuration is unavailable.")
            check_stamp(row, body.expectedUpdatedAt)
            columns = {
                "maxActive": "max_active",
                "workerMaxActive": "worker_max_active",
                "admissionOpen": "admission_open",
            }
            pairs = ",".join(f"{columns[k]}=:{k}" for k in changes)
            result = (
                (
                    await tx.execute(
                        text(
                            "UPDATE workbench.job_runtime_config SET "
                            + pairs
                            + ",updated_at=clock_timestamp(),updated_by=:a WHERE scope=:scope RETURNING *"
                        ),
                        {**changes, "a": p.nt, "scope": body.scope},
                    )
                )
                .mappings()
                .one()
            )
            return success(_runtime_item(result))

    @router.post("/asset/list")
    @_retry_read_snapshot
    async def asset_list(body: AssetList, p: Principal = Depends(reader)):
        needle = body.keyword.strip()
        if body.assetType is not None and body.scope != "library":
            failure(422, "Asset type applies to the shared library only.")
        if body.includeUnlisted or body.includeDeleted:
            require_admin(p)
            if body.includeUnlisted and body.scope != "library":
                failure(422, "Unlisted models are only available in Robot Library.")
        params = {
            "include_unlisted": body.includeUnlisted,
            "include_deleted": body.includeDeleted,
            "key": needle,
            "asset_type": body.assetType or "robot",
            "category": body.categoryId,
            "vendors": body.vendorIds,
            "all_vendors": not body.vendorIds,
            "exclude": body.excludeAssetId,
            "off": (body.page - 1) * body.pageSize,
            "size": body.pageSize,
        }
        async with db.transaction() as s:
            await s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            await _check_asset_access(
                s,
                p,
                "library" if body.scope == "library" else "workspace",
                body.includeUnlisted,
                body.includeDeleted,
            )
            if body.scope == "library":
                # Shared visibility/search scope; each facet ignores only its own selection.
                common = """ FROM workbench.robot_library_assets a
                    JOIN workbench.common_configs v ON v.id=a.vendor_id AND v.config_group='vendor'
                    JOIN workbench.common_configs c ON c.id=a.category_id AND c.config_group='category'
                    WHERE a.asset_type=:asset_type AND (:include_deleted OR NOT a.is_deleted) AND (a.status='published' OR (:include_unlisted OR :include_deleted AND a.is_deleted) AND a.status='unlisted') AND
                    (CAST(:exclude AS uuid) IS NULL OR a.id<>:exclude) AND
                    (:key='' OR strpos(lower(a.name),lower(:key))>0)"""
                base = (
                    common + " AND (CAST(:category AS uuid) IS NULL OR a.category_id=:category)"
                )
                chosen = " AND (:all_vendors OR a.vendor_id=ANY(CAST(:vendors AS uuid[])))"
                total = await s.scalar(text("SELECT count(*)" + base + chosen), params)
                fields = "SELECT a.*, v.config_key AS vendor_slug,c.config_key AS category_slug,v.config_value#>>'{}' AS vendor_name,c.config_value#>>'{}' AS category_name"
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
                counts = (
                    (
                        await s.execute(
                            text(
                                "SELECT 'vendor' AS config_group,a.vendor_id AS id,count(*) AS count"
                                + base
                                + " GROUP BY a.vendor_id UNION ALL "
                                + "SELECT 'category' AS config_group,a.category_id AS id,count(*) AS count"
                                + common
                                + chosen
                                + " GROUP BY a.category_id"
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .all()
                )
                facet_counts = {(r["config_group"], r["id"]): r["count"] for r in counts}
                configs = (
                    (
                        await s.execute(
                            text("""SELECT id,config_group,config_key,config_value FROM workbench.common_configs cc
                    WHERE config_group IN ('vendor','category') AND (is_active OR EXISTS
                      (SELECT 1 FROM workbench.robot_library_assets a WHERE a.asset_type=:asset_type AND (:include_deleted OR NOT a.is_deleted) AND (a.status='published' OR (:include_unlisted OR :include_deleted AND a.is_deleted) AND a.status='unlisted')
                       AND (a.vendor_id=cc.id OR a.category_id=cc.id))) ORDER BY config_key,id"""),
                            params,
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

                directory = (await s.execute(text(
                    "SELECT config_value FROM workbench.common_configs "
                    "WHERE config_group=:group AND config_key='links' AND is_active"
                ), {"group": RESOURCE_LINK_GROUP})).scalar_one_or_none()
                extra = {
                    "resourceLinks": resource_links(directory),
                    "categories": [
                        option(r) for r in configs if r["config_group"] == "category"
                    ],
                    "vendors": [option(r) for r in configs if r["config_group"] == "vendor"],
                    "vendorFacets": [
                        option(r)
                        for r in configs
                        if r["config_group"] == "vendor"
                        and facet_counts.get(("vendor", r["id"]), 0) > 0
                    ],
                }
            else:
                if body.categoryId or body.vendorIds:
                    failure(422, "Category and vendor filters apply to Robot Library only.")
                params.update(workspace=require_workspace(p), scope=body.scope)
                base = """ FROM workbench.assets a JOIN workbench.team_assets ta ON ta.asset_id=a.id WHERE ta.team_id=:workspace AND a.state='saved'
                   AND (:include_deleted OR NOT a.is_deleted) AND (CAST(:exclude AS uuid) IS NULL OR a.id<>:exclude)
                   AND ((:scope='published' AND a.is_competition_registered) OR
                        (:scope<>'published' AND a.kind=:scope))
                   AND (:key='' OR strpos(lower(a.name),lower(:key))>0)"""
                total = await s.scalar(text("SELECT count(*)" + base), params)
                rows = (
                    (
                        await s.execute(
                            text(
                                "SELECT a.*"
                                + base
                                + " ORDER BY a.updated_at DESC,a.id DESC LIMIT :size OFFSET :off"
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
                "items": [
                    _metadata(
                        normalized_asset_projection(r, library=body.scope == "library"),
                        body.scope == "library",
                        show_visibility=body.includeUnlisted or body.includeDeleted,
                        prepare_display=p.is_admin,
                    )
                    for r in rows
                ],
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
            await _check_asset_access(
                s, p, body.source, body.includeUnlisted, body.includeDeleted
            )
            row = await asset_row(
                s,
                p,
                body.assetId,
                body.source,
                allow_admin_unlisted=body.includeUnlisted,
                include_deleted=body.includeDeleted,
            )
        result = _metadata(
            row,
            body.source == "library",
            detail=True,
            show_visibility=body.includeUnlisted or body.includeDeleted,
            prepare_display=p.is_admin,
        )
        if body.source == "library":
            # Ingest metadata is private and only the approved scalar rig/dimensions are projected.
            extra = _library_extras(row).get("metadata")
            if extra:
                data = await get_verified(
                    storage,
                    row["bucket"],
                    extra,
                    content_type="application/json",
                    limit=256 * 1024,
                )
                result.update(_library_meta(data, row["format"]))
        p = await fresh_identity(
            identity, request, p, admin=body.includeUnlisted or body.includeDeleted
        )
        async with db.transaction() as s:
            await _check_asset_access(
                s, p, body.source, body.includeUnlisted, body.includeDeleted
            )
            latest = await asset_row(
                s,
                p,
                body.assetId,
                body.source,
                allow_admin_unlisted=body.includeUnlisted,
                include_deleted=body.includeDeleted,
            )
            if any(
                latest.get(k) != row.get(k)
                for k in (
                    "revision",
                    "file_manifest",
                    "preview_keys",
                    "extra_files",
                    "format",
                    "dimensions",
                    "joint_preset",
                )
            ):
                failure(409, "The model has changed.")
        return success(result)

    @router.post(
        "/asset/preview", response_class=Response, dependencies=[Depends(acquire_protected_io)]
    )
    async def preview(body: Preview, request: Request, p: Principal = Depends(reader)):
        async with db.transaction() as s:
            await _check_asset_access(
                s, p, body.source, body.includeUnlisted, body.includeDeleted
            )
            row = await asset_row(
                s,
                p,
                body.assetId,
                body.source,
                allow_admin_unlisted=body.includeUnlisted,
                include_deleted=body.includeDeleted,
            )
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
                try:
                    validate_provider_preview(data, require_visible=True, limit=PNG_LIMIT)
                except ValueError:
                    failure(502, "Stored preview is invalid.")
                if not body.thumbnail:
                    # The strict path already decoded and verified the original PNG.
                    return data
            return _png(data, body.thumbnail)

        image = await to_thread.run_sync(decode_preview, limiter=png_slots)
        p = await fresh_identity(
            identity, request, p, admin=body.includeUnlisted or body.includeDeleted
        )
        async with db.transaction() as s:
            await _check_asset_access(
                s, p, body.source, body.includeUnlisted, body.includeDeleted
            )
            again = await asset_row(
                s,
                p,
                body.assetId,
                body.source,
                allow_admin_unlisted=body.includeUnlisted,
                include_deleted=body.includeDeleted,
            )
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

    @router.post(
        "/asset/download",
        response_class=StreamingResponse,
        dependencies=[Depends(acquire_protected_io)],
    )
    async def download(body: Download, request: Request, p: Principal = Depends(reader)):
        require_admin(p)
        async with db.transaction() as tx:
            await recheck_admin(tx, p)
            await recheck_workspace(tx, p, write=False)
            row = await asset_row(
                tx,
                p,
                body.assetId,
                body.source,
                allow_admin_unlisted=True,
                include_deleted=True,
            )
            _check_revision(row, body.expectedRevision)
        _manifest_views(row, strict=True)
        manifest = row["canonical_manifest"]
        model_name = {
            "glb": "model.glb",
            "urdf": "model.urdf",
            "zip": "robot.zip",
            "7z": "robot.7z",
            "assembly_json": "assembly.json",
        }[row["format"]]
        entries = [(model_name, manifest["model"])]
        entries.extend(
            (f"previews/{role}.png", desc) for role, desc in manifest["views"].items()
        )
        for group in ("extras", "dependencies"):
            for index, desc in enumerate(manifest.get(group, [])):
                # This engineering archive retains exact models/URDF and optional
                # exact derivatives, not disposable interaction geometry.
                if group == "extras" and isinstance(desc, dict) and desc.get("role") == "display_glb":
                    continue
                if not _desc_valid(desc):
                    failure(502, "Stored archive metadata is invalid.")
                basename = desc["key"].rsplit("/", 1)[-1]
                # Never use untrusted storage paths as ZIP paths.
                entries.append((f"{group}/{index:04d}-{basename}", desc))
        if (
            len(entries) > 1024
            or any(not _desc_valid(desc) for _, desc in entries)
            or sum(desc["bytes"] for _, desc in entries) > 128 * 1024**2
        ):
            failure(413, "Model archive exceeds the download limit.")
        spool = tempfile.SpooledTemporaryFile(max_size=1024**2, mode="w+b")
        try:
            with ZipFile(spool, "w", compression=ZIP_STORED) as archive:
                unavailable_previews = []
                for name, desc in entries:
                    try:
                        data = await get_verified(storage, row["bucket"], desc)
                    except HTTPException as exc:
                        # Preview images are useful for collection but a missing
                        # or unreadable preview must not block valid original
                        # model/dependency bytes. Declare every omitted view.
                        # Core files, authorization and revision checks remain
                        # fail-closed. No changes to persisted manifests.
                        if not name.startswith("previews/") or exc.status_code not in {502, 503}:
                            raise
                        unavailable_previews.append(name)
                        continue
                    await to_thread.run_sync(archive.writestr, name, data)
                if unavailable_previews:
                    report = jsonstr({"unavailablePreviews": unavailable_previews,
                                      "message": "Original model and dependencies verified; listed previews unavailable."})
                    await to_thread.run_sync(archive.writestr, "export-status.json", report)
            size = spool.tell()
            if size > 129 * 1024**2:
                failure(413, "Model archive exceeds the download limit.")
            p = await fresh_identity(identity, request, p, admin=True)
            async with db.transaction() as tx:
                await recheck_admin(tx, p)
                await recheck_workspace(tx, p, write=False)
                latest = await asset_row(
                    tx,
                    p,
                    body.assetId,
                    body.source,
                    allow_admin_unlisted=True,
                    include_deleted=True,
                )
                if (
                    latest["revision"] != row["revision"]
                    or latest["canonical_manifest"] != manifest
                    or latest["bucket"] != row["bucket"]
                ):
                    failure(409, "Model has changed. Refresh before downloading.")
            spool.seek(0)
        except BaseException:
            spool.close()
            raise

        async def chunks():
            try:
                while data := await to_thread.run_sync(spool.read, 1024**2):
                    yield data
            finally:
                spool.close()

        return StreamingResponse(
            chunks(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="asset-{body.assetId}.zip"',
                "Content-Length": str(size),
                "Cache-Control": "private,no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/asset/rename")
    async def asset_rename(body: AssetRename, p: Principal = Depends(reader)):
        team = require_workspace(p, write=True)
        name = normalized_name(body.name, suffix=True)
        _check_new_request(body)
        async with db.transaction() as tx:
            await recheck_workspace(tx, p, write=True)
            await lock_names(tx, team)
            row = await asset_row(tx, p, body.assetId, "workspace", lock=True)
            _check_revision(row, body.expectedRevision)
            if not row["editable"]:
                failure(403, "This model cannot be renamed.")
            await reject_active_write(tx, body.assetId, "asset")
            name = row["kind"].upper() + "-" + name
            await assert_name_available(tx, team, name, skip=body.assetId)
            await tx.execute(
                text(
                    "UPDATE workbench.assets SET name=:name,revision=revision+1,updated_at=clock_timestamp(),updated_by=:a WHERE id=:id"
                ),
                {"name": name, "id": body.assetId, "a": p.nt},
            )
            return success({"id": str(body.assetId), "revision": row["revision"] + 1})

    async def reject_active_write(tx, ident, kind):
        if await tx.scalar(
            text(
                "SELECT EXISTS(SELECT 1 FROM workbench.file_ops WHERE target_type=:kind AND target_id=:id AND state='writing')"
            ),
            {"id": ident, "kind": kind},
        ):
            failure(409, "This model is currently being saved.")

    @router.post("/asset/delete")
    async def asset_delete(body: AssetDelete, p: Principal = Depends(reader)):
        team = require_workspace(p, write=True)
        _check_new_request(body)
        async with db.transaction() as tx:
            await recheck_workspace(tx, p, write=True)
            await lock_names(tx, team)
            row = (
                (
                    await tx.execute(
                        text(
                            "SELECT a.* FROM workbench.assets a JOIN workbench.team_assets ta ON ta.asset_id=a.id WHERE a.id=:id AND ta.team_id=:team AND a.state='saved' FOR UPDATE OF a"
                        ),
                        {"id": body.assetId, "team": team},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                failure(404, "Model not found.")
            if row["is_deleted"]:
                return success(
                    {"id": str(body.assetId), "revision": row["revision"], "deleted": True}
                )
            _check_revision(row, body.expectedRevision)
            if row["is_competition_registered"]:
                failure(403, "Registered models cannot be deleted.")
            await reject_active_write(tx, body.assetId, "asset")
            await tx.execute(
                text(
                    "UPDATE workbench.assets SET is_deleted=true,revision=revision+1,updated_at=clock_timestamp(),updated_by=:a WHERE id=:id"
                ),
                {"id": body.assetId, "a": p.nt},
            )
            return success(
                {"id": str(body.assetId), "revision": row["revision"] + 1, "deleted": True}
            )

    @router.post("/library/update")
    async def library_update(body: LibraryUpdate, p: Principal = Depends(reader)):
        from .creation import _stock_options

        require_admin(p, write=True)
        _check_new_request(body)
        name = normalized_name(body.name, limit=256)
        ref = _reference(body.referenceUrl)
        async with db.transaction() as tx:
            await recheck_admin(tx, p, write=True)
            await lock_library_names(tx)
            row = await asset_row(
                tx, p, body.assetId, "library", allow_admin_unlisted=True, lock=True
            )
            _check_revision(row, body.expectedRevision)
            await reject_active_write(tx, body.assetId, "library_asset")
            await _stock_options(tx, body.vendorId, body.categoryId)
            await assert_library_name_available(
                tx, body.vendorId, body.categoryId, name, skip=body.assetId
            )
            await tx.execute(
                text(
                    "UPDATE workbench.robot_library_assets SET name=:name,vendor_id=:vendor,category_id=:category,reference_url=:ref,revision=revision+1,updated_at=clock_timestamp(),updated_by=:a WHERE id=:id"
                ),
                {
                    "id": body.assetId,
                    "name": name,
                    "vendor": body.vendorId,
                    "category": body.categoryId,
                    "ref": ref,
                    "a": p.nt,
                },
            )
            return success(
                {
                    "id": str(body.assetId),
                    "revision": row["revision"] + 1,
                    "name": name,
                    "vendorId": str(body.vendorId),
                    "categoryId": str(body.categoryId),
                    "referenceUrl": ref,
                }
            )

    @router.post("/library/delete")
    async def library_delete(body: AssetDelete, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        _check_new_request(body)
        async with db.transaction() as tx:
            await recheck_admin(tx, p, write=True)
            await lock_library_names(tx)
            row = await asset_row(
                tx,
                p,
                body.assetId,
                "library",
                allow_admin_unlisted=True,
                include_deleted=True,
                lock=True,
            )
            if row["is_deleted"]:
                return success(
                    {"id": str(body.assetId), "revision": row["revision"], "deleted": True}
                )
            _check_revision(row, body.expectedRevision)
            await reject_active_write(tx, body.assetId, "library_asset")
            await tx.execute(
                text(
                    "UPDATE workbench.robot_library_assets SET is_deleted=true,revision=revision+1,updated_at=clock_timestamp(),updated_by=:a WHERE id=:id"
                ),
                {"id": body.assetId, "a": p.nt},
            )
            return success(
                {"id": str(body.assetId), "revision": row["revision"] + 1, "deleted": True}
            )

    @router.post("/library/reference")
    async def reference(body: Reference, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        _check_new_request(body)
        url = _reference(body.referenceUrl)
        async with db.transaction() as tx:
            await recheck_admin(tx, p, write=True)
            row = await asset_row(
                tx, p, body.assetId, "library", allow_admin_unlisted=True, lock=True
            )
            _check_revision(row, body.expectedRevision)
            await reject_active_write(tx, body.assetId, "library_asset")
            await tx.execute(
                text(
                    "UPDATE workbench.robot_library_assets SET reference_url=:url,revision=revision+1,updated_at=clock_timestamp(),updated_by=:a WHERE id=:id"
                ),
                {"id": body.assetId, "url": url, "a": p.nt},
            )
            return success(
                {"id": str(body.assetId), "revision": row["revision"] + 1, "referenceUrl": url}
            )

    @router.post("/library/visibility", dependencies=[Depends(acquire_protected_io)])
    async def visibility(body: Visibility, request: Request, p: Principal = Depends(reader)):
        require_admin(p, write=True)
        _check_new_request(body)
        async with db.transaction() as s:
            await recheck_admin(s, p, write=True)
            row = await asset_row(s, p, body.assetId, "library", allow_admin_unlisted=True)
            _check_new_request(body)
            _check_revision(row, body.expectedRevision)
        if body.visible:
            if row.get("asset_type") == "fab_static" and row["format"] != "glb":
                failure(422, "Fab environment components must be static GLB models.")
            if storage is None:
                failure(503, "Object storage is not configured.")
            views = _manifest_views(row, strict=True)
            extras = _library_extras(row, required=True)
            for role, desc in row["file_manifest"].items():
                data = await get_verified(
                    storage,
                    row["bucket"],
                    desc,
                    content_type=MIME[row["format"]] if role == "model" else "image/png",
                    limit=MODEL_LIMIT if role == "model" else PNG_LIMIT,
                )
                if role == "model":
                    _model_format(data, row["format"])
                elif len(views) == 7:
                    await to_thread.run_sync(_visible_png, data, limiter=png_slots)
                else:
                    await to_thread.run_sync(_png, data, False, limiter=png_slots)
            for role, desc in extras.items():
                data = await get_verified(
                    storage,
                    row["bucket"],
                    desc,
                    content_type=desc["contentType"],
                    limit=256 * 1024 if role == "metadata" else MODEL_LIMIT,
                )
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
            _check_new_request(body)
            _check_revision(latest, body.expectedRevision)
            if any(
                latest[k] != row[k]
                for k in (
                    "file_manifest",
                    "extra_files",
                    "preview_keys",
                    "model_key",
                    "format",
                    "asset_type",
                    "vendor_id",
                    "category_id",
                    "bucket",
                )
            ):
                failure(409, "The model has changed. Refresh before saving.")
            if body.visible:
                await assert_library_name_available(
                    s,
                    latest["vendor_id"],
                    latest["category_id"],
                    latest["name"],
                    skip=body.assetId,
                )
                act = (
                    (
                        await s.execute(
                            text(
                                "SELECT id FROM workbench.common_configs WHERE ((id=:vendor AND config_group='vendor') OR (id=:category AND config_group='category')) AND is_active ORDER BY id FOR SHARE"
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
                text(
                    """UPDATE workbench.robot_library_assets SET status=CASE WHEN :visible THEN 'published' ELSE 'unlisted' END,revision=revision+1,updated_by=:a,updated_at=clock_timestamp() WHERE id=:id"""
                ),
                {
                    "id": body.assetId,
                    "visible": body.visible,
                    "a": p.nt,
                },
            )
        return success(result)

    return router
