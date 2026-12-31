"""Callback transport and fenced recovery shared by Image/Video and Text generation."""

import asyncio
import logging
from datetime import timedelta
from uuid import UUID

from fastapi import HTTPException

from .generated_delivery import InvalidDelivery
from .generation_input import digest, strict_json
from .generation_service import job_policy, jsonstr, row, run, schedule_timeout_output_cleanup
from .image_cad_timeout import as_time, attempt_timing, close_at, verify_deadline
from .receipt_worker import (
    CallbackHTTPProvider,
    CallbackWorkerBase,
    ProviderRejected,
    ProviderUnavailable,
)
from .runtime_policy import read_generation_timeouts
from .v24_callback import TERMINAL, apply_callback, validate_event

LOG = logging.getLogger(__name__)


class Image2CADCallbackProvider(CallbackHTTPProvider):
    """Image/Video V2.4 execute callback transport."""


class Text2CADCallbackProvider(Image2CADCallbackProvider):
    module = "generation"

    async def execute(self, payload, source_type):
        if source_type != "text":
            raise ProviderUnavailable("Incorrect provider scope.")
        return await self._post("execute", payload)


class GenerationV24Worker(CallbackWorkerBase):
    def payload(self, claim):
        data = super().payload(claim)
        data["output"]["receiptKey"] = claim.values["receipt_key"]
        data["dispatchId"] = str(claim.values["dispatch_id"])
        return data

    async def mark_sent(self, claim, payload):
        fp = digest({k: v for k, v in payload.items() if k != "dispatchId"})
        async with self.db.transaction() as c:
            current = await row(
                c,
                """UPDATE workbench.job_execute_log SET 
                execute_fingerprint=:fp, callback_receipt=callback_receipt||jsonb_build_object('sentDispatchId',CAST(CAST(:dispatch AS uuid) AS text)) WHERE id=:id AND lease_token=:fence
                AND lease_until>clock_timestamp() AND dispatch_id=:dispatch AND dispatch_deadline>clock_timestamp()
                AND execution_id IS NULL AND callback_receipt->>'sentDispatchId' IS DISTINCT FROM CAST(CAST(:dispatch AS uuid) AS text)
                AND (execute_fingerprint IS NULL OR execute_fingerprint=:fp) RETURNING id""",
                fp=fp,
                id=claim.id,
                fence=claim.fence,
                dispatch=claim.values["dispatch_id"],
            )
            return current is not None

    async def defer_or_revoke(self, claim, busy=None, *, rejected=False):
        async with self.db.transaction() as c:
            await row(
                c,
                "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE",
            )
            await row(
                c,
                "SELECT * FROM workbench.job_runtime_config WHERE scope=:scope FOR UPDATE",
                scope=self.scope,
            )
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=claim.values["job_id"],
            )
            current = await row(
                c,
                """SELECT * FROM workbench.job_execute_log WHERE id=:id AND lease_token=:fence
             AND lease_until>clock_timestamp() AND state NOT IN ('succeeded','failed') FOR UPDATE""",
                id=claim.id,
                fence=claim.fence,
            )
            if not current:
                return
            now = (await row(c, "SELECT clock_timestamp() AS now"))["now"]
            # The policy only governs an ungranted dispatch. Granted expiry
            # must still settle even when a DBA configured invalid backoff.
            cfg = None
            invalid_policy = False
            if current["execution_id"] is None:
                try:
                    cfg = await job_policy(c, self.scope)
                    await read_generation_timeouts(c, self.scope)
                except HTTPException:
                    invalid_policy = True
            limit = cfg["max_dispatch_retries"] if cfg is not None else 0
            retries = current["dispatch_retry_count"]
            unsent = current["callback_receipt"].get("sentDispatchId") != str(current["dispatch_id"])
            revoke = current["execution_id"] is None and (
                busy is not None or rejected or current["dispatch_deadline"] <= now
                or ((invalid_policy or retries > limit) and unsent)
            )
            if revoke:
                # This transaction also locks the claim path. No execution was
                # authorized; delayed claim requests cannot start after failure.
                if rejected or invalid_policy or retries >= limit:
                    code = ("DISPATCH_REJECTED" if rejected else "DISPATCH_POLICY_INVALID"
                            if invalid_policy else "DISPATCH_RETRY_EXHAUSTED")
                    message = (
                        "Generation request was rejected. Please contact support or retry after correction."
                        if rejected else "Generation could not be started. Please retry later."
                    )
                    await run(
                        c,
                        """UPDATE workbench.job_execute_log SET state='failed',
                        error_code=:code,error_message=:message,
                        released_at=clock_timestamp(),lease_token=NULL,lease_until=NULL,due_at=NULL,
                        updated_at=clock_timestamp(),updated_by='worker' WHERE id=:id""",
                        id=claim.id,
                        code=code,
                        message=message,
                    )
                    await run(
                        c,
                        """UPDATE workbench.assets SET state='discarded',
                        updated_at=clock_timestamp(),updated_by='worker'
                        WHERE attempt_id=:id AND state='staging'""",
                        id=claim.id,
                    )
                    LOG.warning("generation_dispatch_terminal scope=%s request_id=%s retries=%s code=%s", self.scope, claim.id, retries, code)
                    return
                count = retries + 1
                # Linear formal dispatch retry: 30, 60, 90 seconds by default.
                # The provider may request a longer wait than the local delay.
                floor = min(cfg["busy_max_seconds"], cfg["busy_base_seconds"] * count)
                delay = max(busy or 0, floor)
                since = current["busy_since"] or now
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET state='queued',dispatch_id=NULL,dispatch_deadline=NULL,
                  admission_worker_id=NULL,admitted_at=NULL,released_at=NULL,
                  lease_token=NULL,lease_until=NULL,dispatch_retry_count=:count,
                  busy_since=:since,last_busy_at=:last,
                  due_at=clock_timestamp()+make_interval(secs=>:delay),updated_at=clock_timestamp(),updated_by='worker' WHERE id=:id""",
                    count=count,
                    since=since if busy is not None else current["busy_since"],
                    last=now if busy is not None else current["last_busy_at"],
                    delay=delay,
                    id=claim.id,
                )
                recent_grant = await row(
                    c,
                    """SELECT e.id FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                  WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
                  AND claimed_at>clock_timestamp()-make_interval(secs=>:window) LIMIT 1""",
                    window=cfg["busy_alert_seconds"],
                    scope=self.scope,
                )
                LOG.info(
                    "generation_dispatch_revoked outcome=%s",
                    "busy" if busy is not None else "ungranted_expired",
                )
                persisted_busy = await row(
                    c,
                    """SELECT count(DISTINCT e.job_id) AS n FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                   WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope AND state='queued' AND last_busy_at>clock_timestamp()-make_interval(secs=>:window)""",
                    window=cfg["busy_alert_seconds"],
                    scope=self.scope,
                )
                if (
                    busy is not None
                    and (now - since).total_seconds() >= cfg["busy_alert_seconds"]
                ):
                    LOG.warning("Generation provider persistently busy scope=%s", self.scope)
                if (
                    busy is not None
                    and not recent_grant
                    and persisted_busy["n"] >= 2
                    and (now - since).total_seconds() >= cfg["busy_alert_seconds"]
                ):
                    await run(
                        c,
                        """UPDATE workbench.job_runtime_config SET cooldown_until=clock_timestamp()+
                    make_interval(secs=>:seconds),updated_at=clock_timestamp(),updated_by='worker' WHERE scope=:scope""",
                        seconds=cfg["busy_cooldown_seconds"],
                        scope=self.scope,
                    )
            else:
                if current["execution_id"] is None and busy is None:
                    LOG.info("generation_dispatch_unconfirmed")
                ledger = dict(current["callback_receipt"])
                if current["execution_id"] is None:
                    due = max(now, current["dispatch_deadline"])
                else:
                    timing = attempt_timing(current, self.scope)
                    verifying = current["state"] == "verifying"
                    if verifying:
                        # Legacy rows without the new snapshot use original
                        # release time; do not extend their lifetime on retries.
                        verify_end = verify_deadline(timing, current["released_at"] or current["claimed_at"])
                        timing["verifyDeadlineAt"] = verify_end.isoformat()
                        cutoff = verify_end
                    else:
                        cutoff = close_at(timing)
                    if now >= cutoff:
                        code = "DELIVERY_TIMEOUT" if current["released_at"] is not None else "GENERATION_TIMEOUT"
                        ledger["timing"] = timing
                        ledger["platformTimeout"] = {"at": now.isoformat(), "errorCode": code}
                        await run(
                            c,
                            """UPDATE workbench.job_execute_log SET state='failed',error_code=:code,
                            error_message='Generation or delivery exceeded the allowed time. Please retry.',
                            released_at=coalesce(released_at,clock_timestamp()),due_at=NULL,
                            lease_token=NULL,lease_until=NULL,callback_receipt=CAST(:ledger AS jsonb),
                            updated_at=clock_timestamp(),updated_by='worker' WHERE id=:id""",
                            id=claim.id, code=code, ledger=jsonstr(ledger),
                        )
                        await run(c, """UPDATE workbench.assets SET state='discarded',
                            updated_at=clock_timestamp(),updated_by='worker'
                            WHERE attempt_id=:id AND state='staging'""", id=claim.id)
                        await schedule_timeout_output_cleanup(c,current)
                        LOG.warning("generation_platform_timeout scope=%s request_id=%s code=%s", self.scope, claim.id, code)
                        return
                    if verifying:
                        # Transient storage failures can recover before the
                        # fixed verify deadline. No fresh dispatch or deadline extension.
                        due = min(cutoff, now + timedelta(seconds=30))
                    else:
                        deadline = as_time(timing["deadlineAt"])
                        if now < deadline:
                            due = deadline
                        else:
                            timing["reconcileChecked"] = True
                            due = cutoff
                    ledger["timing"] = timing
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET
                   due_at=:due,callback_receipt=CAST(:ledger AS jsonb),
                   lease_token=NULL,lease_until=NULL,updated_at=clock_timestamp(),updated_by='worker' WHERE id=:id""",
                    id=claim.id, due=due, ledger=jsonstr(ledger),
                )

    def inspect_ack(self, claim, data):
        ids = {"requestId": str(claim.id), "dispatchId": str(claim.values["dispatch_id"])}
        if not isinstance(data, dict) or any(data.get(k) != v for k, v in ids.items()):
            raise ProviderUnavailable("Unconfirmed acknowledgement.")
        if data.get("state") == "busy" and set(data) == set(ids) | {
            "state",
            "retryAfterSeconds",
        }:
            delay = data["retryAfterSeconds"]
            if type(delay) is int and 1 <= delay <= 60:
                return delay
        if data.get("state") == "accepted" and set(data) == set(ids) | {"state", "executionId"}:
            try:
                uid = UUID(data["executionId"])
                if uid.version == 4 and str(uid) == data["executionId"]:
                    return None
            except (TypeError, ValueError, AttributeError):
                pass
        raise ProviderUnavailable("Unconfirmed acknowledgement.")

    async def reject_legacy_video(self, claim):
        # Before provider cutover all old jobs must drain. Fail closed if an
        # unexpected old MP4 still reaches admission; never release a granted
        # model execution or race a concurrent provider claim.
        async with self.db.transaction() as c:
            await row(c, "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE")
            await row(c, "SELECT scope FROM workbench.job_runtime_config WHERE scope=:scope FOR UPDATE", scope=self.scope)
            await row(c, "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE", id=claim.values["job_id"])
            result = await run(c, """UPDATE workbench.job_execute_log SET state='failed',
              error_code='GENERATION_FAILED',error_message='Legacy video input; select frames again.',
              released_at=clock_timestamp(),lease_token=NULL,lease_until=NULL,due_at=NULL,
              updated_at=clock_timestamp(),updated_by='worker'
              WHERE id=:id AND state='dispatching' AND execution_id IS NULL AND lease_token=:fence
                AND lease_until>clock_timestamp()""", id=claim.id, fence=claim.fence)
            if result.rowcount:
                await run(c, """UPDATE workbench.assets SET state='discarded',
                 updated_at=clock_timestamp(),updated_by='worker' WHERE attempt_id=:id AND state='staging'""", id=claim.id)

    async def tick(self):
        claim = await self.claim()
        if not claim:
            return False
        hb = asyncio.create_task(self.heartbeat(claim))
        try:
            if claim.values["state"] == "verifying":
                terminal = claim.values["callback_receipt"].get("succeeded", {}).get("payload")
                try:
                    if terminal is None:
                        raise InvalidDelivery("Missing terminal manifest.")
                    timing = attempt_timing(claim.values,self.scope)
                    end = verify_deadline(timing,claim.values["released_at"] or claim.values["claimed_at"])
                    async with self.db.transaction() as c:
                        now = (await row(c,"SELECT clock_timestamp() AS now"))["now"]
                    remaining = (end-now).total_seconds()
                    if remaining <= 0:
                        await self.defer_or_revoke(claim)
                    else:
                        async with asyncio.timeout(remaining):
                            manifest = await self.verify_manifest(claim, terminal)
                            if not await self.finish(claim, manifest):
                                await self.defer_or_revoke(claim)
                except InvalidDelivery as exc:
                    reason = "".join(ch if ch.isprintable() else " " for ch in str(exc))[:512]
                    await self.fail_delivery(
                        claim, reason or "Generated files failed integrity validation."
                    )
            elif claim.values["execution_id"] is not None:
                try:
                    async with asyncio.timeout(10):
                        stored = await self.storage.get(
                            claim.values["bucket"], claim.values["receipt_key"], 64 * 1024
                        )
                    if not stored.etag or stored.content_type != "application/json":
                        raise ValueError("Invalid receipt metadata.")
                    data = strict_json(stored.data)
                    if validate_event(data, source_scope=self.scope) not in TERMINAL:
                        raise ValueError("Nonterminal receipt.")
                    if any(
                        data[key] != str(claim.values[field])
                        for key, field in (
                            ("requestId", "id"),
                            ("dispatchId", "dispatch_id"),
                            ("executionId", "execution_id"),
                        )
                    ):
                        raise ValueError("Invalid receipt identity.")
                    if getattr(stored, "last_modified", None) is None:
                        raise ValueError("Missing trusted receipt timestamp.")
                    await apply_callback(self.db, data, source_scope=self.scope,
                                         receipt_written_at=stored.last_modified,
                                         worker_fence=claim.fence)
                except (FileNotFoundError, ValueError, HTTPException, OSError, TimeoutError):
                    LOG.warning("generation_receipt_unresolved source=%s", self.scope)
                    await self.defer_or_revoke(claim)
            elif claim.values["source_type"] == "video" and claim.values["input_payload"].get("mediaContentType") != "application/zip":
                await self.reject_legacy_video(claim)
            elif (claim.runtime.get("invalid_dispatch_policy")
                  or claim.values["dispatch_retry_count"] > claim.runtime["max_dispatch_retries"]):
                # A legacy exhausted queued attempt or a lowered live limit
                # must not cause another execute request.
                await self.defer_or_revoke(claim)
            elif claim.values["callback_receipt"].get("sentDispatchId") != str(
                claim.values["dispatch_id"]
            ):
                payload = self.payload(claim)
                if await self.mark_sent(claim, payload):
                    if isinstance(self.provider, Image2CADCallbackProvider):
                        self.provider.deadline_seconds = claim.runtime[
                            "execute_deadline_seconds"
                        ]
                    ack = await self.provider.execute(payload, claim.values["source_type"])
                    busy = self.inspect_ack(claim, ack)
                    if busy is None:
                        async with self.db.transaction() as c:
                            observed = await row(
                                c,
                                "SELECT execution_id,dispatch_id FROM workbench.job_execute_log WHERE id=:id",
                                id=claim.id,
                            )
                        if (
                            not observed
                            or observed["dispatch_id"] != claim.values["dispatch_id"]
                            or str(observed["execution_id"]) != ack["executionId"]
                        ):
                            LOG.warning("generation_execute_ack_missing_matching_claim")
                    await self.defer_or_revoke(claim, busy)
                else:
                    await self.defer_or_revoke(claim)
            else:
                await self.defer_or_revoke(claim)
        except ProviderRejected:
            await self.defer_or_revoke(claim, rejected=True)
        except (OSError, TimeoutError):
            await self.defer_or_revoke(claim)
        finally:
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
        return True
