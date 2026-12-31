"""Private V2.4 execution authority. No upstream status query."""

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from .access_policy import global_read_only
from .generation_input import digest
from .generation_service import jsonstr, reschedule_late_timeout_cleanup, row, run
from .image_cad_timeout import as_time, attempt_timing, close_at, delivery_timing
from .internal_auth import matches_key, validate_key
from .runtime_policy import read_generation_timeouts

PATH = "/api/workbench/v1/internal/job-callback"
IDS = {"requestId", "dispatchId", "executionId"}
EVENTS = {"claim", "running", "delivering", "succeeded", "failed"}
TERMINAL = {"succeeded", "failed"}
LOG = logging.getLogger(__name__)


SOURCE_SCOPES = frozenset({"image_video", "text"})


class CallbackKeys:
    """Authenticate the internal trust domain and constrain callback source labels."""

    def __init__(self, key, *, sources=("image_video", "text"), mode=None):
        self.key = validate_key(key, name="WORKSHOP_INTERNAL_API_KEY", mode=mode)
        self.sources = frozenset(sources)
        if not self.sources or not self.sources <= SOURCE_SCOPES:
            raise ValueError("Invalid callback source configuration.")

    def resolve(self, _scope, headers):
        # Dedicated provider endpoint: browser credentials cannot be substituted.
        if any(
            headers.getlist(h)
            for h in (
                "authorization",
                "cookie",
                "origin",
                "sec-fetch-site",
                "x-workspace-id",
                "x-expected-workspace-id",
                "x-workshop-callback-source",
            )
        ):
            return None
        sources = headers.getlist("x-provider-source")
        if len(sources) != 1:
            return None
        source = sources[0]
        return source if source in self.sources and matches_key(headers, self.key) else None

    def allows(self, scope, headers):
        return self.resolve(scope, headers) is not None


def invalid():
    raise HTTPException(422, "Invalid callback payload.")


def conflict():
    raise HTTPException(409, "Execution is no longer authorized.")


def public_error_message(message):
    if not isinstance(message, str):
        return None
    # Keep the exact diagnostic in the private idempotent receipt; don't
    # display stack-trace lines or control characters in the public summary.
    for line in message.splitlines():
        clean = "".join(ch if ch.isprintable() else " " for ch in line).strip()
        if clean:
            return clean[:512]
    return "Generation failed. Please retry or contact support."


def callback_fingerprint(data):
    """Canonical order independent of item arrival order, even semantic duplicate keys."""
    if data.get("event") == "succeeded":
        data = {**data, "files": sorted(data["files"], key=lambda v: (v["key"], digest(v)))}
    return digest(data)


def validate_event(data, source_scope="image_video"):
    if not isinstance(source_scope, str) or source_scope not in SOURCE_SCOPES:
        invalid()
    model_mimes = (
        ("model/gltf-binary", "application/zip")
        if source_scope == "text"
        else ("model/gltf-binary",)
    )
    if (
        type(data) is not dict
        or not isinstance(data.get("event"), str)
        or data.get("event") not in EVENTS
    ):
        invalid()
    event = data["event"]
    for field in IDS:
        try:
            value = UUID(data[field])
            if str(value) != data[field] or value.version != 4:
                invalid()
        except (KeyError, ValueError, TypeError, AttributeError):
            invalid()
    required = IDS | {"event"}
    if event == "claim":
        required |= {"requestSha256"}
        if not isinstance(data.get("requestSha256"), str) or not re.fullmatch(
            "[a-f0-9]{64}", data["requestSha256"]
        ):
            invalid()
    elif event == "running" and "progress" in data:
        required |= {"progress"}
        p = data["progress"]
        if type(p) not in (int, float) or not 0 <= p <= 1 or not math.isfinite(p):
            invalid()
    elif event == "succeeded":
        required |= {"files"}
        if not isinstance(data.get("files"), list) or len(data["files"]) != 8:
            invalid()
        seen = set()
        model_count = 0
        for item in data["files"]:
            if (
                type(item) is not dict
                or set(item) != {"key", "bytes", "sha256", "contentType"}
                or not isinstance(item["key"], str)
                or not 1 <= len(item["key"]) <= 1024
                or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*", item["key"]
                )
                or type(item["bytes"]) is not int
                or not 1 <= item["bytes"] <= 32 * 1024**2
                or not isinstance(item["sha256"], str)
                or not re.fullmatch("[a-f0-9]{64}", item["sha256"])
                or item["contentType"] not in (*model_mimes, "image/png")
            ):
                invalid()
            if item["contentType"] == "image/png" and item["bytes"] > 8 * 1024**2:
                invalid()
            model_count += item["contentType"] in model_mimes
            token = digest(item)
            if token in seen:
                invalid()
            seen.add(token)
        if model_count != 1:
            invalid()
    elif event == "failed":
        required |= {"errorCode", "errorMessage"}
        if (
            not isinstance(data.get("errorCode"), str)
            or not re.fullmatch("[A-Z][A-Z0-9_]{0,63}", data["errorCode"])
            or not isinstance(data.get("errorMessage"), str)
            or not data["errorMessage"]
            # PostgreSQL jsonb/canonical UTF-8 cannot represent NUL or
            # unpaired surrogates. Other multiline/long diagnostic text
            # does not invalidate the terminal failed signal.
            or any(ch == "\0" or 0xD800 <= ord(ch) <= 0xDFFF for ch in data["errorMessage"])
        ):
            invalid()
    if set(data) != required:
        invalid()
    return event


async def apply_callback(db, data, *, source_scope, manual_audit=None,
                         receipt_written_at=None, worker_fence=None):
    event = validate_event(data, source_scope)
    ids = {k: data[k] for k in IDS}
    request_id, dispatch_id, execution_id = (
        UUID(data[k]) for k in ("requestId", "dispatchId", "executionId")
    )
    fingerprint = callback_fingerprint(data)
    async with db.transaction() as c:
        # Follow the same policy / quota / job lock order as worker admission.
        site_frozen = await global_read_only(c, lock=True) if event == "claim" else False
        await row(
            c, "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE"
        )
        cfg = await row(
            c,
            "SELECT * FROM workbench.job_runtime_config WHERE scope=:source FOR UPDATE",
            source=source_scope,
        )
        if not cfg:
            conflict()
        job = await row(
            c,
            """SELECT j.id,j.team_id FROM workbench.generation_jobs j JOIN workbench.job_execute_log e ON e.job_id=j.id
             WHERE e.id=:id AND (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:source FOR UPDATE OF j""",
            id=request_id,
            source=source_scope,
        )
        if not job:
            conflict()
        latest = await row(
            c,
            """SELECT e.* FROM workbench.job_execute_log e
             JOIN workbench.assets a ON a.attempt_id=e.id WHERE e.job_id=:job ORDER BY e.attempt_no DESC LIMIT 1 FOR UPDATE OF e""",
            job=job["id"],
        )
        if (
            not latest
            or latest["id"] != request_id
            or latest["dispatch_id"] != dispatch_id
            or not latest["reserved_output_keys"]
        ):
            conflict()
        ledger = dict(latest["callback_receipt"])
        # Platform timeout is an irreversible revocation, not a fake provider
        # event. Late callback/claim must not revive even the same attempt.
        if ledger.get("platformTimeout"):
            conflict()
        if manual_audit is not None:
            if event != "failed" or latest["execution_id"] != execution_id:
                conflict()
            if "manualResolution" in ledger and ledger["manualResolution"] != manual_audit:
                conflict()
        prev = next(
            (
                event
                for event in ("succeeded", "failed", "delivering", "running")
                if ledger.get(event, {}).get("ack", {}).get("applied")
            ),
            "accepted" if latest["execution_id"] else None,
        )
        owner = latest["execution_id"]
        if event == "claim":
            if (
                latest["execute_fingerprint"] != data["requestSha256"]
                or latest["released_at"] is not None
                or latest["state"] in TERMINAL
            ):
                conflict()
            ack = {**ids, "granted": True, "state": "accepted"}
            if owner is not None:
                if (
                    owner != execution_id
                    or ledger.get("claim", {}).get("digest") != fingerprint
                ):
                    conflict()
                replay_now = (await row(c, "SELECT clock_timestamp() AS now"))["now"]
                if replay_now >= close_at(attempt_timing(latest, source_scope)):
                    conflict()
                return ack
            now = (await row(c, "SELECT clock_timestamp() AS now"))["now"]
            if (
                latest["dispatch_deadline"] <= now
                or latest["execute_fingerprint"] is None
                or ledger.get("sentDispatchId") != str(dispatch_id)
                or latest["state"] not in {"dispatching"}
            ):
                conflict()
            # A reservation is not yet permission to start provider work.
            # Recheck the current workspace/role in the same transaction as
            # the first grant; already-granted retransmissions remain valid.
            workspace = await row(c, """SELECT read_only, members FROM workbench.team_workspaces
                WHERE team_id=:team FOR SHARE""", team=job["team_id"])
            admin = await row(c, """SELECT nt FROM workbench.user_roles
                WHERE nt=lower(:actor) AND role='admin' AND priority IN (0,1) FOR SHARE""",
                actor=latest["created_by"])
            member = workspace is not None and any(
                item["nt"].lower() == latest["created_by"].lower() for item in workspace["members"]
            )
            if not workspace or (not admin and (site_frozen or workspace["read_only"] or not member)):
                conflict()
            if await row(
                c,
                "SELECT id FROM workbench.job_execute_log WHERE execution_id=:owner",
                owner=execution_id,
            ):
                conflict()
            # An unclaimed request is a new execution. Existing replays
            # already returned above; mutable policy cannot change their timing.
            policy = await read_generation_timeouts(c, source_scope, lock=True)
            ledger["claim"] = {"digest": fingerprint, "ack": ack}
            timing = attempt_timing(
                {**latest, "claimed_at": now, "callback_receipt": ledger},
                source_scope, policy=policy,
            )
            ledger["timing"] = timing
            await run(
                c,
                """UPDATE workbench.job_execute_log SET execution_id=:owner,claimed_at=:now,
              
              state='running',due_at=:due,lease_token=NULL,lease_until=NULL,
              callback_receipt=CAST(:ledger AS jsonb),busy_since=NULL,last_busy_at=NULL,updated_at=clock_timestamp(),updated_by='worker'
              WHERE id=:id""",
                owner=execution_id,
                now=now,
                due=as_time(timing["deadlineAt"]),
                ledger=jsonstr(ledger),
                id=request_id,
            )
            await run(
                c,
                "UPDATE workbench.job_runtime_config SET cooldown_until=NULL WHERE scope=:source",
                source=source_scope,
            )
            return ack
        if owner != execution_id:
            conflict()
        prior = ledger.get(event)
        if prior is not None and prior["digest"] == fingerprint:
            return prior["ack"]
        if prior is not None:
            conflict()
        if prev in TERMINAL and event in TERMINAL:
            conflict()
        now = (await row(c, "SELECT clock_timestamp() AS now"))["now"]
        timing = attempt_timing(latest, source_scope)
        # Ordinary direct callbacks cannot win a race only because the worker
        # has not yet persisted the timeout. A trusted final GET may recover
        # a terminal receipt written before close; never trust client time.
        if receipt_written_at is not None:
            if (event not in TERMINAL or not isinstance(receipt_written_at, datetime)
                    or receipt_written_at.tzinfo is None
                    or receipt_written_at > close_at(timing)):
                conflict()
            if worker_fence is not None and (
                    latest["lease_token"] != worker_fence or latest["lease_until"] is None
                    or latest["lease_until"] <= now):
                conflict()
        elif manual_audit is None and now >= close_at(timing):
            conflict()
        applied = prev not in TERMINAL and not (prev == "delivering" and event == "running")
        state = event if applied else prev
        ack = {**ids, "event": event, "applied": applied, "state": state}
        ledger[event] = {"digest": fingerprint, "ack": ack}
        if event in TERMINAL:
            ledger[event]["payload"] = data
        if manual_audit is not None:
            ledger["manualResolution"] = manual_audit
        if not applied:
            await run(
                c,
                "UPDATE workbench.job_execute_log SET callback_receipt=CAST(:ledger AS jsonb) WHERE id=:id",
                ledger=jsonstr(ledger),
                id=request_id,
            )
            return ack
        due = latest["due_at"]
        if event == "delivering":
            timing = delivery_timing(timing, now)
            due = min(due, close_at(timing) if timing.get("reconcileChecked") else as_time(timing["deadlineAt"]))
        if event == "succeeded":
            timing["verifyDeadlineAt"] = (now + timedelta(seconds=timing["deliverySeconds"])).isoformat()
            due = now
        ledger["timing"] = timing
        release = event in {"delivering", "succeeded", "failed"}
        next_state = (
            "verifying"
            if event == "succeeded"
            else "failed"
            if event == "failed"
            else "running"
        )
        await run(
            c,
            """UPDATE workbench.job_execute_log SET state=:state,
          released_at=CASE WHEN :release THEN coalesce(released_at,clock_timestamp()) ELSE released_at END,
          due_at=CASE WHEN :failed THEN NULL ELSE CAST(:due AS timestamptz) END,
          lease_token=NULL,lease_until=NULL,callback_receipt=CAST(:ledger AS jsonb),
          error_code=:code,error_message=:message,
          updated_at=clock_timestamp(),updated_by='worker' WHERE id=:id""",
            state=next_state,
            release=release,
            due=due,
            ledger=jsonstr(ledger),
            code=data.get("errorCode"),
            message=public_error_message(data.get("errorMessage")),
            failed=event == "failed",
            id=request_id,
        )
        if event == "failed":
            await run(
                c,
                "UPDATE workbench.assets SET state='discarded',updated_at=clock_timestamp(),updated_by='worker' WHERE attempt_id=:id AND state='staging'",
                id=request_id,
            )
        return ack


async def cleanup_late_timeout(db, storage, data, source_scope):
    """Durable fallback is registered before any best-effort immediate delete."""
    from .platform.garbage import _eligible, _finish_key

    op = await reschedule_late_timeout_cleanup(db,data,source_scope)
    if not op or op["bucket"] != storage.bucket:
        return
    try:
        async with asyncio.timeout(5):
            for key in op["cleanup_keys"]:
                if await _eligible(db,op,key):
                    await storage.delete(op["bucket"],key)
                    await _finish_key(db,op,key)
    except (OSError, TimeoutError):
        LOG.warning("generation_late_cleanup_deferred request_id=%s",data["requestId"])


def create_callback_router(service):
    router = APIRouter()

    @router.post(PATH)
    async def callback(request: Request):
        source_scope = getattr(request.state, "v24_callback_source", None)
        if source_scope not in SOURCE_SCOPES:
            raise HTTPException(403, "Private callback access required.")
        data = await request.json()
        try:
            result = await apply_callback(service.db, data, source_scope=source_scope)
        except HTTPException as exc:
            if exc.status_code == 409:
                # The callback transaction has rolled back. Record only the
                # exact revoked attempt's reserved keys in a new transaction.
                try:
                    await cleanup_late_timeout(service.db,service.storage,data,source_scope)
                except Exception:
                    # Best effort only; retain the original conflict and the
                    # daily recovery path even if object storage/PG is down.
                    LOG.warning("generation_late_cleanup_deferred")
            LOG.warning(
                "generation_callback_rejected source=%s code=%s", source_scope, exc.status_code
            )
            raise
        LOG.info(
            "generation_callback source=%s event=%s applied=%s",
            source_scope,
            data["event"],
            result.get("applied", result.get("granted")),
        )
        return {"code": 0, "message": "Success", "data": result}

    return router
