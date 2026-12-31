"""PostgreSQL-backed V2.4 generation application; all writes are scoped and fenced."""

import asyncio
import hashlib
import io
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import BinaryIO, Protocol
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text

from .access_policy import global_read_only
from .generation_input import (
    MAX_SELECTION,
    canonical,
    digest,
    name_suffix,
    pack_multi_image,
    validate_image,
)
from .media_policy import read_media_policy
from .platform.file_ops import source_material_keys
from .platform.identity import has_current_admin_role
from .platform.metadata import assert_name_available, lock_names
from .preview_views import PREVIEW_VIEWS, available_views
from .protected_png import validate_provider_preview
from .runtime_policy import (
    generation_timing_available,
    read_formal_rows,
    read_prompt_check_timeout,
)
from .v24_prompt_check import (
    LOCALES,
    validate_messages,
    validate_verdict,
)

VIEWS = PREVIEW_VIEWS
PHASES = (
    "uploading",
    "upload_failed",
    "queued",
    "running",
    "pending_review",
    "failed",
    "saved",
    "discarded",
)
MIME = {"glb": "model/gltf-binary", "zip": "application/zip"}


@dataclass(frozen=True)
class ObjectData:
    data: bytes
    content_type: str
    etag: str
    last_modified: datetime | None = None


class GenerationStorage(Protocol):
    bucket: str

    async def put_file(
        self, bucket: str, key: str, file: BinaryIO, content_type: str, sha256: str, size: int
    ) -> str: ...
    async def verify(
        self, bucket: str, key: str, sha256: str, size: int, content_type: str
    ) -> str: ...
    async def get(self, bucket: str, key: str, max_bytes: int) -> ObjectData: ...
    async def open_verified_file(self, bucket: str, key: str, sha256: str, size: int,
                                 content_type: str) -> BinaryIO: ...
    async def delete(self, bucket: str, key: str) -> None: ...


@dataclass(frozen=True)
class Scope:
    actor: str
    team_id: str
    can_edit: bool
    is_admin: bool = False
    explicit_workspace: bool = False
    member_verified: bool = False
    admin_role_create_time: datetime | None = None
    actor_user_id: str | None = None


@dataclass(frozen=True)
class Reservation:
    job_id: UUID
    owner: UUID | None
    fence: int
    snapshot: dict


async def row(conn, stmt, **values):
    r = (await conn.execute(text(stmt), values)).mappings().one_or_none()
    return dict(r) if r is not None else None


async def rows(conn, stmt, **values):
    return [dict(x) for x in (await conn.execute(text(stmt), values)).mappings().all()]


async def run(conn, stmt, **values):
    return await conn.execute(text(stmt), values)


async def verified_same(old, reauthorize, *, write=False):
    current = await reauthorize()
    if (
        current.actor != old.actor
        or current.actor_user_id != old.actor_user_id
        or current.team_id != old.team_id
        or (write and not current.can_edit)
        or (
            old.is_admin
            and not old.member_verified
            and old.admin_role_create_time != current.admin_role_create_time
        )
    ):
        raise err(403, "Workspace authorization changed.")
    return current


async def job_policy(conn, source_scope):
    # Only the selected source's values govern admission and retry. Unrelated
    # bad settings must not pause another source or invalidate a granted job.
    shared, source = await read_formal_rows(conn, source_scope)
    policy = {
        "max_dispatch_retries": source["max_dispatch_retries"],
        "busy_base_seconds": source["dispatch_retry_base_seconds"],
        "busy_max_seconds": source["dispatch_retry_max_seconds"],
        "busy_alert_seconds": shared["busy_alert_seconds"],
        "busy_cooldown_seconds": shared["busy_cooldown_seconds"],
    }
    for key, value in policy.items():
        low, high = (0, 10) if key == "max_dispatch_retries" else (1, 86400)
        if type(value) is not int or not low <= value <= high:
            raise err(503, "Generation policy is invalid.")
    if policy["busy_base_seconds"] > policy["busy_max_seconds"]:
        raise err(503, "Generation policy is invalid.")
    return policy


async def admission_policy_available(conn, source_scope):
    if not await generation_timing_available(conn, source_scope):
        return False
    try:
        await job_policy(conn, source_scope)
    except HTTPException as exc:
        if exc.status_code == 503:
            return False
        raise
    return True


def err(code, message):
    return HTTPException(code, message)


def jsonstr(v):
    return canonical(v).decode()


def ts(v):
    return v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def prefix(team, date):
    # IANA zoneinfo is optional in some Windows deployments, UTC+8 fixed for modern dates.
    from datetime import timedelta

    return f"robotic_workshop/3d_workbench/{team}/{date.astimezone(timezone(timedelta(hours=8))):%Y/%m/%d}"


def snapshot(job, attempt, phase, error_code=None):
    out = {"jobId": str(job), "attemptNo": attempt, "phase": phase}
    if error_code is not None:
        out["errorCode"] = error_code
    return out


def manifest_views(manifest):
    views = (manifest or {}).get("views", {})
    return available_views(
        views, {k: v.get("key") for k, v in views.items() if isinstance(v, dict)}
    )


def make_summary(r, detail=False):
    phase = r["phase"]
    data = snapshot(r["id"], r["attempt_no"], phase, r["error_code"])
    data.update(
        name=r["name"],
        sourceType=r["source_type"],
        createdBy=r["created_by"],
        createdAt=ts(r["created_at"]),
        updatedAt=ts(r["last_update"]),
        canRetry=bool(r["can_retry"]),
        canDelete=bool(r["can_delete"]),
        canCancel=bool(r["can_cancel"]),
        executionState=r["execution_state"],
        paused=bool(r["paused"]),
        updatedBy=r["updated_by"],
    )
    data["availableViews"] = (
        manifest_views(r.get("file_manifest"))
        if phase in {"pending_review", "saved"} and not r.get("is_deleted")
        else []
    )
    if detail:
        if phase in {"failed", "upload_failed"}:
            data["errorMessage"] = r["error_message"]
    return data


_VIEW = """SELECT j.id,j.team_id,coalesce(a.name,j.name) name,j.source_type,j.created_by,j.created_at,j.input_state,
 coalesce(e.attempt_no,0) attempt_no,greatest(j.updated_at,coalesce(e.updated_at,j.updated_at),coalesce(a.updated_at,j.updated_at),coalesce(op.updated_at,j.updated_at)) last_update,
 CASE WHEN e.id IS NULL THEN CASE WHEN op.state='failed' THEN 'upload_failed' ELSE 'uploading' END
 WHEN e.state='queued' THEN 'queued' WHEN e.state='failed' THEN 'failed'
 WHEN e.state='succeeded' THEN coalesce(a.state,'running') ELSE 'running' END phase,
 CASE WHEN e.id IS NULL THEN op.error_code ELSE e.error_code END error_code,
 CASE WHEN e.id IS NULL THEN op.error_message ELSE e.error_message END error_message,
 e.state execution_state,
 (e.state='queued' AND (EXISTS(SELECT 1 FROM workbench.job_runtime_config cfg WHERE cfg.scope IN ('global',CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END) AND (NOT cfg.admission_open OR cfg.max_active=0 OR cfg.cooldown_until>clock_timestamp()))
 OR (NOT EXISTS(SELECT 1 FROM workbench.user_roles r WHERE r.nt=lower(e.created_by) AND r.role='admin' AND r.priority IN (0,1))
 AND (EXISTS(SELECT 1 FROM workbench.team_workspaces w WHERE w.team_id=j.team_id AND w.read_only)
 OR coalesce((SELECT (config_value#>>'{}')::boolean FROM workbench.common_configs WHERE config_group='workbench_policy' AND config_key='global_read_only' AND is_active),true))))) paused,
 CASE WHEN coalesce(a.updated_at,j.created_at)>=greatest(j.updated_at,coalesce(e.updated_at,j.created_at),coalesce(op.updated_at,j.created_at)) THEN coalesce(a.updated_by,j.updated_by) WHEN coalesce(e.updated_at,j.created_at)>=greatest(j.updated_at,coalesce(op.updated_at,j.created_at)) THEN coalesce(e.updated_by,j.updated_by) WHEN coalesce(op.updated_at,j.created_at)>=j.updated_at THEN coalesce(op.updated_by,j.updated_by) ELSE j.updated_by END updated_by,
 (coalesce(e.state='failed',false) AND e.error_code IS DISTINCT FROM 'QUEUE_CANCELLED' AND j.input_state='ready' AND NOT (j.source_type='video' AND coalesce(j.input_payload->>'mediaContentType','')<>'application/zip') AND (j.source_type='text' OR e.updated_at>clock_timestamp()-make_interval(hours=>(SELECT CASE WHEN jsonb_typeof(config_value)='number' AND (config_value#>>'{}') ~ '^[0-9]{1,3}$' THEN CASE WHEN (config_value#>>'{}')::int BETWEEN 1 AND 720 THEN (config_value#>>'{}')::int END END FROM workbench.common_configs WHERE config_group='maintenance' AND config_key='job_input_retry_hours' AND is_active)))) can_retry,
 (coalesce(e.state IN ('failed','succeeded'),op.state='failed',false)
   AND NOT EXISTS(SELECT 1 FROM workbench.job_execute_log dx WHERE dx.job_id=j.id AND dx.state NOT IN ('failed','succeeded'))
   AND NOT EXISTS(SELECT 1 FROM workbench.file_ops f WHERE f.target_type='job_input' AND f.target_id=j.id AND f.state='writing')
   AND NOT EXISTS(SELECT 1 FROM workbench.assets da JOIN workbench.job_execute_log de ON de.id=da.attempt_id
       WHERE de.job_id=j.id AND (da.is_competition_registered OR EXISTS(SELECT 1 FROM workbench.file_ops f
       WHERE f.target_type='asset' AND f.target_id=da.id AND f.state='writing')))) can_delete,
 coalesce(e.state='queued' AND e.execution_id IS NULL AND e.dispatch_id IS NULL AND e.admitted_at IS NULL AND e.lease_token IS NULL,false) can_cancel,
 a.id asset_id,a.bucket,a.file_manifest,a.revision,
 coalesce(a.is_deleted,false) is_deleted,a.state asset_state,e.id attempt_id
 FROM workbench.generation_jobs j
 LEFT JOIN LATERAL (SELECT * FROM workbench.job_execute_log e1 WHERE e1.job_id=j.id ORDER BY attempt_no DESC LIMIT 1) e ON true
 LEFT JOIN LATERAL (SELECT state,error_code,error_message,updated_at,updated_by FROM workbench.file_ops f WHERE f.target_type='job_input' AND f.target_id=j.id AND f.candidate_prefix IS NOT NULL ORDER BY f.created_at DESC,f.id DESC LIMIT 1) op ON true
 LEFT JOIN workbench.assets a ON a.attempt_id=e.id
 WHERE j.team_id=:workspace AND NOT j.is_deleted"""


class GenerationService:
    def __init__(
        self,
        db,
        storage: GenerationStorage,
        *,
        spool_dir=None,
        text_enabled=False,
        callback_enabled=False,
        text_callback_enabled=False,
        prompt_checker=None,
    ):
        self.db, self.storage, self.spool_dir = db, storage, spool_dir
        self.upload_slots = asyncio.Semaphore(2)
        self.text_enabled = text_enabled
        self.callback_enabled = callback_enabled
        self.text_callback_enabled = text_callback_enabled
        self.prompt_checker = prompt_checker
        self.prompt_check_slots = asyncio.Semaphore(4)

    async def lock_source_protocol(self, c, source_scope="image_video"):
        """Serialize new reservations with protocol cutover; lock global before scope."""
        await row(
            c, "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE"
        )
        cfg = await row(
            c,
            "SELECT admission_open FROM workbench.job_runtime_config WHERE scope=:source FOR UPDATE",
            source=source_scope,
        )
        if cfg is None:
            raise err(503, "Generation configuration is not available.")
        return cfg

    def check_source_protocol(self, cfg, source_scope="image_video"):
        enabled = (
            self.text_callback_enabled if source_scope == "text" else self.callback_enabled
        )
        if not enabled:
            raise err(503, "V2.4 generation callback is not configured.")

    async def check_scope(self, conn, scope: Scope, *, write=False):
        # Same lock order as the platform: policy, role observation then live roster
        # then generation/resource locks. An old grant cannot borrow a regrant.
        site_frozen = await global_read_only(conn, lock=True) if write else False
        admin_current = (
            scope.is_admin is True
            and scope.admin_role_create_time is not None
            and await has_current_admin_role(
                conn, scope.actor, lock=True, create_time=scope.admin_role_create_time
            )
        )
        delegated = admin_current and (
            scope.explicit_workspace or (not write and not scope.member_verified)
        )
        if write and site_frozen and not admin_current:
            raise err(403, "The workshop is read-only.")
        r = await row(
            conn,
            """SELECT team_id,members,read_only
            FROM workbench.team_workspaces WHERE team_id=:workspace FOR SHARE""",
            workspace=scope.team_id,
        )
        if not r or r["team_id"] != scope.team_id:
            raise err(404, "Workspace not found.")
        if write and (not scope.can_edit or (r["read_only"] and not admin_current)):
            raise err(403, "Workspace access is not permitted.")
        if scope.member_verified and any(
            member["nt"].lower() == scope.actor.lower() for member in r["members"]
        ):
            return
        if delegated:
            return
        raise err(403, "Workspace access is not permitted.")

    async def media_policy(self):
        async with self.db.transaction() as c:
            return await read_media_policy(c)

    async def reserve_upload(self, scope, meta):
        owner = uuid4()
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.team_id)
            cfg = await self.lock_source_protocol(c)
            await run(
                c,
                """INSERT INTO workbench.generation_jobs(id,team_id,created_by,updated_by,request_id,request_fingerprint,source_type,name,input_state,input_payload)
              VALUES(:id,:team,:actor,:actor,:rid,:fp,:source,:name,'pending','{}'::jsonb)
              ON CONFLICT(team_id,created_by,request_id) DO NOTHING""",
                id=uuid4(),
                team=scope.team_id,
                actor=scope.actor,
                rid=meta.request_id,
                fp=meta.fingerprint,
                source=meta.source_type,
                name="SINGLE-" + meta.name,
            )
            job = await row(
                c,
                """SELECT * FROM workbench.generation_jobs WHERE team_id=:team AND created_by=lower(:actor) AND request_id=:rid FOR UPDATE""",
                team=scope.team_id,
                actor=scope.actor,
                rid=meta.request_id,
            )
            if job["request_fingerprint"] != meta.fingerprint:
                raise err(409, "Request ID is already associated with different input.")
            jid = job["id"]
            if job["is_deleted"]:
                raise err(410, "This generation task was deleted.")
            if job["input_state"] != "pending":
                v = await self.get_view(c, scope, jid)
                return Reservation(
                    jid, None, 0, snapshot(jid, v["attempt_no"], v["phase"], v["error_code"])
                )
            prior = await row(
                c,
                """SELECT id FROM workbench.file_ops WHERE target_type='job_input' AND target_id=:id AND state='writing' FOR UPDATE""",
                id=jid,
            )
            if prior:
                return Reservation(jid, None, 0, snapshot(jid, 0, "uploading"))
            self.check_source_protocol(cfg)
            await assert_name_available(c, scope.team_id, job["name"], skip_job=jid)
            base = f"{prefix(scope.team_id, job['created_at'])}/jobs/{jid}/input/1-{owner}"
            await run(
                c,
                """INSERT INTO workbench.file_ops(id,target_type,target_id,requested_by,state,bucket,candidate_prefix,cleanup_keys,updated_by)
                VALUES(:id,'job_input',:job,:actor,'writing',:bucket,:prefix,'[]'::jsonb,:actor)""",
                id=owner,
                job=jid,
                actor=scope.actor,
                bucket=self.storage.bucket,
                prefix=base,
            )
            return Reservation(jid, owner, 1, snapshot(jid, 0, "uploading"))

    async def upload_fail(self, reservation, code, message):
        if reservation is None or reservation.owner is None:
            return
        async with self.db.transaction() as c:
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=reservation.job_id,
            )
            await run(
                c,
                """UPDATE workbench.file_ops SET state='failed',error_code=:code,error_message=:message,updated_at=clock_timestamp()
                WHERE id=:owner AND target_type='job_input' AND target_id=:job AND state='writing'""",
                owner=reservation.owner,
                job=reservation.job_id,
                code=code,
                message=message,
            )

    async def finish_upload(self, scope, reservation, meta, file, size, reauthorize=None, *, multi_files=None):
        if reservation.owner is None:
            return reservation.snapshot
        media = await self.media_policy()
        sizes = [size]
        if meta.image_bundle:
            sizes = [part.seek(0, io.SEEK_END) for part in multi_files or ()]
            for part in multi_files or ():
                part.seek(0)
        duration_us = meta.selection["views"][-1]["ptsUs"] if meta.video_frames else None
        media.check_upload(meta.source_type, sizes, multi=meta.multi_image, duration_us=duration_us)
        if meta.image_bundle:
            packed, size, meta = await asyncio.to_thread(
                pack_multi_image, meta, multi_files or (), media.multi_limits(), self.spool_dir,
            )
            try:
                # These names are produced by pack_multi_image from decoded image
                # formats, not supplied filenames, MIME headers or extension guesses.
                media_types = tuple(
                    "image/png" if v["fileName"].endswith(".png") else "image/jpeg"
                    for v in meta.selection["views"]
                ) if meta.multi_image else ()
                media.check_image_types(media_types)
                return await self._store_upload(
                    scope, reservation, meta, packed, size, "zip", "application/zip", reauthorize, sizes, duration_us, media_types,
                )
            finally:
                packed.close()
        ext, mime, normalized = await asyncio.to_thread(validate_image, file, meta.selection, return_mask=True)
        if normalized != meta.selection["maskBase64"]:
            selection = {**meta.selection, "maskBase64": normalized}
            raw = canonical(selection)
            if len(raw) > MAX_SELECTION:
                raise err(422, "Selection is too large.")
            # Fingerprint stays bound to the original client request, whereas
            # the actual object hash describes the canonical provider payload.
            meta = replace(meta, selection=selection, selection_raw=raw,
                           selection_sha=hashlib.sha256(raw).hexdigest())
        media.check_image_types((mime,))
        return await self._store_upload(scope, reservation, meta, file, size, ext, mime, reauthorize, sizes, duration_us, (mime,))

    async def _store_upload(self, scope, reservation, meta, file, size, ext, mime, reauthorize, sizes, duration_us, media_types):
        # Reserve path using original persisted date. No PG transaction spans external I/O.
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            self.check_source_protocol(await self.lock_source_protocol(c))
            r = await row(
                c,
                """SELECT j.created_at FROM workbench.generation_jobs j JOIN workbench.file_ops f ON f.target_id=j.id
             WHERE j.id=:id AND f.id=:owner AND f.target_type='job_input' AND f.state='writing' AND j.input_state='pending'""",
                id=reservation.job_id,
                owner=reservation.owner,
            )
            if not r:
                raise err(409, "Upload reservation expired.")
        base = f"{prefix(scope.team_id, r['created_at'])}/jobs/{reservation.job_id}/input/{reservation.fence}-{reservation.owner}"
        media = f"{base}/source.{ext}"
        selection = f"{base}/selection.json"
        bucket = self.storage.bucket
        async with self.db.transaction() as c:
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=reservation.job_id,
            )
            changed = await run(
                c,
                """UPDATE workbench.file_ops SET cleanup_keys=CAST(:keys AS jsonb)
                WHERE id=:owner AND target_id=:job AND target_type='job_input' AND state='writing'""",
                keys=jsonstr([media, selection]),
                owner=reservation.owner,
                job=reservation.job_id,
            )
            if changed.rowcount != 1:
                raise err(409, "Upload reservation changed.")
        file.seek(0)
        await self.storage.put_file(bucket, media, file, mime, meta.media_sha, size)
        await self.storage.verify(bucket, media, meta.media_sha, size, mime)
        await self.storage.put_file(
            bucket,
            selection,
            io.BytesIO(meta.selection_raw),
            "application/json",
            meta.selection_sha,
            len(meta.selection_raw),
        )
        await self.storage.verify(
            bucket, selection, meta.selection_sha, len(meta.selection_raw), "application/json"
        )
        payload = {
            "bucket": bucket,
            "mediaKey": media,
            "selectionKey": selection,
            "mediaSha256": meta.media_sha,
            "selectionSha256": meta.selection_sha,
            "mediaBytes": size,
            "selectionBytes": len(meta.selection_raw),
            "mediaContentType": mime,
        }
        if reauthorize is not None:
            scope = await verified_same(scope, reauthorize, write=True)
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            # Recheck current DBA policy under shared row locks at the point
            # of job acceptance; a reduced limit during upload cannot enqueue.
            current_media = await read_media_policy(c, lock=True)
            current_media.check_upload(meta.source_type, sizes, multi=meta.multi_image,
                                       duration_us=duration_us)
            current_media.check_image_types(media_types)
            await lock_names(c, scope.team_id)
            await assert_name_available(
                c, scope.team_id, "SINGLE-" + meta.name, skip_job=reservation.job_id
            )
            self.check_source_protocol(await self.lock_source_protocol(c))
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=reservation.job_id,
            )
            op = await row(
                c,
                "SELECT state FROM workbench.file_ops WHERE id=:owner AND target_id=:job FOR UPDATE",
                owner=reservation.owner,
                job=reservation.job_id,
            )
            if not op or op["state"] != "writing":
                raise err(409, "Upload reservation changed.")
            result = await run(
                c,
                """UPDATE workbench.generation_jobs SET input_state='ready',input_payload=CAST(:payload AS jsonb),
                  updated_at=clock_timestamp(),updated_by=:actor WHERE id=:id AND team_id=:team
                  AND input_state='pending' AND request_fingerprint=:fp""",
                payload=jsonstr(payload),
                actor=scope.actor,
                id=reservation.job_id,
                team=scope.team_id,
                fp=meta.fingerprint,
            )
            if result.rowcount != 1:
                raise err(409, "Upload reservation changed.")
            await run(
                c,
                "UPDATE workbench.file_ops SET state='committed',cleanup_keys='[]'::jsonb,updated_at=clock_timestamp(),updated_by=:actor WHERE id=:owner",
                actor=scope.actor,
                owner=reservation.owner,
            )
            return await self.enqueue_attempt(
                c,
                scope,
                reservation.job_id,
                1,
                meta.request_id,
                meta.fingerprint,
                "glb",
                r["created_at"],
                "SINGLE-" + meta.name,
            )

    async def enqueue_attempt(
        self, c, scope, jid, number, request_id, fingerprint, fmt, created, name
    ):
        eid = uuid4() if number == 1 else request_id
        aid = uuid4()
        base = f"{prefix(scope.team_id, created)}/assets/{aid}"
        model = f"{base}/{'model.glb' if fmt == 'glb' else 'robot.zip'}"
        views = {v: f"{base}/previews/{v}.png" for v in PREVIEW_VIEWS}
        output = {
            "bucket": self.storage.bucket,
            "modelKey": model,
            "views": views,
            "receiptKey": f"{prefix(scope.team_id, created)}/jobs/{jid}/attempts/{eid}/receipt.json",
        }
        await run(
            c,
            """INSERT INTO workbench.job_execute_log(id,job_id,attempt_no,created_by,state,due_at,reserved_output_keys,updated_by)
          VALUES(:id,:job,:n,:actor,'queued',clock_timestamp(),CAST(:output AS jsonb),:actor)""",
            id=eid,
            job=jid,
            n=number,
            actor=scope.actor,
            output=jsonstr(output),
        )
        await run(
            c,
            """INSERT INTO workbench.assets(id,created_by,updated_by,name,attempt_id,source,kind,format,state,bucket)
         VALUES(:id,:actor,:actor,:name,:attempt,'ai','single',:fmt,'staging',:bucket)""",
            id=aid,
            actor=scope.actor,
            name=name,
            attempt=eid,
            fmt=fmt,
            bucket=self.storage.bucket,
        )
        await run(
            c,
            "INSERT INTO workbench.team_assets(team_id,asset_id,updated_by) VALUES(:team,:id,:actor)",
            team=scope.team_id,
            id=aid,
            actor=scope.actor,
        )
        return snapshot(jid, number, "queued")

    async def create_text_interview(
        self,
        scope,
        conversation_id,
        request_id,
        name,
        messages,
        *,
        locale=None,
        reauthorize=None,
    ):
        # Conversation is browser-owned; provider schema is unchanged.
        validate_messages(messages)
        if not self.prompt_checker:
            raise err(503, "Description quality check is unavailable.")
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            deadline = await read_prompt_check_timeout(c)
        if locale is not None and locale not in LOCALES:
            raise err(422, "Invalid generation locale.")
        name_suffix(name)
        try:
            await asyncio.wait_for(self.prompt_check_slots.acquire(), timeout=1)
        except TimeoutError:
            raise err(429, "Description quality check is busy.") from None
        try:
            async with asyncio.timeout(deadline):
                verdict = validate_verdict(
                    await self.prompt_checker.check(request_id, messages, locale or "zh-TW")
                )
        except TimeoutError:
            raise err(504, "Description quality check timed out.") from None
        finally:
            self.prompt_check_slots.release()
        if reauthorize is not None:
            scope = await verified_same(scope, reauthorize, write=True)
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
        return verdict

    async def create_text(
        self, scope, request_id, name, prompt, options=None, *, locale=None, reauthorize=None
    ):
        suffix = name_suffix(name)
        if (
            not isinstance(prompt, str)
            or not 1 <= len(prompt.strip()) <= 32000
            or len(prompt) > 32000
            or any(
                ord(ch) < 32
                and ch not in "\t\n\r"
                or 0xD800 <= ord(ch) <= 0xDFFF
                or ord(ch) == 127
                for ch in prompt
            )
        ):
            raise err(422, "Enter a valid generation prompt.")
        options = {} if options is None else options
        if locale is not None and (not isinstance(locale, str) or locale not in LOCALES):
            raise err(422, "Invalid generation locale.")
        if (
            not isinstance(options, dict)
            or set(options) - {"format"}
            or not isinstance(options.get("format", "urdf"), str)
            or options.get("format", "urdf") not in {"glb", "urdf"}
        ):
            raise err(422, "Invalid generation options.")
        fmt = "zip" if options.get("format", "urdf") == "urdf" else "glb"
        options = {"format": options.get("format", "urdf")}
        payload = {"prompt": prompt.strip(), "options": options}
        fingerprint = digest({"name": suffix, "sourceType": "text", **payload})
        replay_fingerprints = {fingerprint}

        # Final prompt submission has no provider I/O; queue atomically under the name lock.
        jid = uuid4()
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.team_id)
            cfg = await self.lock_source_protocol(c, "text")
            replay = await self.text_create_replay(c, scope, request_id, replay_fingerprints)
            if replay is not None:
                return replay
            if not self.text_enabled:
                raise err(503, "Text generation is temporarily unavailable.")
            self.check_source_protocol(cfg, "text")
            await assert_name_available(c, scope.team_id, "SINGLE-" + suffix)
            r = await row(
                c,
                """INSERT INTO workbench.generation_jobs(id,team_id,created_by,updated_by,request_id,request_fingerprint,
            source_type,name,input_payload,input_state) VALUES(:id,:w,:actor,:actor,:rid,:fingerprint,'text',:name,CAST(:payload AS jsonb),'ready')
            ON CONFLICT(team_id,created_by,request_id) DO NOTHING RETURNING id,created_at""",
                id=jid,
                w=scope.team_id,
                actor=scope.actor,
                rid=request_id,
                fingerprint=fingerprint,
                name="SINGLE-" + suffix,
                payload=jsonstr(payload),
            )
            if r:
                return await self.enqueue_attempt(
                    c,
                    scope,
                    jid,
                    1,
                    request_id,
                    fingerprint,
                    fmt,
                    r["created_at"],
                    "SINGLE-" + suffix,
                )
            replay = await self.text_create_replay(c, scope, request_id, replay_fingerprints)
            if replay is None:
                raise err(503, "Generation is temporarily paused.")
            return replay

    async def text_create_replay(self, c, scope, request_id, fingerprints):
        exists = await row(
            c,
            """SELECT j.source_type,j.request_fingerprint,e.attempt_no,j.id job_id,j.is_deleted,e.error_code
            FROM workbench.generation_jobs j LEFT JOIN workbench.job_execute_log e
              ON e.job_id=j.id AND e.attempt_no=1
            WHERE j.team_id=:w AND j.created_by=lower(:actor) AND j.request_id=:rid""",
            w=scope.team_id,
            actor=scope.actor,
            rid=request_id,
        )
        if exists is None:
            return None
        if exists["source_type"] != "text" or exists["request_fingerprint"] not in fingerprints:
            raise err(409, "Request ID is already associated with different input.")
        if exists["is_deleted"]:
            raise err(410, "This generation task was deleted.")
        if exists["attempt_no"] is None:
            raise err(503, "Generation receipt is temporarily unavailable.")
        if exists["error_code"] == "QUEUE_CANCELLED":
            return snapshot(exists["job_id"], exists["attempt_no"], "failed", "QUEUE_CANCELLED")
        return snapshot(exists["job_id"], exists["attempt_no"], "queued")

    async def get_view(self, conn, scope, jid):
        v = await row(conn, _VIEW + " AND j.id=:id", workspace=scope.team_id, id=jid)
        if not v:
            raise err(404, "Job not found.")
        return v

    async def list_jobs(self, scope, page, page_size, keyword, source_type, phase):
        where = ""
        params = {"workspace": scope.team_id}
        if keyword is not None:
            where += " AND position(lower(:keyword) in lower(coalesce(a.name,j.name)))>0"
            params["keyword"] = keyword
        if source_type == "image_video":
            where += " AND j.source_type IN ('image','video')"
        elif source_type:
            where += " AND j.source_type=:source"
            params["source"] = source_type
        async with self.db.transaction() as c:
            # Snapshot across aggregate + result page (repeatable read must be first statement).
            await run(c, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            await self.check_scope(c, scope)
            base = _VIEW + where
            counts = await rows(
                c, "SELECT phase,count(*) n FROM (" + base + ") v GROUP BY phase", **params
            )
            summary = {p: 0 for p in PHASES}
            for x in counts:
                if x["phase"] in summary:
                    summary[x["phase"]] = x["n"]
            filt = " WHERE phase=:phase" if phase else ""
            if phase:
                params["phase"] = phase
            records = await rows(
                c,
                "SELECT * FROM ("
                + base
                + ") v"
                + filt
                + " ORDER BY created_at DESC,id DESC LIMIT :lim OFFSET :off",
                **params,
                lim=page_size,
                off=(page - 1) * page_size,
            )
            queued_scopes = {
                "text" if x["source_type"] == "text" else "image_video"
                for x in records if x["phase"] == "queued"
            }
            timing_paused = {
                source for source in queued_scopes
                if not await admission_policy_available(c, source)
            }
        items = [make_summary(x) for x in records]
        for item in items:
            if item["phase"] == "queued" and (
                "text" if item["sourceType"] == "text" else "image_video"
            ) in timing_paused:
                item["paused"] = True
            if not scope.can_edit:
                item["canDelete"] = item["canCancel"] = False
            if not scope.can_edit or (item["sourceType"] == "text" and not self.text_enabled):
                item["canRetry"] = False
        return {
            "summary": summary,
            "total": summary[phase] if phase else sum(summary.values()),
            "items": items,
        }

    async def detail(self, scope, jid):
        async with self.db.transaction() as c:
            await self.check_scope(c, scope)
            v = await self.get_view(c, scope, jid)
            timing_paused = v["phase"] == "queued" and not await admission_policy_available(
                c, "text" if v["source_type"] == "text" else "image_video",
            )
        result = make_summary(v, True)
        if timing_paused:
            result["paused"] = True
        if not scope.can_edit:
            result["canDelete"] = result["canCancel"] = False
        if not scope.can_edit or (result["sourceType"] == "text" and not self.text_enabled):
            result["canRetry"] = False
        return result

    async def retry(self, scope, jid, rid, expected, reauthorize=None):
        fingerprint = digest({"jobId": str(jid), "expectedAttemptNo": expected})
        # Check exact replay before external work.
        async with self.db.transaction() as c:
            candidate = await row(
                c,
                "SELECT source_type FROM workbench.generation_jobs WHERE id=:id AND team_id=:w",
                id=jid,
                w=scope.team_id,
            )
            source_scope = (
                "text" if candidate and candidate["source_type"] == "text" else "image_video"
            )
            await self.check_scope(c, scope, write=True)
            protocol = await self.lock_source_protocol(c, source_scope)
            replay = await self.retry_snapshot(c, scope, rid, jid, fingerprint)
            if replay:
                return replay
            job = await row(
                c,
                "SELECT * FROM workbench.generation_jobs WHERE id=:id AND team_id=:w",
                id=jid,
                w=scope.team_id,
            )
            if not job:
                raise err(404, "Job not found.")
            if job["source_type"] == "text" and not self.text_enabled:
                raise err(503, "Text generation is temporarily unavailable.")
            if job["source_type"] == "video" and job["input_payload"].get("mediaContentType") != "application/zip":
                raise err(410, "Legacy video input cannot be retried; select frames again.")
            if ("text" if job["source_type"] == "text" else "image_video") != source_scope:
                raise err(409, "Generation source changed.")
            self.check_source_protocol(protocol, source_scope)
            current = await self.get_view(c, scope, jid)
            if current["attempt_no"] != expected or current["phase"] != "failed":
                raise err(409, "Generation attempt changed or is not retryable.")
            if not current["can_retry"]:
                raise err(410, "Generation input expired.")
            payload = job["input_payload"]
        if job["source_type"] != "text":
            try:
                await self.storage.verify(
                    payload["bucket"],
                    payload["mediaKey"],
                    payload["mediaSha256"],
                    payload["mediaBytes"],
                    payload["mediaContentType"],
                )
                await self.storage.verify(
                    payload["bucket"],
                    payload["selectionKey"],
                    payload["selectionSha256"],
                    payload["selectionBytes"],
                    "application/json",
                )
            except FileNotFoundError:
                raise err(410, "Generation input expired.") from None
            except ValueError:
                raise err(410, "Generation input integrity could not be verified.") from None
            except OSError:
                raise err(503, "Generation input storage is temporarily unavailable.") from None
        if reauthorize is not None:
            scope = await verified_same(scope, reauthorize, write=True)
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.team_id)
            protocol = await self.lock_source_protocol(c, source_scope)
            # Scope-wide request lock serializes different jobs using same retry ID.
            await run(
                c,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                key=f"retry:{scope.team_id}:{scope.actor}:{rid}",
            )
            replay = await self.retry_snapshot(c, scope, rid, jid, fingerprint)
            if replay:
                return replay
            latest = await row(
                c,
                "SELECT * FROM workbench.generation_jobs WHERE id=:id AND team_id=:w FOR UPDATE",
                id=jid,
                w=scope.team_id,
            )
            if latest is None:
                raise err(404, "Job not found.")
            if ("text" if latest["source_type"] == "text" else "image_video") != source_scope:
                raise err(409, "Generation source changed.")
            self.check_source_protocol(protocol, source_scope)
            v = await self.get_view(c, scope, jid)
            if v["attempt_no"] != expected or v["phase"] != "failed":
                raise err(409, "Generation attempt changed or is not retryable.")
            if not v["can_retry"] or latest["input_payload"] != payload:
                raise err(410, "Generation input expired.")
            if await row(
                c,
                "SELECT id FROM workbench.job_execute_log WHERE job_id=:jid AND created_by=lower(:actor) AND id=:rid",
                jid=jid,
                actor=scope.actor,
                rid=rid,
            ):
                raise err(409, "Use a new request ID for retry.")
            await assert_name_available(c, scope.team_id, latest["name"], skip_job=jid)
            if expected >= 2147483647:
                raise err(409, "Attempt limit reached.")
            fmt = (
                "zip"
                if latest["source_type"] == "text"
                and payload.get("options", {}).get("format", "urdf") == "urdf"
                else "glb"
            )
            await run(
                c,
                "UPDATE workbench.generation_jobs SET updated_at=clock_timestamp(),updated_by=:actor WHERE id=:id",
                id=jid,
                actor=scope.actor,
            )
            return await self.enqueue_attempt(
                c,
                scope,
                jid,
                expected + 1,
                rid,
                fingerprint,
                fmt,
                latest["created_at"],
                latest["name"],
            )

    async def retry_snapshot(self, c, scope, rid, jid, fingerprint):
        existing = await row(
            c,
            """SELECT e.job_id,e.attempt_no,e.created_by,j.team_id,j.is_deleted,e.error_code FROM workbench.job_execute_log e
           JOIN workbench.generation_jobs j ON j.id=e.job_id WHERE e.id=:rid""",
            rid=rid,
        )
        if existing:
            if (
                existing["team_id"] != scope.team_id
                or existing["created_by"].lower() != scope.actor.lower()
                or existing["job_id"] != jid
                or existing["attempt_no"] <= 1
                or digest({"jobId": str(jid), "expectedAttemptNo": existing["attempt_no"] - 1})
                != fingerprint
            ):
                raise err(409, "Request ID is already associated with different input.")
            if existing["is_deleted"]:
                raise err(410, "This generation task was deleted.")
            if existing["error_code"] == "QUEUE_CANCELLED":
                return snapshot(jid, existing["attempt_no"], "failed", "QUEUE_CANCELLED")
            return snapshot(jid, existing["attempt_no"], "queued")
        return None

    async def decide(self, scope, jid, attempt, rid, action, name=None):
        suffix = name_suffix(name) if name is not None else None
        fingerprint = digest(
            {"jobId": str(jid), "attemptNo": attempt, "action": action, "name": suffix}
        )
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            # Match platform name-lock order; request-key lock precedes per-asset decision.
            await run(
                c,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                key=f"workshop-name:{scope.team_id}",
            )
            await run(
                c,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                key=f"decide:{scope.team_id}:{scope.actor}:{rid}",
            )
            replay = await row(
                c,
                """SELECT e.callback_receipt->'decision' decision FROM workbench.job_execute_log e
               JOIN workbench.generation_jobs j ON j.id=e.job_id WHERE j.team_id=:w
               AND e.callback_receipt->'decision'->>'requestId'=:rid AND e.callback_receipt->'decision'->>'actor'=:actor""",
                w=scope.team_id,
                rid=str(rid),
                actor=scope.actor,
            )
            if replay:
                await self.get_view(c, scope, jid)
                decision = replay["decision"]
                if decision["fingerprint"] != fingerprint:
                    raise err(409, "Request ID is already associated with different input.")
                return decision["result"]
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id AND team_id=:w FOR UPDATE",
                id=jid,
                w=scope.team_id,
            )
            v = await self.get_view(c, scope, jid)
            if (
                v["attempt_no"] != attempt
                or v["phase"] != "pending_review"
                or not v["asset_id"]
            ):
                raise err(409, "Asset is not pending review.")
            a = await row(
                c, "SELECT * FROM workbench.assets WHERE id=:id FOR UPDATE", id=v["asset_id"]
            )
            if a["state"] != "pending_review":
                raise err(409, "Asset is already decided.")
            final = a["name"] if suffix is None else "SINGLE-" + suffix
            state = "saved" if action == "save" else "discarded"
            if state == "saved":
                await assert_name_available(c, scope.team_id, final, skip=a["id"])
            result = {"assetId": str(a["id"]), "state": state, "name": final}
            await run(
                c,
                "UPDATE workbench.assets SET state=:state,name=:name,updated_by=:actor,updated_at=clock_timestamp() WHERE id=:id",
                state=state,
                name=final,
                actor=scope.actor,
                id=a["id"],
            )
            await run(
                c,
                """UPDATE workbench.job_execute_log SET callback_receipt=callback_receipt||jsonb_build_object('decision',CAST(:decision AS jsonb)) WHERE id=:id""",
                id=v["attempt_id"],
                decision=jsonstr(
                    {
                        "actor": scope.actor,
                        "requestId": str(rid),
                        "fingerprint": fingerprint,
                        "result": result,
                    }
                ),
            )
            return result

    async def remove_task(self, scope, jid, expected, expected_phase, *, cancel=False):
        """Delete terminal task or cancel a genuinely ungranted queued attempt.
        Neither operation calls or claims to stop remote compute.
        """
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.team_id)
            hint = await row(c, "SELECT source_type FROM workbench.generation_jobs WHERE id=:id AND team_id=:w",
                             id=jid,w=scope.team_id)
            if not hint:
                raise err(404, "Job not found.")
            source = "text" if hint["source_type"] == "text" else "image_video"
            await self.lock_source_protocol(c, source)
            job = await row(c,"SELECT * FROM workbench.generation_jobs WHERE id=:id AND team_id=:w FOR UPDATE",
                            id=jid,w=scope.team_id)
            attempts = await rows(c,"SELECT * FROM workbench.job_execute_log WHERE job_id=:id ORDER BY attempt_no DESC FOR UPDATE",id=jid)
            latest = attempts[0] if attempts else None
            if (latest["attempt_no"] if latest else 0) != expected:
                raise err(409, "Generation attempt changed. Refresh and try again.")
            if job["is_deleted"]:
                if cancel:
                    raise err(410, "This generation task was deleted.")
                return {"jobId":str(jid), "deleted":True}
            if cancel:
                if latest and latest["state"] == "failed" and latest["error_code"] == "QUEUE_CANCELLED":
                    return {"jobId":str(jid),"attemptNo":expected,"cancelled":True}
                if (not latest or latest["state"] != "queued" or latest["execution_id"] is not None
                        or latest["dispatch_id"] is not None or latest["admitted_at"] is not None
                        or latest["lease_token"] is not None):
                    raise err(409,"Only a queued, ungranted task can be cancelled.")
                await run(c,"""UPDATE workbench.job_execute_log SET state='failed',due_at=NULL,
                    error_code='QUEUE_CANCELLED',error_message='Generation cancelled before dispatch.',
                    updated_at=clock_timestamp(),updated_by=:actor WHERE id=:id""",
                    actor=scope.actor,id=latest["id"])
                await run(c,"""UPDATE workbench.assets SET state='discarded',updated_at=clock_timestamp(),
                    updated_by=:actor WHERE attempt_id=:id AND state='staging'""",actor=scope.actor,id=latest["id"])
                return {"jobId":str(jid),"attemptNo":expected,"cancelled":True}
            if (await self.get_view(c, scope, jid))["phase"] != expected_phase:
                raise err(409, "Generation phase changed. Refresh and confirm deletion again.")
            if any(a["state"] not in ("succeeded","failed") for a in attempts):
                raise err(409,"Generation is active. Wait until it finishes or cancel queued work.")
            if await row(c,"SELECT id FROM workbench.file_ops WHERE target_type='job_input' AND target_id=:id AND state='writing' FOR UPDATE",id=jid):
                raise err(409,"Upload is active. Wait until it finishes.")
            if not latest:
                view = await self.get_view(c,scope,jid)
                if view["phase"] != "upload_failed":
                    raise err(409,"Upload is not yet terminal.")
            assets = await rows(c,"""SELECT a.* FROM workbench.assets a JOIN workbench.job_execute_log e
                      ON e.id=a.attempt_id WHERE e.job_id=:id ORDER BY a.id FOR UPDATE OF a""",id=jid)
            for asset in assets:
                if asset["is_competition_registered"]:
                    raise err(403,"Registered models cannot be deleted.")
                if await row(c,"SELECT id FROM workbench.file_ops WHERE target_type='asset' AND target_id=:id AND state='writing' FOR UPDATE",id=asset["id"]):
                    raise err(409,"This model is currently being saved.")
            for asset in assets:
                if asset["state"] == "saved":
                    # Retain all saved model files and provenance, even with a hidden task.
                    await run(c,"""UPDATE workbench.assets SET is_deleted=true,revision=revision+1,
                        updated_at=clock_timestamp(),updated_by=:actor WHERE id=:id AND NOT is_deleted""",
                        actor=scope.actor,id=asset["id"])
                elif asset["state"] != "discarded":
                    await run(c,"""UPDATE workbench.assets SET state='discarded',updated_at=clock_timestamp(),
                        updated_by=:actor WHERE id=:id""",actor=scope.actor,id=asset["id"])
            await run(c,"""UPDATE workbench.generation_jobs SET is_deleted=true,
                input_payload=CASE WHEN source_type='text' THEN '{}'::jsonb ELSE input_payload END,
                input_state=CASE WHEN source_type='text' THEN 'deleted' ELSE input_state END,
                updated_at=clock_timestamp(),updated_by=:actor WHERE id=:id""",actor=scope.actor,id=jid)
            return {"jobId":str(jid),"deleted":True}

    async def preview(self, scope, jid, attempt, view, reauthorize=None):
        async with self.db.transaction() as c:
            await self.check_scope(c, scope)
            v = await self.get_view(c, scope, jid)
            if v["attempt_no"] != attempt or v["phase"] not in {"pending_review", "saved"}:
                raise err(409, "Preview not ready or attempt changed.")
            if v["is_deleted"]:
                raise err(404, "Preview not found.")
            manifest = v["file_manifest"]
            revision = v["revision"]
            bucket = v["bucket"]
            if view not in manifest_views(manifest):
                raise err(404, "Preview view not available.")
            obj = manifest["views"][view]
            aid = v["asset_id"]
        try:
            stored = await self.storage.get(bucket, obj["key"], 8 * 1024**2)
        except FileNotFoundError:
            raise err(404, "Preview not found.") from None
        except (ValueError, OSError):
            raise err(503, "Preview integrity could not be verified.") from None
        if (
            stored.content_type != "image/png"
            or len(stored.data) != obj["bytes"]
            or (obj.get("sha256") and hashlib.sha256(stored.data).hexdigest() != obj["sha256"])
            or (obj.get("etag") and stored.etag != obj["etag"])
        ):
            raise err(503, "Preview integrity could not be verified.")
        try:
            await asyncio.to_thread(
                validate_provider_preview,
                stored.data,
                require_visible=len(manifest_views(v["file_manifest"])) == len(PREVIEW_VIEWS),
            )
        except ValueError:
            raise err(502, "Stored preview is invalid.") from None
        if reauthorize is not None:
            scope = await verified_same(scope, reauthorize)
        async with self.db.transaction() as c:
            await self.check_scope(c, scope)
            latest = await self.get_view(c, scope, jid)
            if latest["is_deleted"]:
                raise err(404, "Preview not found.")
            if (
                latest["asset_id"] != aid
                or latest["revision"] != revision
                or latest["file_manifest"] != manifest
                or latest["phase"] not in {"pending_review", "saved"}
            ):
                raise err(409, "Preview changed; refresh the result.")
        return stored.data


async def schedule_timeout_output_cleanup(c, attempt, *, include_receipt=False):
    """Same durable GC record, exact revoked output keys, no bucket scan."""
    from uuid import NAMESPACE_URL, uuid5

    out = attempt["reserved_output_keys"]
    keys = [out["modelKey"], *out["views"].values()]
    if include_receipt:
        keys.append(out["receiptKey"])
    oid = uuid5(NAMESPACE_URL, f"workbench:job_output:{attempt['id']}:platform-timeout")
    # Do not refresh updated_at during routine rechecks; otherwise the normal
    # orphan grace would never elapse. Union pending keys from partial GC.
    await run(c, """INSERT INTO workbench.file_ops(id,target_type,target_id,requested_by,
        state,bucket,cleanup_keys,updated_by) VALUES(:id,'job_output',:target,'gc',
        'committed',:bucket,CAST(:keys AS jsonb),'gc')
        ON CONFLICT(id) DO UPDATE SET cleanup_keys=(
            SELECT coalesce(jsonb_agg(DISTINCT value),'[]'::jsonb)
            FROM jsonb_array_elements(workbench.file_ops.cleanup_keys || EXCLUDED.cleanup_keys)
        ) WHERE workbench.file_ops.state='committed' AND workbench.file_ops.bucket=EXCLUDED.bucket""",
        id=oid,target=attempt["id"],bucket=out["bucket"],keys=jsonstr(sorted(set(keys))))
    return {"id":oid,"target_type":"job_output","target_id":attempt["id"],
            "bucket":out["bucket"],"state":"committed","candidate_prefix":None,"cleanup_keys":keys}


async def reschedule_late_timeout_cleanup(db, data, source_scope):
    # Only a validated exact stale execution may refresh its own reserved
    # keys. Never trust object paths supplied by a rejected callback.
    if data["event"] not in {"succeeded","failed"}:
        return None
    async with db.transaction() as c:
        job = await row(c, """SELECT j.id FROM workbench.generation_jobs j
          JOIN workbench.job_execute_log e ON e.job_id=j.id WHERE e.id=:id
          AND (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope FOR UPDATE OF j""",
          id=UUID(data["requestId"]),scope=source_scope)
        if not job:
            return
        current = await row(c,"""SELECT * FROM workbench.job_execute_log WHERE id=:id
          AND state='failed' AND dispatch_id=:dispatch AND execution_id=:execution FOR UPDATE""",
          id=UUID(data["requestId"]),dispatch=UUID(data["dispatchId"]),execution=UUID(data["executionId"]))
        if current and current["callback_receipt"].get("platformTimeout") and current["reserved_output_keys"]:
            return await schedule_timeout_output_cleanup(c,current,include_receipt=bool(current["callback_receipt"].get("receiptRetired")))


async def schedule_generation_gc(db, *, retry_hours, receipt_days, discarded_days):
    """Retire only exact generation object keys under authoritative job/attempt locks."""
    from uuid import NAMESPACE_URL, uuid5

    async def schedule(c, kind, target, event, bucket, keys):
        keys = sorted(set(keys))
        if not keys:
            return
        oid = uuid5(NAMESPACE_URL, f"workbench:{kind}:{target}:{event}")
        await run(
            c,
            """INSERT INTO workbench.file_ops(id,target_type,target_id,requested_by,
            state,bucket,cleanup_keys,updated_by) VALUES(:id,:kind,:target,'gc',
            'committed',:bucket,CAST(:keys AS jsonb),'gc') ON CONFLICT(id) DO NOTHING""",
            id=oid,
            kind=kind,
            target=target,
            bucket=bucket,
            keys=jsonstr(keys),
        )

    async with db.transaction() as c:
        items = await rows(
            c,
            """SELECT j.id FROM workbench.generation_jobs j
            JOIN LATERAL (SELECT state,updated_at FROM workbench.job_execute_log
              WHERE job_id=j.id ORDER BY attempt_no DESC LIMIT 1) e ON true
            WHERE j.source_type IN ('image','video') AND j.input_state='ready'
             AND (e.state='succeeded' OR e.state='failed' AND (j.is_deleted OR e.updated_at<=clock_timestamp()-make_interval(hours=>:hours)))""",
            hours=retry_hours,
        )
    for item in items:
        async with db.transaction() as c:
            j = await row(
                c,
                "SELECT * FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=item["id"],
            )
            e = await row(
                c,
                """SELECT state,(updated_at<=clock_timestamp()-make_interval(hours=>:hours)) old
                 FROM workbench.job_execute_log WHERE job_id=:id ORDER BY attempt_no DESC LIMIT 1 FOR UPDATE""",
                id=j["id"],
                hours=retry_hours,
            )
            if (
                j["input_state"] != "ready"
                or not e
                or not (e["state"] == "succeeded" or e["state"] == "failed" and (j["is_deleted"] or e["old"]))
            ):
                continue
            payload = j["input_payload"]
            await schedule(
                c,
                "job_input",
                j["id"],
                "retire",
                payload["bucket"],
                [payload["mediaKey"], payload["selectionKey"]],
            )
            await run(
                c,
                "UPDATE workbench.generation_jobs SET input_state='deleting' WHERE id=:id",
                id=j["id"],
            )

    async with db.transaction() as c:
        attempts = await rows(
            c,
            """SELECT e.id,e.job_id FROM workbench.job_execute_log e
            JOIN workbench.generation_jobs j ON j.id=e.job_id LEFT JOIN workbench.assets a ON a.attempt_id=e.id WHERE e.state IN ('succeeded','failed')
            AND e.released_at IS NOT NULL AND e.reserved_output_keys IS NOT NULL
            AND ((e.updated_at<=clock_timestamp()-make_interval(days=>:receipt)
                    AND (NOT (e.callback_receipt ? 'receiptRetired')
                        OR (a.id IS NULL AND e.state='failed' AND NOT (e.callback_receipt ? 'outputRetired'))))
                 OR (a.state='discarded' AND (j.is_deleted OR a.updated_at<=clock_timestamp()-make_interval(days=>:discarded))
                     AND NOT (e.callback_receipt ? 'outputRetired'))
                 OR (e.callback_receipt ? 'platformTimeout' AND (NOT (e.callback_receipt ? 'receiptRetired') OR e.updated_at>clock_timestamp()-make_interval(days=>:receipt))))""",
            receipt=receipt_days,
            discarded=discarded_days,
        )
    for item in attempts:
        async with db.transaction() as c:
            job = await row(
                c,
                "SELECT id,is_deleted FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=item["job_id"],
            )
            e = await row(
                c,
                """SELECT *,updated_at<=clock_timestamp()-make_interval(days=>:days) old
                FROM workbench.job_execute_log WHERE id=:id FOR UPDATE""",
                id=item["id"],
                days=receipt_days,
            )
            a = await row(
                c,
                """SELECT *,updated_at<=clock_timestamp()-make_interval(days=>:days) old
                FROM workbench.assets WHERE attempt_id=:id FOR UPDATE""",
                id=item["id"],
                days=discarded_days,
            )
            if e["state"] not in ("succeeded", "failed") or not e["released_at"]:
                continue
            ledger = e["callback_receipt"]
            out = e["reserved_output_keys"]
            if ledger.get("platformTimeout"):
                # Recheck the same bounded set of old keys once per daily GC
                # during receipt retention; a late callback can also re-arm
                # the same record after the window. No full MinIO scan.
                if not e["old"] or not ledger.get("receiptRetired"):
                    await schedule_timeout_output_cleanup(c,e,include_receipt=e["old"])
                if e["old"]:
                    ledger["receiptRetired"] = True
                    ledger["outputRetired"] = True
            if e["old"] and not ledger.get("receiptRetired"):
                await schedule(
                    c, "job_output", e["id"], "receipt", out["bucket"], [out["receiptKey"]]
                )
                ledger["receiptRetired"] = True
            if (
                a is None
                and e["state"] == "failed"
                and e["old"]
                or a is not None
                and a["state"] == "discarded"
                and not a["is_deleted"]
                and (a["old"] or job["is_deleted"])
            ) and not ledger.get("outputRetired"):
                keys = [out["modelKey"], *out["views"].values()]
                await schedule(c, "job_output", e["id"], "discarded", out["bucket"], keys)
                if a is not None:
                    await schedule(c, "asset", a["id"], "discarded-source", a["bucket"],
                                   source_material_keys(a["source_material"]))
                    await run(
                        c,
                        "UPDATE workbench.assets SET file_manifest=NULL,source_material=NULL WHERE id=:id",
                        id=a["id"],
                    )
                ledger["outputRetired"] = True
            await run(
                c,
                "UPDATE workbench.job_execute_log SET callback_receipt=CAST(:ledger AS jsonb) WHERE id=:id",
                id=e["id"],
                ledger=jsonstr(ledger),
            )
