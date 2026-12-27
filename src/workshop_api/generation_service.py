"""PostgreSQL-backed V2.3 generation application; all writes are scoped and fenced."""

import asyncio
import hashlib
import io
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import BinaryIO, Protocol
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text

from .access_policy import global_read_only
from .generation_input import UploadMeta, canonical, digest, name_suffix, validate_image
from .platform.identity import has_current_admin_role
from .platform.metadata import assert_name_available, lock_names
from .preview_views import ORTHOGONAL_VIEWS, PREVIEW_VIEWS, available_views
from .protected_png import validate_provider_preview
from .v24_prompt_check import (
    LOCALES,
    MAX_HISTORY,
    MAX_TURNS,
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


class GenerationStorage(Protocol):
    bucket: str

    async def put_file(
        self, bucket: str, key: str, file: BinaryIO, content_type: str, sha256: str, size: int
    ) -> str: ...
    async def verify(
        self, bucket: str, key: str, sha256: str, size: int, content_type: str
    ) -> str: ...
    async def get(self, bucket: str, key: str, max_bytes: int) -> ObjectData: ...
    async def delete(self, bucket: str, key: str) -> None: ...
    async def list_job_input(self, bucket: str, prefix: str) -> list[dict]: ...


@dataclass(frozen=True)
class Scope:
    workspace_id: UUID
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
        current.workspace_id != old.workspace_id
        or current.actor != old.actor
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


def snapshot(job, attempt, phase, error_code=None, progress=None):
    out = {"jobId": str(job), "attemptNo": attempt, "phase": phase}
    if error_code is not None:
        out["errorCode"] = error_code
    if phase == "running" and progress is not None:
        out["progress"] = progress
    return out


def make_summary(r, detail=False):
    phase = r["phase"]
    data = snapshot(r["id"], r["attempt_no"], phase, r["error_code"], r["progress"])
    data.update(
        name=r["name"],
        sourceType=r["source_type"],
        createdBy=r["created_by"],
        createdAt=ts(r["created_at"]),
        updatedAt=ts(r["last_update"]),
        canRetry=bool(r["can_retry"]),
    )
    data["availableViews"] = (
        available_views(r.get("file_manifest"), r.get("preview_keys"))
        if phase in {"pending_review", "saved"} and r.get("deleted_at") is None
        else []
    )
    if detail:
        if phase in {"failed", "upload_failed"}:
            data["errorMessage"] = r["error_message"]
        if r["source_type"] != "text" and r["input_expires_at"] is not None:
            data["inputExpiresAt"] = ts(r["input_expires_at"])
    return data


_VIEW = """SELECT j.id,j.workspace_id,coalesce(a.name,j.name) name,j.source_type,j.created_by,j.created_at,j.input_state,j.input_expires_at,
 coalesce(e.attempt_no,0) attempt_no, greatest(j.updated_at,coalesce(e.updated_at,j.updated_at),coalesce(a.updated_at,j.updated_at)) last_update,
 CASE WHEN e.id IS NULL THEN CASE WHEN j.input_state='uploading' THEN 'uploading' ELSE 'upload_failed' END
 WHEN e.state='queued' THEN 'queued' WHEN e.state='failed' THEN 'failed'
 WHEN e.state='succeeded' THEN coalesce(a.state,'running') ELSE 'running' END phase,
 CASE WHEN e.id IS NULL THEN j.upload_error_code ELSE e.error_code END error_code,
 CASE WHEN e.id IS NULL THEN j.upload_error_message ELSE e.error_message END error_message,
 e.progress,
 (coalesce(e.state='failed',false) AND j.input_state='ready'
 AND (j.source_type='text' OR (j.input_expires_at IS NOT NULL AND j.input_expires_at>clock_timestamp()))) can_retry,
 a.id asset_id,a.bucket,a.file_manifest,a.preview_keys,a.revision,a.deleted_at,a.decision_name,a.decided_by,a.decision_request_id,a.decision_fingerprint,a.state asset_state,
 e.id attempt_id
 FROM workbench.generation_jobs j
 LEFT JOIN LATERAL (SELECT * FROM workbench.job_execute_log e1 WHERE e1.job_id=j.id ORDER BY attempt_no DESC LIMIT 1) e ON true
 LEFT JOIN workbench.assets a ON a.attempt_id=e.id
 WHERE j.workspace_id=:workspace"""


class GenerationV23Service:
    def __init__(
        self,
        db,
        storage: GenerationStorage,
        *,
        video_decoder=None,
        spool_dir=None,
        text_enabled=False,
        callback_enabled=False,
        text_callback_enabled=False,
        prompt_check_required=False,
        prompt_checker=None,
    ):
        self.db, self.storage, self.video_decoder, self.spool_dir = (
            db,
            storage,
            video_decoder,
            spool_dir,
        )
        self.upload_slots = asyncio.Semaphore(2)
        self.text_enabled = text_enabled
        self.callback_enabled = callback_enabled
        self.text_callback_enabled = text_callback_enabled
        self.prompt_check_required = prompt_check_required
        self.prompt_checker = prompt_checker
        self.prompt_check_slots = asyncio.Semaphore(4)

    async def lock_source_protocol(self, c, source_scope="image_video"):
        """Serialize new reservations with protocol cutover; lock global before scope."""
        await row(
            c, "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE"
        )
        cfg = await row(
            c,
            "SELECT provider_protocol,admission_open FROM workbench.job_runtime_config WHERE scope=:source FOR UPDATE",
            source=source_scope,
        )
        if cfg is None:
            raise err(503, "Generation configuration is not available.")
        return cfg

    def check_source_protocol(self, cfg, source_scope="image_video", *, new=False):
        enabled = (
            self.text_callback_enabled if source_scope == "text" else self.callback_enabled
        )
        expected = "callback_v24" if enabled else "receipt_v23"
        if cfg["provider_protocol"] != expected:
            raise err(503, "Generation protocol is changing.")
        if new and not cfg["admission_open"]:
            raise err(503, "Generation is temporarily paused.")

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
        delegated = admin_current and (scope.explicit_workspace or (not write and not scope.member_verified))
        if write and site_frozen and not admin_current:
            raise err(403, "The workshop is read-only.")
        r = await row(
            conn,
            """SELECT official_team_id,member_nt,is_active,read_only
            FROM workbench.team_workspaces WHERE id=:workspace FOR SHARE""",
            workspace=scope.workspace_id,
        )
        if not r or not r["is_active"] or r["official_team_id"] != scope.team_id:
            raise err(404, "Workspace not found.")
        if write and (not scope.can_edit or (r["read_only"] and not admin_current)):
            raise err(403, "Workspace access is not permitted.")
        if scope.member_verified and scope.actor in r["member_nt"]:
            return
        if delegated:
            return
        raise err(403, "Workspace access is not permitted.")

    async def reserve_upload(self, scope, meta: UploadMeta):
        owner = uuid4()
        job = uuid4()
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.workspace_id)
            cfg = await self.lock_source_protocol(c)
            self.check_source_protocol(cfg)
            await run(
                c,
                """INSERT INTO workbench.generation_jobs
              (id,workspace_id,created_by,request_id,request_fingerprint,source_type,name,input_state,upload_owner,upload_fence,upload_lease_until)
              SELECT :id,:w,:actor,:request,:fingerprint,:source,:name,'uploading',:owner,1,clock_timestamp()+interval '10 minutes' WHERE :admission_open
              ON CONFLICT(workspace_id,created_by,request_id) DO NOTHING""",
                id=job,
                w=scope.workspace_id,
                actor=scope.actor,
                request=meta.request_id,
                fingerprint=meta.fingerprint,
                source=meta.source_type,
                name="SINGLE-" + meta.name,
                owner=owner,
                admission_open=cfg["admission_open"],
            )
            r = await row(
                c,
                """SELECT *,upload_lease_until>clock_timestamp() AS lease_valid
              FROM workbench.generation_jobs WHERE workspace_id=:w AND created_by=:actor AND request_id=:request FOR UPDATE""",
                w=scope.workspace_id,
                actor=scope.actor,
                request=meta.request_id,
            )
            if r is None:
                raise err(503, "Generation is temporarily paused.")
            if r["request_fingerprint"] != meta.fingerprint:
                raise err(409, "Request ID is already associated with different input.")
            jid = r["id"]
            if r["upload_owner"] == owner:
                await assert_name_available(c, scope.workspace_id, r["name"], skip_job=jid)
                return Reservation(jid, owner, r["upload_fence"], snapshot(jid, 0, "uploading"))
            if r["input_state"] == "uploading" and r["lease_valid"]:
                return Reservation(jid, None, r["upload_fence"], snapshot(jid, 0, "uploading"))
            if r["input_state"] in {"uploading", "upload_failed"}:
                self.check_source_protocol(cfg, new=True)
                await assert_name_available(c, scope.workspace_id, r["name"], skip_job=jid)
                rr = await row(
                    c,
                    """UPDATE workbench.generation_jobs SET input_state='uploading',upload_owner=:owner,
                  upload_fence=upload_fence+1,upload_lease_until=clock_timestamp()+interval '10 minutes',
                  upload_error_code=NULL,upload_error_message=NULL,updated_at=clock_timestamp()
                  WHERE id=:id RETURNING upload_fence""",
                    owner=owner,
                    id=jid,
                )
                return Reservation(
                    jid, owner, rr["upload_fence"], snapshot(jid, 0, "uploading")
                )
            v = await row(c, _VIEW + " AND j.id=:id", workspace=scope.workspace_id, id=jid)
            return Reservation(
                jid,
                None,
                r["upload_fence"],
                snapshot(jid, v["attempt_no"], v["phase"], v["error_code"], v["progress"]),
            )

    async def upload_fail(self, reservation, code, message):
        if reservation is None or reservation.owner is None:
            return
        async with self.db.transaction() as c:
            await run(
                c,
                """UPDATE workbench.generation_jobs SET input_state='upload_failed',upload_owner=NULL,
              upload_lease_until=NULL,upload_error_code=:code,upload_error_message=:message,updated_at=clock_timestamp()
              WHERE id=:id AND input_state='uploading' AND upload_owner=:owner AND upload_fence=:fence AND upload_lease_until>clock_timestamp()""",
                id=reservation.job_id,
                owner=reservation.owner,
                fence=reservation.fence,
                code=code,
                message=message,
            )

    async def finish_upload(self, scope, reservation, meta, file, size, reauthorize=None):
        if reservation.owner is None:
            return reservation.snapshot
        if meta.source_type == "image":
            ext, mime = await asyncio.to_thread(validate_image, file, meta.selection)
        elif self.video_decoder is not None:
            ext, mime = await asyncio.to_thread(self.video_decoder, file, meta.selection)
        else:
            raise err(503, "Video decoding is temporarily unavailable.")
        # Reserve path using original persisted date. No PG transaction spans external I/O.
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            self.check_source_protocol(await self.lock_source_protocol(c))
            r = await row(
                c,
                """SELECT created_at FROM workbench.generation_jobs WHERE id=:id AND upload_owner=:owner
             AND upload_fence=:fence AND input_state='uploading' AND upload_lease_until>clock_timestamp()""",
                id=reservation.job_id,
                owner=reservation.owner,
                fence=reservation.fence,
            )
            if not r:
                raise err(409, "Upload reservation expired.")
        base = f"{prefix(scope.team_id, r['created_at'])}/jobs/{reservation.job_id}/input/{reservation.fence}-{reservation.owner}"
        media = f"{base}/source.{ext}"
        selection = f"{base}/selection.json"
        bucket = self.storage.bucket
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
            await lock_names(c, scope.workspace_id)
            await assert_name_available(c, scope.workspace_id, "SINGLE-" + meta.name, skip_job=reservation.job_id)
            self.check_source_protocol(await self.lock_source_protocol(c))
            result = await run(
                c,
                """UPDATE workbench.generation_jobs SET input_state='ready',input_payload=CAST(:payload AS jsonb),
              upload_owner=NULL,upload_lease_until=NULL,updated_at=clock_timestamp()
              WHERE id=:id AND workspace_id=:w AND upload_owner=:owner AND upload_fence=:fence
              AND input_state='uploading' AND upload_lease_until>clock_timestamp() AND request_fingerprint=:fingerprint""",
                payload=jsonstr(payload),
                id=reservation.job_id,
                w=scope.workspace_id,
                owner=reservation.owner,
                fence=reservation.fence,
                fingerprint=meta.fingerprint,
            )
            if result.rowcount != 1:
                raise err(409, "Upload reservation changed.")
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
        eid = uuid4()
        aid = uuid4()
        out = snapshot(jid, number, "queued")
        job = await row(
            c, "SELECT source_type FROM workbench.generation_jobs WHERE id=:id", id=jid
        )
        callback = (
            self.text_callback_enabled
            if job["source_type"] == "text"
            else self.callback_enabled
        )
        receipt_key = (
            f"{prefix(scope.team_id, created)}/jobs/{jid}/attempts/{eid}/receipt.json"
            if callback
            else None
        )
        readonly_grant = (
            scope.admin_role_create_time if scope.is_admin is True
            and scope.admin_role_create_time is not None
            and await has_current_admin_role(c, scope.actor, lock=True, create_time=scope.admin_role_create_time)
            else None
        )
        await run(
            c,
            """INSERT INTO workbench.job_execute_log
          (id,workspace_id,job_id,attempt_no,request_id,requested_by,request_fingerprint,accepted_snapshot,state,receipt_key,readonly_bypass_role_create_time)
          VALUES(:eid,:w,:jid,:number,:rid,:actor,:fingerprint,CAST(:snapshot AS jsonb),'queued',:receipt,:readonly_grant)""",
            eid=eid,
            w=scope.workspace_id,
            jid=jid,
            number=number,
            rid=request_id,
            actor=scope.actor,
            fingerprint=fingerprint,
            snapshot=jsonstr(out),
            receipt=receipt_key,
            readonly_grant=readonly_grant,
        )
        base = f"{prefix(scope.team_id, created)}/assets/{aid}"
        model = f"{base}/{'model.glb' if fmt == 'glb' else 'robot.zip'}"
        view_names = PREVIEW_VIEWS if callback else ORTHOGONAL_VIEWS
        previews = {v: f"{base}/previews/{v}.png" for v in view_names}
        await run(
            c,
            """INSERT INTO workbench.assets
          (id,workspace_id,created_by,name,attempt_id,source,kind,format,state,bucket,model_key,preview_keys)
          VALUES(:aid,:w,:actor,:name,:eid,'ai','single',:fmt,'staging',:bucket,:model,CAST(:previews AS jsonb))""",
            aid=aid,
            w=scope.workspace_id,
            actor=scope.actor,
            name=name,
            eid=eid,
            fmt=fmt,
            bucket=self.storage.bucket,
            model=model,
            previews=jsonstr(previews),
        )
        return out

    async def _interview_previous(self, c, scope, cid, rid, suffix, locale, messages, fingerprint):
        """Return checked previous state, or stable latest round replay."""
        prior = await row(
            c,
            """SELECT *,expires_at>clock_timestamp() AS active
            FROM workbench.prompt_check_conversations WHERE id=:id FOR UPDATE""",
            id=cid,
        )
        other_request = await row(
            c,
            """SELECT id FROM workbench.prompt_check_conversations
            WHERE workspace_id=:w AND actor_nt=:actor AND last_request_id=:rid AND id<>:id""",
            w=scope.workspace_id, actor=scope.actor, rid=rid, id=cid,
        )
        if other_request is not None:
            raise err(409, "Request ID is already associated with a different conversation.")
        if prior is None:
            if len(messages) != 1:
                raise err(409, "Conversation has expired or history does not match. Start again.")
            return None, None
        if (
            prior["workspace_id"] != scope.workspace_id
            or prior["actor_nt"] != scope.actor
            or prior["model_name"] != suffix
            or prior["locale"] != locale
        ):
            raise err(409, "Conversation does not match the current model or workspace.")
        if not prior["active"]:
            raise err(409, "Conversation has expired. Start again.")
        if prior["last_request_id"] == rid:
            if prior["input_sha"] != fingerprint:
                raise err(409, "Request ID is already associated with different input.")
            return prior, prior["response"]
        if rid in prior["request_ids"]:
            raise err(409, "Request ID is already associated with an earlier conversation turn.")
        if prior["response"]["stage"] == "passed":
            raise err(409, "This conversation has already been submitted.")
        if len(messages) < 3 or digest(messages[:-1]) != prior["history_sha"]:
            raise err(409, "Conversation history has changed. Start again.")
        answer = messages[-1]["content"]
        if prior["response"]["stage"] == "confirm" and not (
            answer == "y" or (answer.startswith("n\n") and answer[2:].strip())
        ):
            raise err(422, "Confirm with y or provide changes after n.")
        return prior, None

    async def create_text_interview(
        self, scope, conversation_id, request_id, name, messages, *, locale=None, reauthorize=None
    ):
        """Stateless upstream; short PG transactions authenticate the transcript and fence turns."""
        suffix = name_suffix(name)
        messages = validate_messages(messages)
        locale = "zh-TW" if locale is None else locale
        if not isinstance(locale, str) or locale not in LOCALES:
            raise err(422, "Invalid generation locale.")
        fingerprint = digest({
            "conversationId": str(conversation_id), "name": suffix, "sourceType": "text",
            "locale": locale, "messages": messages,
        })
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.workspace_id)
            accepted = await self.text_create_replay(c, scope, request_id, {fingerprint})
            if accepted is not None:
                return {"stage": "passed", "passed": True, "feedback": "", "job": accepted}
            prior, replay = await self._interview_previous(
                c, scope, conversation_id, request_id, suffix, locale, messages, fingerprint
            )
            if replay is not None:
                return replay
            if not self.text_enabled or not self.text_callback_enabled or self.prompt_checker is None:
                raise err(503, "Text generation is temporarily unavailable.")
            cfg = await self.lock_source_protocol(c, "text")
            self.check_source_protocol(cfg, "text", new=True)
            await assert_name_available(c, scope.workspace_id, "SINGLE-" + suffix)

        # Provider is independent and read-only. No SQL lock, connection, or generation
        # permit is held while it computes. A concurrent turn cannot commit over a winner.
        verdict, check_error = None, None
        try:
            try:
                await asyncio.wait_for(self.prompt_check_slots.acquire(), timeout=1)
            except TimeoutError:
                raise err(429, "Description quality check is busy.") from None
            try:
                verdict = validate_verdict(
                    await self.prompt_checker.check(request_id, messages, locale)
                )
            finally:
                self.prompt_check_slots.release()
        except HTTPException as exc:
            check_error = exc
        if reauthorize is None:
            raise err(503, "Workspace authorization could not be refreshed.")
        scope = await verified_same(scope, reauthorize, write=True)

        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.workspace_id)
            accepted = await self.text_create_replay(c, scope, request_id, {fingerprint})
            if accepted is not None:
                return {"stage": "passed", "passed": True, "feedback": "", "job": accepted}
            current, replay = await self._interview_previous(
                c, scope, conversation_id, request_id, suffix, locale, messages, fingerprint
            )
            if replay is not None:
                return replay
            if (prior is None) != (current is None) or (
                prior is not None and current["last_request_id"] != prior["last_request_id"]
            ):
                raise err(409, "A newer conversation reply is available. Start again.")
            if check_error is not None:
                raise check_error
            if verdict["passed"]:
                if (
                    prior is None
                    or prior["response"]["stage"] != "confirm"
                    or messages[-1]["content"] != "y"
                ):
                    raise err(503, "Description quality check returned an invalid result.")
                cfg = await self.lock_source_protocol(c, "text")
                self.check_source_protocol(cfg, "text", new=True)
                await assert_name_available(c, scope.workspace_id, "SINGLE-" + suffix)
                payload = {
                    "prompt": prior["response"]["feedback"],
                    "options": {"format": "urdf"},
                    "promptCheck": {
                        "checkedAt": ts(datetime.now(timezone.utc)),
                        "policyRevision": "v24-urdf-interview",
                    },
                }
                jid = uuid4()
                r = await row(
                    c,
                    """INSERT INTO workbench.generation_jobs(id,workspace_id,created_by,request_id,request_fingerprint,
                    source_type,name,input_payload,input_state)
                    SELECT :id,:w,:actor,:rid,:fingerprint,'text',:name,CAST(:payload AS jsonb),'ready'
                    WHERE :admission_open
                    ON CONFLICT(workspace_id,created_by,request_id) DO NOTHING RETURNING id,created_at""",
                    id=jid, w=scope.workspace_id, actor=scope.actor, rid=request_id,
                    fingerprint=fingerprint, name="SINGLE-" + suffix,
                    payload=jsonstr(payload), admission_open=cfg["admission_open"],
                )
                if r is None:
                    raise err(409, "Request ID is already associated with different input.")
                verdict = {
                    **verdict,
                    "job": await self.enqueue_attempt(
                        c, scope, jid, 1, request_id, fingerprint, "zip", r["created_at"],
                        "SINGLE-" + suffix,
                    ),
                }
                expected_history = digest(messages)
            else:
                if (
                    len(messages) + 2 > MAX_TURNS
                    or sum(len(item["content"]) for item in messages)
                    + len(verdict["feedback"]) + 1 > MAX_HISTORY
                ):
                    raise err(422, "Conversation limit reached. Start a new conversation.")
                expected_history = digest(
                    [*messages, {"role": "assistant", "content": verdict["feedback"]}]
                )
            # Final job creation and conversation update are atomic. Initial insert
            # also fences a globally colliding ID or simultaneous first requests.
            if current is None:
                changed = await row(
                    c,
                    """INSERT INTO workbench.prompt_check_conversations
                    (id,workspace_id,actor_nt,model_name,locale,last_request_id,request_ids,input_sha,history_sha,response,expires_at)
                    VALUES (:id,:w,:actor,:name,:locale,:rid,ARRAY[CAST(:rid AS uuid)],:fingerprint,:history,CAST(:response AS jsonb),
                            clock_timestamp()+interval '24 hours')
                    ON CONFLICT DO NOTHING RETURNING id""",
                    id=conversation_id, w=scope.workspace_id, actor=scope.actor, name=suffix,
                    locale=locale, rid=request_id, fingerprint=fingerprint,
                    history=expected_history, response=jsonstr(verdict),
                )
            else:
                # Lock/read above under workspace name lock already fenced previous revision.
                changed = await row(
                    c,
                    """UPDATE workbench.prompt_check_conversations
                    SET last_request_id=:rid,request_ids=array_append(request_ids,CAST(:rid AS uuid)),input_sha=:fingerprint,history_sha=:history,
                        response=CAST(:response AS jsonb),expires_at=clock_timestamp()+interval '24 hours'
                    WHERE id=:id AND last_request_id=:previous RETURNING id""",
                    id=conversation_id, previous=current["last_request_id"], rid=request_id,
                    fingerprint=fingerprint, history=expected_history, response=jsonstr(verdict),
                )
            if changed is None:
                raise err(409, "Conversation or request ID already exists.")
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
        supplied_options = options is not None
        options = {} if options is None else options
        if locale is not None and (not isinstance(locale, str) or locale not in LOCALES):
            raise err(422, "Invalid generation locale.")
        if (
            not isinstance(options, dict)
            or set(options) - {"format"}
            or not isinstance(options.get("format", "glb"), str)
            or options.get("format", "glb") not in {"glb", "urdf"}
        ):
            raise err(422, "Invalid generation options.")
        fmt = "zip" if options.get("format") == "urdf" else "glb"
        payload = {"prompt": prompt.strip(), "options": options}
        fingerprint = digest({"name": suffix, "sourceType": "text", **payload})
        if self.prompt_check_required:
            # Legacy options only identify an exactly matching previously accepted job.
            # New requests always use fixed URDF and no options field.
            old_fingerprint = fingerprint
            payload = {"prompt": prompt.strip(), "options": {"format": "urdf"}}
            fingerprint = digest({"name": suffix, "sourceType": "text", **payload})
            fmt = "zip"
            replay_fingerprints = (
                {old_fingerprint} if supplied_options else {fingerprint, old_fingerprint}
            )
        else:
            replay_fingerprints = {fingerprint}

        # Replay and name admission belong to the same short transaction and
        # workspace lock; otherwise an exact concurrent request can commit
        # between the receipt miss and duplicate-name check. Keep name ->
        # source-protocol lock order consistent with the final enqueue.
        # Release both before the external prompt quality check below.
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            await lock_names(c, scope.workspace_id)
            replay = await self.text_create_replay(c, scope, request_id, replay_fingerprints)
            if replay is not None:
                return replay
            if self.prompt_check_required:
                # Only an exact historical acceptance may be replayed by the old
                # request shape. No new raw-prompt job can bypass the interview.
                raise err(422, "Use the multi-turn description confirmation request.")
            if not self.text_enabled:
                raise err(503, "Text generation is temporarily unavailable.")
            cfg = await self.lock_source_protocol(c, "text")
            self.check_source_protocol(cfg, "text", new=True)
            await assert_name_available(c, scope.workspace_id, "SINGLE-" + suffix)

        jid = uuid4()
        async with self.db.transaction() as c:
            await self.check_scope(c, scope, write=True)
            # Serializing this short transaction also resolves racing positive/negative checks.
            await lock_names(c, scope.workspace_id)
            cfg = await self.lock_source_protocol(c, "text")
            replay = await self.text_create_replay(c, scope, request_id, replay_fingerprints)
            if replay is not None:
                return replay
            self.check_source_protocol(cfg, "text", new=True)
            await assert_name_available(c, scope.workspace_id, "SINGLE-" + suffix)
            r = await row(
                c,
                """INSERT INTO workbench.generation_jobs(id,workspace_id,created_by,request_id,request_fingerprint,
            source_type,name,input_payload,input_state) SELECT :id,:w,:actor,:rid,:fingerprint,'text',:name,CAST(:payload AS jsonb),'ready' WHERE :admission_open
            ON CONFLICT(workspace_id,created_by,request_id) DO NOTHING RETURNING id,created_at""",
                id=jid,
                w=scope.workspace_id,
                actor=scope.actor,
                rid=request_id,
                fingerprint=fingerprint,
                name="SINGLE-" + suffix,
                payload=jsonstr(payload),
                admission_open=cfg["admission_open"],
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
            """SELECT j.source_type,j.request_fingerprint,e.accepted_snapshot
            FROM workbench.generation_jobs j LEFT JOIN workbench.job_execute_log e
              ON e.job_id=j.id AND e.attempt_no=1
            WHERE j.workspace_id=:w AND j.created_by=:actor AND j.request_id=:rid""",
            w=scope.workspace_id,
            actor=scope.actor,
            rid=request_id,
        )
        if exists is None:
            return None
        if exists["source_type"] != "text" or exists["request_fingerprint"] not in fingerprints:
            raise err(409, "Request ID is already associated with different input.")
        if exists["accepted_snapshot"] is None:
            raise err(503, "Generation receipt is temporarily unavailable.")
        return exists["accepted_snapshot"]

    async def get_view(self, conn, scope, jid):
        v = await row(conn, _VIEW + " AND j.id=:id", workspace=scope.workspace_id, id=jid)
        if not v:
            raise err(404, "Job not found.")
        return v

    async def list_jobs(self, scope, page, page_size, keyword, source_type, phase):
        where = ""
        params = {"workspace": scope.workspace_id}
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
        items = [make_summary(x) for x in records]
        for item in items:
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
        result = make_summary(v, True)
        if not scope.can_edit or (result["sourceType"] == "text" and not self.text_enabled):
            result["canRetry"] = False
        return result

    async def retry(self, scope, jid, rid, expected, reauthorize=None):
        fingerprint = digest({"jobId": str(jid), "expectedAttemptNo": expected})
        # Check exact replay before external work.
        async with self.db.transaction() as c:
            candidate = await row(
                c,
                "SELECT source_type FROM workbench.generation_jobs WHERE id=:id AND workspace_id=:w",
                id=jid,
                w=scope.workspace_id,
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
                "SELECT * FROM workbench.generation_jobs WHERE id=:id AND workspace_id=:w",
                id=jid,
                w=scope.workspace_id,
            )
            if not job:
                raise err(404, "Job not found.")
            if job["source_type"] == "text" and not self.text_enabled:
                raise err(503, "Text generation is temporarily unavailable.")
            if ("text" if job["source_type"] == "text" else "image_video") != source_scope:
                raise err(409, "Generation source changed.")
            self.check_source_protocol(protocol, source_scope, new=True)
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
            await lock_names(c, scope.workspace_id)
            protocol = await self.lock_source_protocol(c, source_scope)
            # Scope-wide request lock serializes different jobs using same retry ID.
            await run(
                c,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                key=f"retry:{scope.workspace_id}:{scope.actor}:{rid}",
            )
            replay = await self.retry_snapshot(c, scope, rid, jid, fingerprint)
            if replay:
                return replay
            latest = await row(
                c,
                "SELECT * FROM workbench.generation_jobs WHERE id=:id AND workspace_id=:w FOR UPDATE",
                id=jid,
                w=scope.workspace_id,
            )
            if latest is None:
                raise err(404, "Job not found.")
            if ("text" if latest["source_type"] == "text" else "image_video") != source_scope:
                raise err(409, "Generation source changed.")
            self.check_source_protocol(protocol, source_scope, new=True)
            v = await self.get_view(c, scope, jid)
            if v["attempt_no"] != expected or v["phase"] != "failed":
                raise err(409, "Generation attempt changed or is not retryable.")
            if not v["can_retry"] or latest["input_payload"] != payload:
                raise err(410, "Generation input expired.")
            if await row(
                c,
                "SELECT id FROM workbench.job_execute_log WHERE job_id=:jid AND requested_by=:actor AND request_id=:rid",
                jid=jid,
                actor=scope.actor,
                rid=rid,
            ):
                raise err(409, "Use a new request ID for retry.")
            await assert_name_available(c, scope.workspace_id, latest["name"], skip_job=jid)
            if expected >= 2147483647:
                raise err(409, "Attempt limit reached.")
            fmt = (
                "zip"
                if latest["source_type"] == "text"
                and payload.get("options", {}).get("format") == "urdf"
                else "glb"
            )
            await run(
                c,
                "UPDATE workbench.generation_jobs SET updated_at=clock_timestamp(),input_expires_at=NULL WHERE id=:id",
                id=jid,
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
            """SELECT job_id,request_fingerprint,accepted_snapshot FROM workbench.job_execute_log
          WHERE workspace_id=:w AND requested_by=:actor AND request_id=:rid AND attempt_no>1""",
            w=scope.workspace_id,
            actor=scope.actor,
            rid=rid,
        )
        if existing:
            if existing["job_id"] != jid or existing["request_fingerprint"] != fingerprint:
                raise err(409, "Request ID is already associated with different input.")
            return existing["accepted_snapshot"]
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
                key=f"workshop-name:{scope.workspace_id}",
            )
            await run(
                c,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,0))",
                key=f"decide:{scope.workspace_id}:{scope.actor}:{rid}",
            )
            replay = await row(
                c,
                """SELECT id,state,decision_name,decision_fingerprint,attempt_id FROM workbench.assets WHERE
              workspace_id=:w AND decided_by=:actor AND decision_request_id=:rid""",
                w=scope.workspace_id,
                actor=scope.actor,
                rid=rid,
            )
            if replay:
                if replay["decision_fingerprint"] != fingerprint:
                    raise err(409, "Request ID is already associated with different input.")
                return {
                    "assetId": str(replay["id"]),
                    "state": replay["state"],
                    "name": replay["decision_name"],
                }
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id AND workspace_id=:w FOR UPDATE",
                id=jid,
                w=scope.workspace_id,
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
                await assert_name_available(c, scope.workspace_id, final, skip=a["id"])
            await run(
                c,
                """UPDATE workbench.assets SET state=:state,name=:name,decided_by=:actor,decided_at=clock_timestamp(),
             decision_request_id=:rid,decision_fingerprint=:fingerprint,decision_name=:name,updated_at=clock_timestamp() WHERE id=:id""",
                state=state,
                name=final,
                actor=scope.actor,
                rid=rid,
                fingerprint=fingerprint,
                id=a["id"],
            )
            return {"assetId": str(a["id"]), "state": state, "name": final}

    async def preview(self, scope, jid, attempt, view, reauthorize=None):
        async with self.db.transaction() as c:
            await self.check_scope(c, scope)
            v = await self.get_view(c, scope, jid)
            if v["attempt_no"] != attempt or v["phase"] not in {"pending_review", "saved"}:
                raise err(409, "Preview not ready or attempt changed.")
            if v["deleted_at"] is not None:
                raise err(404, "Preview not found.")
            manifest = v["file_manifest"]
            revision = v["revision"]
            bucket = v["bucket"]
            if view not in available_views(manifest, v["preview_keys"]):
                raise err(404, "Preview view not available.")
            obj = manifest[view]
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
            or hashlib.sha256(stored.data).hexdigest() != obj["sha256"]
            or stored.etag != obj["etag"]
        ):
            raise err(503, "Preview integrity could not be verified.")
        try:
            await asyncio.to_thread(
                validate_provider_preview,
                stored.data,
                require_visible=len(v["preview_keys"]) == len(PREVIEW_VIEWS),
            )
        except ValueError:
            raise err(502, "Stored preview is invalid.") from None
        if reauthorize is not None:
            scope = await verified_same(scope, reauthorize)
        async with self.db.transaction() as c:
            await self.check_scope(c, scope)
            latest = await self.get_view(c, scope, jid)
            if latest["deleted_at"] is not None:
                raise err(404, "Preview not found.")
            if (
                latest["asset_id"] != aid
                or latest["revision"] != revision
                or latest["file_manifest"] != manifest
                or latest["phase"] not in {"pending_review", "saved"}
            ):
                raise err(409, "Preview changed; refresh the result.")
        return stored.data

    async def expire_uploads(self):
        async with self.db.transaction() as c:
            return (
                await run(
                    c,
                    """UPDATE workbench.generation_jobs SET input_state='upload_failed',upload_owner=NULL,upload_lease_until=NULL,
             upload_error_code='UPLOAD_INTERRUPTED',upload_error_message='Upload was interrupted.',updated_at=clock_timestamp()
             WHERE input_state='uploading' AND upload_lease_until<=clock_timestamp()""",
                )
            ).rowcount

    async def cleanup_input(self):
        """Reclaim one terminal visual input; job lock excludes retry across external delete."""
        async with self.db.transaction() as c:
            item = await row(
                c,
                """SELECT j.id,j.input_payload FROM workbench.generation_jobs j
              WHERE j.source_type IN ('image','video') AND j.input_state IN ('ready','deleting')
              AND j.input_expires_at IS NOT NULL AND j.input_expires_at<=clock_timestamp()
              AND NOT EXISTS(SELECT 1 FROM workbench.job_execute_log e WHERE e.job_id=j.id AND e.finished_at IS NULL)
              AND EXISTS(SELECT 1 FROM workbench.job_execute_log e WHERE e.job_id=j.id)
              ORDER BY j.input_expires_at,j.id FOR UPDATE OF j SKIP LOCKED LIMIT 1""",
            )
            if not item:
                return False
            await run(
                c,
                "UPDATE workbench.generation_jobs SET input_state='deleting',input_expires_at=clock_timestamp()+interval '1 minute' WHERE id=:id",
                id=item["id"],
            )
        payload = item["input_payload"]
        try:
            for key in ("mediaKey", "selectionKey"):
                try:
                    await self.storage.delete(payload["bucket"], payload[key])
                except FileNotFoundError:
                    pass
        except (OSError, ValueError):
            # A deletion may have completed despite network interruption. Resume idempotently.
            return False
        async with self.db.transaction() as c:
            await run(
                c,
                """UPDATE workbench.generation_jobs SET input_state='deleted',input_expires_at=NULL
              WHERE id=:id AND input_state='deleting' AND input_payload=CAST(:payload AS jsonb)""",
                id=item["id"],
                payload=jsonstr(payload),
            )
        return True

    async def collect_orphan_garbage(self, *, limit=4, grace_seconds=3600):
        """Bounded inventory restricted to one known job; old owner fences can never be reused."""
        import re
        from datetime import datetime, timedelta, timezone

        cutoff = datetime.now(timezone.utc) - timedelta(seconds=grace_seconds)
        cursor = getattr(self, "_job_gc_cursor", None)
        async with self.db.transaction() as c:
            extra = " AND j.id>:cursor" if cursor else ""
            args = {"cursor": cursor} if cursor else {}
            job = await row(
                c,
                """SELECT j.id,j.created_at,w.official_team_id FROM workbench.generation_jobs j
              JOIN workbench.team_workspaces w ON w.id=j.workspace_id WHERE j.source_type IN ('image','video')"""
                + extra
                + " ORDER BY j.id LIMIT 1",
                **args,
            )
        if job is None:
            self._job_gc_cursor = None
            return 0
        self._job_gc_cursor = job["id"]
        base = f"{prefix(job['official_team_id'], job['created_at'])}/jobs/{job['id']}/input"
        bucket = self.storage.bucket
        try:
            listed = await self.storage.list_job_input(bucket, base)
        except (OSError, ValueError):
            return 0
        if not isinstance(listed, list) or len(listed) > 128:
            return 0
        removed = 0
        attempted = 0
        for obj in listed:
            if attempted >= limit:
                break
            if not isinstance(obj, dict) or set(obj) != {"key", "lastModified"}:
                continue
            key, modified = obj["key"], obj["lastModified"]
            if (
                not isinstance(key, str)
                or not key.startswith(base + "/")
                or not isinstance(modified, datetime)
                or modified.tzinfo is None
                or modified.utcoffset() is None
                or modified >= cutoff
            ):
                continue
            rel = key[len(base) + 1 :]
            hit = re.fullmatch(
                r"([1-9][0-9]{0,18})-([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})/(source\.(?:png|jpg|mp4|webm)|selection\.json)",
                rel,
            )
            if not hit:
                continue
            fence, owner = int(hit[1]), UUID(hit[2])
            async with self.db.transaction() as c:
                latest = await row(
                    c,
                    "SELECT * FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                    id=job["id"],
                )
                if not latest:
                    continue
                payload = latest["input_payload"]
                if (
                    key in {payload.get("mediaKey"), payload.get("selectionKey")}
                    or fence > latest["upload_fence"]
                ):
                    continue
                # A currently reserved owner, even one whose lease expired, remains protected until
                # expiry/reclaim has fenced it out. A lower fence or cleared owner can never return.
                if latest["upload_owner"] == owner and latest["upload_fence"] == fence:
                    continue
                if fence == latest["upload_fence"] and latest["input_state"] == "uploading":
                    continue
            attempted += 1
            try:
                await self.storage.delete(bucket, key)
            except FileNotFoundError:
                pass
            except (ValueError, OSError):
                continue
            removed += 1
        return removed

    async def collect_failed_delivery_garbage(self, *, grace_seconds=3600):
        """Only authoritative provider FAILED + unreviewed discarded staging asset, exact allocated files."""
        cursor = getattr(self, "_failed_gc_cursor", None)
        async with self.db.transaction() as c:
            extra = " AND a.id>:cursor" if cursor else ""
            args = {"cursor": cursor} if cursor else {}
            candidate = await row(
                c,
                """SELECT a.id,a.bucket,a.model_key,a.preview_keys,e.job_id
              FROM workbench.assets a JOIN workbench.job_execute_log e ON e.id=a.attempt_id
              WHERE a.source='ai' AND a.state='discarded' AND a.file_manifest IS NULL AND a.decided_at IS NULL
              AND e.state='failed' AND (e.provider_state='failed' OR e.provider_state='succeeded' AND e.error_code='DELIVERY_INVALID')
              AND e.finished_at<=clock_timestamp()-make_interval(secs=>:grace)"""
                + extra
                + " ORDER BY a.id LIMIT 1",
                grace=grace_seconds,
                **args,
            )
            if candidate is None:
                self._failed_gc_cursor = None
                return False
            self._failed_gc_cursor = candidate["id"]
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=candidate["job_id"],
            )
            valid = await row(
                c,
                """SELECT a.bucket,a.model_key,a.preview_keys FROM workbench.assets a
             JOIN workbench.job_execute_log e ON e.id=a.attempt_id WHERE a.id=:id
             AND a.state='discarded' AND a.file_manifest IS NULL AND a.decided_at IS NULL
             AND e.state='failed' AND (e.provider_state='failed' OR e.provider_state='succeeded' AND e.error_code='DELIVERY_INVALID') AND e.finished_at<=clock_timestamp()-make_interval(secs=>:grace)
             FOR UPDATE OF e,a""",
                id=candidate["id"],
                grace=grace_seconds,
            )
            if valid is None:
                return False
        # Provider's confirmed failed terminal proves no more writes; this asset was never reviewable.
        # All keys are preallocated under this specific discarded asset; never use upstream-returned keys.
        keys = [valid["model_key"], *valid["preview_keys"].values()]
        if (
            set(valid["preview_keys"]) not in (set(ORTHOGONAL_VIEWS), set(PREVIEW_VIEWS))
            or len(set(keys)) != len(keys)
            or any(f"/assets/{candidate['id']}/" not in k for k in keys)
        ):
            return False
        for key in keys:
            try:
                await self.storage.delete(valid["bucket"], key)
            except FileNotFoundError:
                pass
            except (ValueError, OSError):
                return False
        return True

    async def collect_terminal_receipt_garbage(self, *, grace_seconds=30 * 86400):
        """Terminal receipts are kept independently of artifact deletion; never touch unresolved rows."""
        if grace_seconds < 30 * 86400:
            raise ValueError("Terminal receipt retention cannot be less than 30 days.")
        cursor = getattr(self, "_receipt_gc_cursor", None)
        async with self.db.transaction() as c:
            candidate = await row(
                c,
                """SELECT e.id,e.job_id,e.receipt_key,a.bucket FROM workbench.job_execute_log e
               JOIN workbench.assets a ON a.attempt_id=e.id
               WHERE e.receipt_key IS NOT NULL AND e.finished_at IS NOT NULL AND e.released_at IS NOT NULL
               AND e.provider_state IN ('succeeded','failed') AND NOT (e.callback_state ? 'receiptGcAt') AND e.finished_at<=clock_timestamp()-make_interval(secs=>:grace)
               AND (CAST(:cursor AS uuid) IS NULL OR e.id>:cursor)
               ORDER BY e.id LIMIT 1""",
                grace=grace_seconds,
                cursor=cursor,
            )
        if candidate is None:
            self._receipt_gc_cursor = None
            return False
        self._receipt_gc_cursor = candidate["id"]
        if not candidate["receipt_key"].endswith(
            f"/jobs/{candidate['job_id']}/attempts/{candidate['id']}/receipt.json"
        ):
            return False
        try:
            await self.storage.delete(candidate["bucket"], candidate["receipt_key"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return False
        async with self.db.transaction() as c:
            await run(
                c,
                """UPDATE workbench.job_execute_log SET callback_state=callback_state ||
                jsonb_build_object('receiptGcAt',clock_timestamp()) WHERE id=:id AND receipt_key=:key
                AND finished_at IS NOT NULL AND released_at IS NOT NULL AND NOT(callback_state ? 'receiptGcAt')""",
                id=candidate["id"],
                key=candidate["receipt_key"],
            )
        return True
