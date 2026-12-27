"""Callback transport and fenced recovery shared by Image/Video and Text generation."""

import asyncio
import logging
import random
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException

from .generation_input import digest, strict_json
from .generation_service import jsonstr, row, run
from .generation_worker import InvalidDelivery
from .receipt_worker import GenerationV23Worker, Image2CADProvider, ProviderUnavailable
from .v24_callback import TERMINAL, apply_callback, validate_event

LOG = logging.getLogger(__name__)


def admission_window(cfg, now):
    if any(
        cfg.get(k) is not None and cfg[k] > now for k in ("rate_paused_until", "cooldown_until")
    ):
        return None
    delta = now - datetime(1970, 1, 1, tzinfo=timezone.utc)
    stamp = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    raw = cfg["admission_timestamps"]
    if any(type(v) is not int or v < 0 for v in raw):
        raise RuntimeError("Invalid durable admission history.")
    window = [v for v in raw if v > stamp - cfg["window_seconds"] * 1_000_000]
    if len(window) >= cfg["max_starts"]:
        return None
    return sorted([*window, stamp])


class Image2CADCallbackProvider(Image2CADProvider):
    async def receipt(self, request_id, source_type):
        raise ProviderUnavailable("Callback protocol has no provider receipt endpoint.")


class Text2CADCallbackProvider(Image2CADCallbackProvider):
    module = "generation"

    async def execute(self, payload, source_type):
        if source_type != "text":
            raise ProviderUnavailable("Incorrect provider scope.")
        return await self._post("execute", payload)


class GenerationV24Worker(GenerationV23Worker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.callback_protocol = True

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
                """UPDATE workbench.job_execute_log SET sent_at=coalesce(sent_at,clock_timestamp()),
                execute_fingerprint=:fp WHERE id=:id AND lease_owner=:worker AND fence=:fence
                AND lease_until>clock_timestamp() AND dispatch_id=:dispatch AND dispatch_deadline>clock_timestamp()
                AND execution_id IS NULL AND sent_at IS NULL
                AND (execute_fingerprint IS NULL OR execute_fingerprint=:fp) RETURNING sent_at""",
                fp=fp,
                id=claim.id,
                worker=self.worker_id,
                fence=claim.fence,
                dispatch=claim.values["dispatch_id"],
            )
            return current is not None

    async def defer_or_revoke(self, claim, busy=None):
        async with self.db.transaction() as c:
            await row(
                c,
                "SELECT scope FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE",
            )
            cfg = await row(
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
                """SELECT * FROM workbench.job_execute_log WHERE id=:id AND lease_owner=:worker
             AND fence=:fence AND lease_until>clock_timestamp() AND finished_at IS NULL FOR UPDATE""",
                id=claim.id,
                worker=self.worker_id,
                fence=claim.fence,
            )
            if not current:
                return
            now = (await row(c, "SELECT clock_timestamp() AS now"))["now"]
            revoke = current["execution_id"] is None and (
                busy is not None or current["dispatch_deadline"] <= now
            )
            if revoke:
                count = min(2147483647, current["dispatch_retry_count"] + 1)
                floor = min(
                    cfg["busy_max_seconds"], cfg["busy_base_seconds"] * 2 ** min(count - 1, 12)
                )
                delay = max(
                    busy or 0,
                    min(cfg["busy_max_seconds"], round(floor * (1 + random.uniform(0, 0.2)))),
                )
                since = current["busy_since"] or now
                history = [
                    *current["dispatch_history"],
                    {
                        "dispatchId": str(current["dispatch_id"]),
                        "reason": "busy" if busy is not None else "ungranted_expired",
                        "at": now.isoformat(),
                    },
                ][-32:]
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET state='queued',dispatch_id=NULL,dispatch_deadline=NULL,
                  admission_worker=NULL,admitted_at=NULL,released_at=NULL,sent_at=NULL,
                  lease_owner=NULL,lease_until=NULL,fence=fence+1,dispatch_retry_count=:count,
                  busy_since=:since,last_busy_at=:last,dispatch_history=CAST(:history AS jsonb),
                  due_at=clock_timestamp()+make_interval(secs=>:delay),updated_at=clock_timestamp() WHERE id=:id""",
                    count=count,
                    since=since if busy is not None else current["busy_since"],
                    last=now if busy is not None else current["last_busy_at"],
                    history=jsonstr(history),
                    delay=delay,
                    id=claim.id,
                )
                recent_grant = await row(
                    c,
                    """SELECT e.id FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                  WHERE e.receipt_key IS NOT NULL AND (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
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
                   WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope AND receipt_key IS NOT NULL AND state='queued' AND last_busy_at>clock_timestamp()-make_interval(secs=>:window)""",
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
                    make_interval(secs=>:seconds) WHERE scope=:scope""",
                        seconds=cfg["busy_cooldown_seconds"],
                        scope=self.scope,
                    )
            else:
                if current["execution_id"] is None and busy is None:
                    LOG.info("generation_dispatch_unconfirmed")
                delay = cfg["reconcile_interval_seconds"]
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET state=CASE WHEN state='verifying' THEN state
                   WHEN execution_id IS NULL THEN 'reconciling' ELSE state END,
                   due_at=CASE WHEN execution_id IS NULL THEN greatest(clock_timestamp(),dispatch_deadline)
                     ELSE clock_timestamp()+make_interval(secs=>:delay) END,
                   lease_owner=NULL,lease_until=NULL,updated_at=clock_timestamp() WHERE id=:id""",
                    id=claim.id,
                    delay=delay,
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

    async def tick(self):
        claim = await self.claim()
        if not claim:
            return False
        hb = asyncio.create_task(self.heartbeat(claim))
        try:
            if claim.values["state"] == "verifying":
                terminal = claim.values["callback_state"].get("succeeded", {}).get("payload")
                try:
                    if terminal is None:
                        raise InvalidDelivery("Missing terminal manifest.")
                    manifest = await self.verify_manifest(claim, terminal)
                except InvalidDelivery:
                    await self.fail_delivery(
                        claim, "Generated files failed integrity validation."
                    )
                else:
                    await self.finish(claim, manifest)
            elif claim.values["execution_id"] is not None:
                try:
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
                    await apply_callback(self.db, data, source_scope=self.scope)
                except (FileNotFoundError, ValueError, HTTPException, OSError):
                    LOG.warning("generation_receipt_unresolved source=%s", self.scope)
                    await self.defer_or_revoke(claim)
            elif claim.values["sent_at"] is None:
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
        except (OSError, TimeoutError):
            await self.defer_or_revoke(claim)
        finally:
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
        return True
