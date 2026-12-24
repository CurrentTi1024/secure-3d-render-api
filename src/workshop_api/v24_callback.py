"""Private V2.4 execution authority. No upstream status query."""

import ipaddress
import logging
import math
import re
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from .generation_input import digest
from .generation_service import jsonstr, row, run

PATH = "/api/v1/job/callback"
IDS = {"requestId", "dispatchId", "executionId"}
EVENTS = {"claim", "running", "delivering", "succeeded", "failed"}
TERMINAL = {"succeeded", "failed"}
LOG = logging.getLogger(__name__)


SOURCE_SCOPES = frozenset({"image_video", "text"})


class CallbackNetwork:
    """Resolve identity only from a trusted, source-specific network peer.

    Production must isolate actual peers by ingress/listener and NetworkPolicy;
    the application never trusts headers or request IDs to determine the source.
    """

    def __init__(self, image_cidrs="", text_cidrs=""):
        self.networks = {
            source: tuple(
                ipaddress.ip_network(v.strip(), strict=True)
                for v in cidrs.split(",")
                if v.strip()
            )
            for source, cidrs in (("image_video", image_cidrs), ("text", text_cidrs))
        }
        all_networks = tuple(net for group in self.networks.values() for net in group)
        mapped = ipaddress.ip_network("::ffff:0:0/96")
        if not all_networks or any(
            net.prefixlen < (24 if net.version == 4 else 64)
            or net.is_global
            or (net.version == 6 and net.overlaps(mapped))
            for net in all_networks
        ):
            raise ValueError("Explicit private callback networks are required.")
        if any(
            image.version == text.version and image.overlaps(text)
            for image in self.networks["image_video"]
            for text in self.networks["text"]
        ):
            raise ValueError("Callback source networks must not overlap.")

    def resolve(self, scope, headers):
        if any(
            headers.getlist(h)
            for h in (
                "authorization",
                "cookie",
                "origin",
                "sec-fetch-site",
                "forwarded",
                "x-forwarded-for",
                "x-real-ip",
                "x-workspace-id",
                "x-expected-workspace-id",
                "x-forwarded-host",
                "x-forwarded-proto",
                "x-forwarded-port",
                "x-workshop-callback-source",
                "x-provider-source",
            )
        ):
            return None
        try:
            peer = ipaddress.ip_address(scope["client"][0])
            # A dual-stack listener can represent IPv4 as IPv6; use one canonical
            # source identity and forbid mapped IPv6 network declarations above.
            if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped is not None:
                peer = peer.ipv4_mapped
            matched = [
                source
                for source, nets in self.networks.items()
                if any(peer in net for net in nets)
            ]
            return matched[0] if len(matched) == 1 else None
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    def allows(self, scope, headers):
        """Legacy predicate; only resolve() supplies an authenticated source."""
        return self.resolve(scope, headers) is not None


def invalid():
    raise HTTPException(422, "Invalid callback payload.")


def conflict():
    raise HTTPException(409, "Execution is no longer authorized.")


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
            or not 1 <= len(data["errorMessage"]) <= 512
            or not all(ch.isprintable() for ch in data["errorMessage"])
        ):
            invalid()
    if set(data) != required:
        invalid()
    return event


async def apply_callback(db, data, *, source_scope, manual_audit=None):
    event = validate_event(data, source_scope)
    ids = {k: data[k] for k in IDS}
    request_id, dispatch_id, execution_id = (
        UUID(data[k]) for k in ("requestId", "dispatchId", "executionId")
    )
    fingerprint = callback_fingerprint(data)
    async with db.transaction() as c:
        await row(
            c, "SELECT scope FROM workshop.job_runtime_config WHERE scope='global' FOR UPDATE"
        )
        cfg = await row(
            c,
            "SELECT * FROM workshop.job_runtime_config WHERE scope=:source FOR UPDATE",
            source=source_scope,
        )
        if not cfg or cfg["provider_protocol"] != "callback_v24":
            conflict()
        job = await row(
            c,
            """SELECT j.id FROM workshop.generation_jobs j JOIN workshop.job_execute_log e ON e.job_id=j.id
             WHERE e.id=:id AND (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:source FOR UPDATE OF j""",
            id=request_id,
            source=source_scope,
        )
        if not job:
            conflict()
        latest = await row(
            c,
            """SELECT e.*, a.model_key,a.preview_keys FROM workshop.job_execute_log e
             JOIN workshop.assets a ON a.attempt_id=e.id WHERE e.job_id=:job ORDER BY e.attempt_no DESC LIMIT 1 FOR UPDATE OF e""",
            job=job["id"],
        )
        if (
            not latest
            or latest["id"] != request_id
            or latest["dispatch_id"] != dispatch_id
            or not latest["receipt_key"]
        ):
            conflict()
        ledger = dict(latest["callback_state"])
        if manual_audit is not None:
            if event != "failed" or latest["execution_id"] != execution_id:
                conflict()
            if "manualResolution" in ledger and ledger["manualResolution"] != manual_audit:
                conflict()
        prev = latest["provider_state"]
        owner = latest["execution_id"]
        if event == "claim":
            if (
                latest["execute_fingerprint"] != data["requestSha256"]
                or latest["released_at"] is not None
                or latest["finished_at"] is not None
            ):
                conflict()
            ack = {**ids, "granted": True, "state": "accepted"}
            if owner is not None:
                if (
                    owner != execution_id
                    or ledger.get("claim", {}).get("digest") != fingerprint
                ):
                    conflict()
                return ack
            now = (await row(c, "SELECT clock_timestamp() AS now"))["now"]
            if (
                latest["dispatch_deadline"] <= now
                or latest["sent_at"] is None
                or latest["state"] not in {"submitting", "reconciling"}
            ):
                conflict()
            if await row(
                c,
                "SELECT id FROM workshop.job_execute_log WHERE execution_id=:owner",
                owner=execution_id,
            ):
                conflict()
            ledger["claim"] = {"digest": fingerprint, "ack": ack}
            await run(
                c,
                """UPDATE workshop.job_execute_log SET execution_id=:owner,claimed_at=clock_timestamp(),
              provider_state='accepted',observed_state='accepted',observed_at=clock_timestamp(),
              state='running',due_at=clock_timestamp()+make_interval(secs=>:delay),lease_owner=NULL,lease_until=NULL,
              fence=fence+1,callback_state=CAST(:ledger AS jsonb),busy_since=NULL,last_busy_at=NULL,updated_at=clock_timestamp()
              WHERE id=:id""",
                owner=execution_id,
                delay=cfg["reconcile_after_seconds"],
                ledger=jsonstr(ledger),
                id=request_id,
            )
            await run(
                c,
                "UPDATE workshop.job_runtime_config SET cooldown_until=NULL WHERE scope=:source",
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
                "UPDATE workshop.job_execute_log SET callback_state=CAST(:ledger AS jsonb) WHERE id=:id",
                ledger=jsonstr(ledger),
                id=request_id,
            )
            return ack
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
            """UPDATE workshop.job_execute_log SET provider_state=:event,observed_state=:event,
          observed_at=clock_timestamp(),state=:state,progress=:progress,
          released_at=CASE WHEN :release THEN coalesce(released_at,clock_timestamp()) ELSE released_at END,
          due_at=CASE WHEN :success THEN clock_timestamp() ELSE clock_timestamp()+make_interval(secs=>:delay) END,
          lease_owner=NULL,lease_until=NULL,fence=fence+1,callback_state=CAST(:ledger AS jsonb),
          error_code=:code,error_message=:message,finished_at=CASE WHEN :failed THEN clock_timestamp() ELSE NULL END,
          updated_at=clock_timestamp() WHERE id=:id""",
            event=event,
            state=next_state,
            progress=data.get("progress"),
            release=release,
            success=event == "succeeded",
            delay=cfg["reconcile_after_seconds"],
            ledger=jsonstr(ledger),
            code=data.get("errorCode"),
            message=data.get("errorMessage"),
            failed=event == "failed",
            id=request_id,
        )
        if event == "failed":
            await run(
                c,
                "UPDATE workshop.assets SET state='discarded',updated_at=clock_timestamp() WHERE attempt_id=:id AND state='staging'",
                id=request_id,
            )
            await run(
                c,
                "UPDATE workshop.generation_jobs SET input_expires_at=CASE WHEN source_type='text' THEN NULL ELSE clock_timestamp()+interval '24 hours' END,updated_at=clock_timestamp() WHERE id=:id",
                id=job["id"],
            )
        return ack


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
