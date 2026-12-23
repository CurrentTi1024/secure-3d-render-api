"""Production V2.3 metadata and protected preview routes; SQL schema is explicit."""

import hashlib
import io
import json
import re
import unicodedata
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from anyio import CapacityLimiter, to_thread
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ..preview_views import ORTHOGONAL_VIEWS, available_views
from .identity import (
    Principal,
    fresh_identity,
    recheck_workspace,
    require_admin,
    require_workspace,
)

VIEWS = ORTHOGONAL_VIEWS
PUBLIC_GROUPS = ("vendor", "category")
PNG_LIMIT = 8 * 1024**2
MODEL_LIMIT = 32 * 1024**2
MAX_PAGE = 100000


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Page(Body):
    page: StrictInt = Field(default=1, ge=1, le=MAX_PAGE)
    pageSize: Literal[9, 18, 36] = 9


class ConfigQuery(Page):
    group: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    keyword: str = Field(default="", max_length=128)
    includeInactive: StrictBool = False


class Mutation(Body):
    requestId: UUID
    expectedRevision: StrictInt = Field(ge=0, le=2**53 - 1)


class ConfigUpsert(Body):
    id: UUID | None = None
    group: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    key: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")
    displayName: str = Field(min_length=1, max_length=256)
    value: dict = Field(default_factory=dict)
    active: StrictBool = True
    expectedRevision: StrictInt | None = Field(default=None, ge=0, le=2**53 - 1)
    requestId: UUID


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


class AssetAddress(Body):
    assetId: UUID
    source: Literal["workspace", "library"] = "workspace"


class Preview(AssetAddress):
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


async def assert_name_available(session, workspace, name, skip=None):
    rows = (
        await session.execute(
            text("""
        SELECT id,name FROM workshop.assets
        WHERE workspace_id=:workspace AND state='saved' AND deleted_at IS NULL
    """),
            {"workspace": workspace},
        )
    ).all()
    if any(r.id != skip and _norm(r.name) == _norm(name) for r in rows):
        failure(409, "This model name is already in use in the workspace.")


def _replay(row, body, p, digest):
    if row["last_mutation_id"] == body.requestId and row["last_mutation_actor"] == p.nt:
        if row["last_mutation_fingerprint"] != digest:
            failure(409, "This request ID is already used for another operation.")
        return row["last_mutation_result"]
    return None


def _check_revision(row, expected):
    if row["revision"] != expected:
        failure(409, "The object has changed. Refresh before saving.")


def _config_item(row):
    return {
        "id": str(row["id"]),
        "group": row["config_group"],
        "key": row["config_key"],
        "displayName": row["value_json"].get("displayName", row["config_key"]),
        "value": row["value_json"],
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


def _metadata(row, library=False, *, detail=False):
    source = "library" if library else row["source"]
    kind = "single" if library else row["kind"]
    out = {
        "id": str(row["id"]),
        "kind": kind,
        "source": source,
        "name": row["name"],
        "format": "assembly" if row["format"] == "assembly_json" else row["format"],
        "revision": row["revision"],
        "availableViews": available_views(row.get("file_manifest"), row.get("preview_keys")),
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
        metadata_entry = next(
            (v for v in row["extra_files"] if v.get("role") == "metadata"), {}
        )
        out.update(public_display_stats(metadata_entry))
    else:
        d = row.get("dimensions") or {}
        out.update(public_display_stats(d))
        if "dimensionsMm" in d:
            out["dimensionsMm"] = d["dimensionsMm"]
        elif "dimensions_mm" in d:
            out["dimensionsMm"] = d["dimensions_mm"]
        out["calibrated"] = d.get("calibrated") is True
        out["locked"] = not row["editable"]
        if detail:
            rig = d.get("rig") or {}
            out["links"] = rig.get("links", [])
            out["controls"] = rig.get("controls", [])
            out["jointPreset"] = row["joint_preset"]
    return out


LIBRARY_SELECT = """
SELECT a.*, v.config_key AS vendor_slug, c.config_key AS category_slug,
 v.value_json->>'displayName' AS vendor_name,c.value_json->>'displayName' AS category_name
FROM workshop.robot_library_assets a
JOIN workshop.common_configs v ON v.id=a.vendor_id AND v.config_group='vendor'
JOIN workshop.common_configs c ON c.id=a.category_id AND c.config_group='category'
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
        query = """SELECT * FROM workshop.assets WHERE id=:id AND workspace_id=:workspace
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


def create_metadata_router(db, identity, storage=None):
    router = APIRouter(prefix="/api/v1")
    reader = identity.resolve if hasattr(identity, "resolve") else identity
    png_slots = CapacityLimiter(2)

    @router.post("/access/context")
    async def context(_: Body, p: Principal = Depends(reader)):
        return success(
            {
                "actorNt": p.nt,
                "isAdmin": p.is_admin,
                "workspaces": list(p.workspaces),
                "activeWorkspaceId": str(p.workspace_id) if p.workspace_id else None,
                "permissions": {
                    "canRead": p.can_read,
                    "canEdit": p.can_edit,
                    "canSubmitRegistration": p.can_submit_registration,
                },
                "libraryAdmin": p.is_admin,
            }
        )

    @router.post("/config/query")
    async def config_query(body: ConfigQuery, p: Principal = Depends(reader)):
        if (
            body.includeInactive or (body.group is not None and body.group not in PUBLIC_GROUPS)
        ) and not p.is_admin:
            failure(403, "Administrator access is required.")
        groups = [body.group] if body.group else ([] if p.is_admin else list(PUBLIC_GROUPS))
        filters = [
            "(:all_groups OR config_group = ANY(CAST(:groups AS text[])))",
            "(:inactive OR deleted_at IS NULL)",
            "(strpos(lower(config_key), lower(:keyword))>0 OR strpos(lower(coalesce(value_json->>'displayName','')),lower(:keyword))>0 OR :keyword='')",
        ]
        params = {
            "all_groups": p.is_admin and not body.group,
            "groups": groups,
            "inactive": body.includeInactive,
            "keyword": body.keyword.strip(),
            "off": (body.page - 1) * body.pageSize,
            "size": body.pageSize,
        }
        sql = " FROM workshop.common_configs WHERE " + " AND ".join(filters)
        async with db.transaction() as s:
            await s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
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
                "items": [_config_item(r) for r in rows],
                "total": total,
                "page": body.page,
                "pageSize": body.pageSize,
            }
        )

    @router.post("/config/upsert")
    async def config_upsert(body: ConfigUpsert, p: Principal = Depends(reader)):
        require_admin(p)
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
                                    "SELECT * FROM workshop.common_configs WHERE config_group=:g AND config_key=:k FOR UPDATE"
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
                    ident = uuid4()
                    oldrev = None
                else:
                    row = (
                        (
                            await s.execute(
                                text(
                                    "SELECT * FROM workshop.common_configs WHERE id=:id AND config_group=:g FOR UPDATE"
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
                                    "SELECT id,value_json FROM workshop.common_configs WHERE config_group=:g"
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
                    sql = """INSERT INTO workshop.common_configs(id,config_group,config_key,value_json,created_by,updated_by,deleted_by,deleted_at,last_mutation_id,last_mutation_actor,last_mutation_fingerprint,last_mutation_result)
                    VALUES(:id,:g,:k,CAST(:v AS jsonb),:a,:a,CASE WHEN :active THEN NULL ELSE :a END,CASE WHEN :active THEN NULL ELSE clock_timestamp() END,:rid,:a,:fp,CAST(:receipt AS jsonb))"""
                else:
                    sql = """UPDATE workshop.common_configs SET value_json=CAST(:v AS jsonb),revision=revision+1,updated_by=:a,updated_at=clock_timestamp(),deleted_by=CASE WHEN :active THEN NULL ELSE :a END,deleted_at=CASE WHEN :active THEN NULL ELSE clock_timestamp() END,last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""
                await s.execute(text(sql), params)
        except IntegrityError:
            failure(409, "This configuration key already exists.")
        return success(result)

    @router.post("/config/delete")
    async def config_delete(body: ConfigDelete, p: Principal = Depends(reader)):
        require_admin(p)
        digest = fingerprint(body, actor=p.nt, operation="config/delete")
        async with db.transaction() as s:
            # Discover group without a row lock; acquire in same order as upsert.
            group = await s.scalar(
                text("SELECT config_group FROM workshop.common_configs WHERE id=:id"),
                {"id": body.id},
            )
            if group is None:
                failure(404, "Configuration not found.")
            await s.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended('workshop-config:' || :g,0))"
                ),
                {"g": group},
            )
            row = (
                (
                    await s.execute(
                        text("SELECT * FROM workshop.common_configs WHERE id=:id FOR UPDATE"),
                        {"id": body.id},
                    )
                )
                .mappings()
                .one()
            )
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_revision(row, body.expectedRevision)
            result = {"id": str(body.id), "revision": row["revision"] + 1, "active": False}
            await s.execute(
                text(
                    """UPDATE workshop.common_configs SET deleted_by=:a,deleted_at=coalesce(deleted_at,clock_timestamp()),updated_by=:a,updated_at=clock_timestamp(),revision=revision+1,last_mutation_id=:rid,last_mutation_actor=:a,last_mutation_fingerprint=:fp,last_mutation_result=CAST(:receipt AS jsonb) WHERE id=:id"""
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
            rows = (
                (
                    await s.execute(
                        text("SELECT * FROM workshop.job_runtime_config ORDER BY scope")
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
        require_admin(p)
        changes = body.changes.model_dump(exclude_unset=True)
        if not changes or any(v is None for v in changes.values()):
            failure(422, "Provide at least one non-null runtime setting.")
        digest = fingerprint(body, actor=p.nt, operation="runtime/update")
        async with db.transaction() as s:
            # Worker and editor take global before source; same order prevents deadlocks.
            locked = (
                (
                    await s.execute(
                        text("""SELECT * FROM workshop.job_runtime_config WHERE scope='global' OR scope=:scope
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
                    text("""SELECT EXISTS (SELECT 1 FROM workshop.generation_jobs j
                  WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
                  AND (j.input_state='uploading' OR EXISTS(
                  SELECT 1 FROM workshop.job_execute_log e WHERE e.job_id=j.id AND e.finished_at IS NULL)))"""),
                    {"scope": body.scope},
                )
                if unfinished:
                    failure(409, "Generation source jobs or uploads are still active.")
                # Shared ledger already counts both protocols. Text cutover preserves
                # complete history and cannot pause Image; retain historical Image barrier.
                if body.scope == "image_video":
                    await s.execute(
                        text("""UPDATE workshop.job_runtime_config SET rate_paused_until=greatest(
                    rate_paused_until,clock_timestamp()+make_interval(secs=>window_seconds))""")
                    )
            if values["windowSeconds"] > row["window_seconds"]:
                await s.execute(
                    text("""UPDATE workshop.job_runtime_config SET rate_paused_until=greatest(
                  rate_paused_until,clock_timestamp()+make_interval(secs=>:window)) WHERE scope=:scope"""),
                    {"window": values["windowSeconds"], "scope": body.scope},
                )
            pairs = ", ".join(f"{RUNTIME_FIELDS[k]}=:{k}" for k in changes)
            await s.execute(
                text(
                    "UPDATE workshop.job_runtime_config SET "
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
    async def asset_list(body: AssetList, p: Principal = Depends(reader)):
        needle = body.keyword.strip()
        params = {
            "key": needle,
            "category": body.categoryId,
            "vendors": body.vendorIds,
            "all_vendors": not body.vendorIds,
            "exclude": body.excludeAssetId,
            "off": (body.page - 1) * body.pageSize,
            "size": body.pageSize,
        }
        async with db.transaction() as s:
            await s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            if body.scope == "library":
                # Category and name filters define vendor facets independently of chosen vendors/page.
                base = """ FROM workshop.robot_library_assets a
                    JOIN workshop.common_configs v ON v.id=a.vendor_id AND v.config_group='vendor'
                    JOIN workshop.common_configs c ON c.id=a.category_id AND c.config_group='category'
                    WHERE a.deleted_at IS NULL AND a.visible AND a.creation_state='ready' AND
                    (CAST(:category AS uuid) IS NULL OR a.category_id=:category) AND
                    (CAST(:exclude AS uuid) IS NULL OR a.id<>:exclude) AND
                    (:key='' OR strpos(lower(a.name),lower(:key))>0)"""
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
                facet = (
                    (
                        await s.execute(
                            text(
                                "SELECT DISTINCT v.id,v.config_key,v.value_json"
                                + base
                                + " ORDER BY v.config_key,v.id"
                            ),
                            params,
                        )
                    )
                    .mappings()
                    .all()
                )
                configs = (
                    (
                        await s.execute(
                            text("""SELECT id,config_group,config_key,value_json FROM workshop.common_configs cc
                    WHERE config_group IN ('vendor','category') AND (deleted_at IS NULL OR EXISTS
                      (SELECT 1 FROM workshop.robot_library_assets a WHERE a.deleted_at IS NULL AND a.visible AND a.creation_state='ready'
                       AND (a.vendor_id=cc.id OR a.category_id=cc.id))) ORDER BY config_key,id""")
                        )
                    )
                    .mappings()
                    .all()
                )

                def option(r):
                    return {
                        "id": str(r["id"]),
                        "slug": r["config_key"],
                        "displayName": r["value_json"].get("displayName", r["config_key"]),
                    }

                extra = {
                    "categories": [
                        option(r) for r in configs if r["config_group"] == "category"
                    ],
                    "vendors": [option(r) for r in configs if r["config_group"] == "vendor"],
                    "vendorFacets": [option(r) for r in facet],
                }
            else:
                if body.categoryId or body.vendorIds:
                    failure(422, "Category and vendor filters apply to Robot Library only.")
                params.update(workspace=require_workspace(p), scope=body.scope)
                base = """ FROM workshop.assets WHERE workspace_id=:workspace AND state='saved'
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
                "items": [_metadata(r, body.scope == "library") for r in rows],
                "total": total,
                "page": body.page,
                "pageSize": body.pageSize,
                **extra,
            }
        )

    @router.post("/asset/detail")
    async def asset_detail(
        body: AssetAddress, request: Request, p: Principal = Depends(reader)
    ):
        async with db.transaction() as s:
            row = await asset_row(s, p, body.assetId, body.source)
        result = _metadata(row, body.source == "library", detail=True)
        if body.source == "library":
            # Ingest metadata is private and only the approved scalar rig/dimensions are projected.
            extra = next((d for d in row["extra_files"] if d.get("role") == "metadata"), None)
            if extra:
                data = await get_verified(
                    storage,
                    row["bucket"],
                    extra,
                    content_type="application/json",
                    limit=256 * 1024,
                )
                try:
                    meta = json.loads(data)
                    result.update(
                        dimensionsMm=meta["dimensions_mm"], **public_display_stats(meta)
                    )
                    rig = meta.get("rig") or {}
                    result.update(
                        links=rig.get("links", []),
                        controls=rig.get("controls", []),
                        jointPreset={},
                    )
                except (ValueError, KeyError, TypeError):
                    failure(502, "Stored model metadata is invalid.")
        p = await fresh_identity(identity, request, p)
        async with db.transaction() as s:
            latest = await asset_row(s, p, body.assetId, body.source)
            if latest["revision"] != row["revision"]:
                failure(409, "The model has changed.")
        return success(result)

    @router.post("/asset/preview", response_class=Response)
    async def preview(body: Preview, request: Request, p: Principal = Depends(reader)):
        async with db.transaction() as s:
            row = await asset_row(s, p, body.assetId, body.source)
            _check_revision(row, body.expectedRevision)
        if body.view not in row["preview_keys"]:
            failure(404, "Preview view not available.")
        desc = row["file_manifest"].get(body.view)
        if not isinstance(desc, dict) or desc.get("key") != row["preview_keys"].get(body.view):
            failure(502, "Stored preview metadata is invalid.")
        data = await get_verified(
            storage, row["bucket"], desc, content_type="image/png", limit=PNG_LIMIT
        )
        image = await to_thread.run_sync(_png, data, body.thumbnail, limiter=png_slots)
        p = await fresh_identity(identity, request, p)
        async with db.transaction() as s:
            again = await asset_row(s, p, body.assetId, body.source)
            if (
                again["revision"] != row["revision"]
                or again["file_manifest"].get(body.view) != desc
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
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_revision(row, body.expectedRevision)
            if not row["editable"] or row["published_ref"] is not None:
                failure(403, "This model cannot be renamed.")
            if await s.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM workshop.asset_write_ops WHERE asset_id=:id AND finished_at IS NULL)"
                ),
                {"id": body.assetId},
            ):
                failure(409, "This model is currently being saved.")
            name = row["kind"].upper() + "-" + name
            await assert_name_available(s, workspace, name, skip=body.assetId)
            result = {"id": str(body.assetId), "revision": row["revision"] + 1}
            await s.execute(
                text("""UPDATE workshop.assets SET name=:name,revision=revision+1,updated_at=clock_timestamp(),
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
                            "SELECT * FROM workshop.assets WHERE id=:id AND workspace_id=:w AND state='saved' FOR UPDATE"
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
            _check_revision(row, body.expectedRevision)
            if row["published_ref"] is not None:
                failure(403, "Published models cannot be deleted.")
            if await s.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM workshop.asset_write_ops WHERE asset_id=:id AND finished_at IS NULL)"
                ),
                {"id": body.assetId},
            ):
                failure(409, "This model is currently being saved.")
            result = {"id": str(body.assetId), "revision": row["revision"] + 1, "deleted": True}
            await s.execute(
                text("""UPDATE workshop.assets SET deleted_by=:a,deleted_at=clock_timestamp(),updated_at=clock_timestamp(),revision=revision+1,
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

    @router.post("/library/reference")
    async def reference(body: Reference, p: Principal = Depends(reader)):
        require_admin(p)
        url = _reference(body.referenceUrl)
        digest = fingerprint(body, actor=p.nt, operation="library/reference")
        async with db.transaction() as s:
            row = await asset_row(
                s, p, body.assetId, "library", allow_admin_unlisted=True, lock=True
            )
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_revision(row, body.expectedRevision)
            result = {
                "id": str(body.assetId),
                "revision": row["revision"] + 1,
                "referenceUrl": url,
            }
            await s.execute(
                text("""UPDATE workshop.robot_library_assets SET reference_url=:url,revision=revision+1,updated_by=:a,updated_at=clock_timestamp(),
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

    @router.post("/library/visibility")
    async def visibility(body: Visibility, request: Request, p: Principal = Depends(reader)):
        require_admin(p)
        digest = fingerprint(body, actor=p.nt, operation="library/visibility")
        async with db.transaction() as s:
            row = await asset_row(s, p, body.assetId, "library", allow_admin_unlisted=True)
            replay = _replay(row, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_revision(row, body.expectedRevision)
        if body.visible:
            if storage is None:
                failure(503, "Object storage is not configured.")
            for role, desc in row["file_manifest"].items():
                data = await get_verified(
                    storage,
                    row["bucket"],
                    desc,
                    content_type="image/png" if role != "model" else None,
                    limit=PNG_LIMIT if role != "model" else MODEL_LIMIT,
                )
                if role != "model":
                    await to_thread.run_sync(_png, data, False, limiter=png_slots)
            for desc in row["extra_files"]:
                await get_verified(storage, row["bucket"], desc)
        p = await fresh_identity(identity, request, p, admin=True)
        async with db.transaction() as s:
            latest = await asset_row(
                s, p, body.assetId, "library", allow_admin_unlisted=True, lock=True
            )
            replay = _replay(latest, body, p, digest)
            if replay is not None:
                return success(replay)
            _check_revision(latest, body.expectedRevision)
            if (
                latest["file_manifest"] != row["file_manifest"]
                or latest["extra_files"] != row["extra_files"]
            ):
                failure(409, "The model has changed. Refresh before saving.")
            if body.visible:
                act = (
                    (
                        await s.execute(
                            text(
                                "SELECT id FROM workshop.common_configs WHERE id=ANY(CAST(:ids AS uuid[])) AND deleted_at IS NULL ORDER BY id FOR SHARE"
                            ),
                            {"ids": [latest["vendor_id"], latest["category_id"]]},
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
                text("""UPDATE workshop.robot_library_assets SET visible=:visible,visibility_changed_by=:a,visibility_changed_at=clock_timestamp(),revision=revision+1,updated_by=:a,updated_at=clock_timestamp(),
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
