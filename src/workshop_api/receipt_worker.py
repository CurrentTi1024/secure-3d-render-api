"""V2.3 provider adapter and fenced, quota-aware generation worker."""

import asyncio
import hashlib
import io
import math
import re
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zipfile import is_zipfile

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError

from .access_policy import global_read_only
from .generated_delivery import _glb, _urdf_package
from .generation_input import digest, strict_json
from .generation_service import MIME, jsonstr, row, run
from .generation_worker import InvalidDelivery
from .internal_auth import configured_key, validate_key
from .protected_png import validate_provider_preview

TERMINAL = {"succeeded", "failed"}
RELEASE = {"delivering", *TERMINAL}
CONFIRMED = {"accepted", "running", "delivering", *TERMINAL}
ALLOWED = {
    None: CONFIRMED,
    "accepted": CONFIRMED,
    "running": {"running", "delivering", *TERMINAL},
    "delivering": {"delivering", *TERMINAL},
    "succeeded": {"succeeded"},
    "failed": {"failed"},
}


class Provider(Protocol):
    durable_exact_replay: bool
    replay_seconds: int

    async def execute(self, payload: dict, source_type: str) -> dict: ...
    async def receipt(self, request_id: str, source_type: str) -> dict: ...


class ProviderUnavailable(OSError):
    pass


class Image2CADProvider:
    """Private origin, no browser Authorization; Text2CAD is a separate injected provider."""

    module = "reconstruction"

    def __init__(
        self,
        origin,
        *,
        api_key=None,
        durable_exact_replay=False,
        replay_seconds=600,
        allow_loopback=False,
        allow_compose_fixture=False,
        ca_file=None,
        client=None,
        deadline_seconds: float = 45,
    ):
        p = urlsplit(origin)
        if (
            p.scheme not in {"https", "http"}
            or not p.hostname
            or p.path not in {"", "/"}
            or p.query
            or p.fragment
            or p.username
            or p.password
        ):
            raise ValueError("Invalid Image2CAD private origin.")
        expected_host = "text-fixture" if self.module == "generation" else "image-fixture"
        if p.scheme == "http" and not (
            (allow_loopback and p.hostname in {"127.0.0.1", "localhost", "::1"})
            or (allow_compose_fixture and p.hostname == expected_host and p.port == 8080)
        ):
            raise ValueError("HTTP is restricted to isolated local providers.")
        self.api_key = (configured_key("WORKSHOP_INTERNAL_API_KEY")
                        if api_key is None else validate_key(api_key, name="WORKSHOP_INTERNAL_API_KEY"))
        self.origin = origin.rstrip("/")
        self.durable_exact_replay = bool(durable_exact_replay)
        self.replay_seconds = min(max(int(replay_seconds), 1), 600)
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=5),
            trust_env=False,
            follow_redirects=False,
            verify=ssl.create_default_context(cafile=ca_file) if ca_file else True,
        )
        self._owned = client is None
        if not 0 < deadline_seconds <= 120:
            raise ValueError("Invalid provider deadline.")
        self.deadline_seconds = deadline_seconds

    async def _post(self, path, payload):
        try:
            # The wall deadline bounds even a peer sending one byte just before
            # every read timeout. Never forward injected client's browser headers.
            async with asyncio.timeout(self.deadline_seconds):
                request = self.client.build_request(
                    "POST",
                    self.origin + ("/api/image2cad/v1/" if self.module == "reconstruction" else "/api/text2cad/v1/") + self.module + "/" + path,
                    json=payload,
                    headers={"Accept-Encoding": "identity"},
                )
                for header in (
                    "Authorization",
                    "Cookie",
                    "X-Workspace-Id",
                    "X-Expected-Workspace-Id",
                    "X-Workshop",
                    "Proxy-Authorization",
                    "X-API-Key",
                    "X-Provider-Source",
                ):
                    request.headers.pop(header, None)
                request.headers["X-API-Key"] = self.api_key
                response = await self.client.send(
                    request, stream=True, auth=None, follow_redirects=False
                )
                try:
                    types = response.headers.get_list("content-type")
                    lengths = response.headers.get_list("content-length")
                    if (
                        response.status_code != 200
                        or len(types) != 1
                        or types[0].split(";", 1)[0].strip().lower() != "application/json"
                        or response.headers.get_list("content-encoding")
                        not in ([], ["identity"])
                        or lengths
                        and (
                            len(lengths) != 1
                            or len(lengths[0]) > 9
                            or not lengths[0].isascii()
                            or not lengths[0].isdigit()
                            or not 0 < int(lengths[0]) <= 64 * 1024
                        )
                    ):
                        raise ProviderUnavailable()
                    body = bytearray()
                    async for part in response.aiter_bytes():
                        if len(part) > 64 * 1024 - len(body):
                            raise ProviderUnavailable()
                        body.extend(part)
                    if lengths and len(body) != int(lengths[0]):
                        raise ProviderUnavailable()
                    result = strict_json(body)
                finally:
                    await response.aclose()
            if (
                not isinstance(result, dict)
                or set(result) != {"code", "message", "data"}
                or type(result["code"]) is not int
                or result["code"] != 0
                or result["message"] != "Success"
                or not isinstance(result["data"], dict)
            ):
                raise ProviderUnavailable()
            return result["data"]
        except (
            httpx.HTTPError,
            HTTPException,
            ValueError,
            ProviderUnavailable,
            TimeoutError,
            OverflowError,
            RecursionError,
        ) as e:
            raise ProviderUnavailable("Image2CAD response could not be confirmed.") from e

    async def execute(self, payload, source_type):
        if source_type not in {"image", "video"}:
            raise ProviderUnavailable("Incorrect provider scope.")
        return await self._post("execute", payload)

    async def receipt(self, request_id, source_type):
        if source_type not in {"image", "video"}:
            raise ProviderUnavailable("Incorrect provider scope.")
        return await self._post("receipt", {"requestId": request_id})

    async def aclose(self):
        if self._owned:
            await self.client.aclose()


@dataclass
class Claim:
    values: dict
    lease_seconds: int
    heartbeat_seconds: int
    poll_seconds: int
    runtime: dict | None = None

    @property
    def id(self):
        return self.values["id"]

    @property
    def fence(self):
        return self.values["fence"]


class GenerationV23Worker:
    def __init__(
        self,
        service,
        provider: Provider,
        worker_id: UUID | None = None,
        scope="image_video",
        maintenance=None,
    ):
        if scope not in {"image_video", "text"}:
            raise ValueError("Invalid worker scope.")
        self.service, self.db, self.storage = service, service.db, service.storage
        self.provider = provider
        self.worker_id = worker_id or uuid4()
        self.scope = scope
        self.maintenance = maintenance
        self.callback_protocol = False

    async def claim(self):
        async with self.db.transaction() as c:
            site_frozen = await global_read_only(c, lock=True)
            global_cfg = await row(
                c, "SELECT * FROM workbench.job_runtime_config WHERE scope='global' FOR UPDATE"
            )
            cfg = await row(
                c,
                "SELECT * FROM workbench.job_runtime_config WHERE scope=:scope FOR UPDATE",
                scope=self.scope,
            )
            if not global_cfg or not cfg:
                raise RuntimeError("Generation runtime config missing.")
            protocol = cfg["provider_protocol"]
            if (protocol == "callback_v24") != self.callback_protocol:
                return None
            selected = await row(
                c,
                """SELECT e.id FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
             WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
             AND e.state IN ('submitting','running','reconciling','verifying')
             AND e.due_at<=clock_timestamp()
             AND (e.receipt_key IS NOT NULL)=:callback
             AND (e.lease_until IS NULL OR e.lease_until<=clock_timestamp() OR (:callback AND e.execution_id IS NULL AND e.dispatch_deadline<=clock_timestamp()))
             ORDER BY e.due_at,e.id FOR UPDATE OF j SKIP LOCKED LIMIT 1""",
                scope=self.scope,
                callback=self.callback_protocol,
            )
            if selected:
                recovered = await run(
                    c,
                    """UPDATE workbench.job_execute_log SET lease_owner=:worker,lease_until=clock_timestamp()+make_interval(secs=>:lease),
                 fence=fence+1,updated_at=clock_timestamp(),
                 due_at=CASE WHEN :callback AND execution_id IS NULL AND dispatch_deadline<=clock_timestamp()
                   THEN clock_timestamp()+interval '5 seconds' ELSE due_at END
                 WHERE id=:id AND finished_at IS NULL AND due_at<=clock_timestamp()
                 AND ((lease_until IS NULL OR lease_until<=clock_timestamp())
                  OR (:callback AND execution_id IS NULL AND dispatch_deadline<=clock_timestamp()))""",
                    worker=self.worker_id,
                    lease=cfg["lease_seconds"],
                    callback=self.callback_protocol,
                    id=selected["id"],
                )
                if recovered.rowcount != 1:
                    return None
            else:
                # Shared active permits and rolling starts across both provider protocols.
                counts = await row(
                    c,
                    """SELECT count(*) active,
                    count(*) FILTER(WHERE admission_worker=:worker) worker_active,
                    count(*) FILTER(WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope) scoped_active
                    FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                    WHERE admitted_at IS NOT NULL AND released_at IS NULL""",
                    worker=self.worker_id,
                    scope=self.scope,
                )
                if (
                    counts["active"] >= global_cfg["max_active"]
                    or counts["scoped_active"] >= cfg["max_active"]
                    or (
                        not (self.callback_protocol and self.scope == "text")
                        and counts["worker_active"]
                        >= min(global_cfg["worker_max_active"], cfg["worker_max_active"])
                    )
                ):
                    return None
                from .v24_generation_worker import admission_window

                now = (await row(c, "SELECT clock_timestamp() AS now"))["now"]
                windows = [admission_window(v, now) for v in (global_cfg, cfg)]
                if any(v is None for v in windows):
                    return None
                selected = await row(
                    c,
                    """SELECT e.id FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                 JOIN workbench.team_workspaces w ON w.id=j.workspace_id
                 WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
                 AND w.is_active AND (
                    (NOT :site_frozen AND NOT w.read_only)
                    OR EXISTS (SELECT 1 FROM workbench.user_roles g
                       WHERE g.create_time=e.readonly_bypass_role_create_time AND g.nt=e.requested_by
                       AND g.role IN (0,1) FOR SHARE SKIP LOCKED)
                 ) AND e.state='queued' AND j.input_state='ready' AND e.due_at<=clock_timestamp()
                 AND (e.receipt_key IS NOT NULL)=:callback
                 ORDER BY e.due_at,e.id FOR UPDATE OF j SKIP LOCKED FOR SHARE OF w SKIP LOCKED LIMIT 1""",
                    scope=self.scope,
                    callback=self.callback_protocol,
                    site_frozen=site_frozen,
                )
                if not selected:
                    return None
                for runtime, window in zip((global_cfg, cfg), windows):
                    await run(
                        c,
                        "UPDATE workbench.job_runtime_config SET admission_timestamps=CAST(:window AS jsonb) WHERE scope=:scope",
                        window=jsonstr(window),
                        scope=runtime["scope"],
                    )
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET state='submitting',admission_worker=:worker,admitted_at=clock_timestamp(),
                  lease_owner=:worker,lease_until=clock_timestamp()+make_interval(secs=>:lease),fence=fence+1,updated_at=clock_timestamp(),
                  dispatch_id=:dispatch, dispatch_deadline=CASE WHEN :callback THEN clock_timestamp()+make_interval(secs=>:grant) ELSE NULL END
                  WHERE id=:id AND state='queued'""",
                    worker=self.worker_id,
                    lease=cfg["lease_seconds"],
                    callback=self.callback_protocol,
                    dispatch=uuid4() if self.callback_protocol else None,
                    grant=cfg["dispatch_grant_window_seconds"],
                    id=selected["id"],
                )
            r = await row(
                c,
                """SELECT e.*,j.source_type,j.input_payload,a.id asset_id,a.bucket,a.model_key,a.preview_keys,a.format
             FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
             JOIN workbench.assets a ON a.attempt_id=e.id WHERE e.id=:id""",
                id=selected["id"],
            )
            return Claim(
                r, cfg["lease_seconds"], cfg["heartbeat_seconds"], cfg["poll_seconds"], cfg
            )

    def payload(self, claim):
        c = claim.values
        output = {"bucket": c["bucket"], "modelKey": c["model_key"], "views": c["preview_keys"]}
        if c["source_type"] == "text":
            # This is the normalized internal adapter input, not an asserted external Text2CAD API.
            return {
                "requestId": str(c["id"]),
                "sourceType": "text",
                "input": {
                    "prompt": c["input_payload"]["prompt"],
                    "options": c["input_payload"].get("options", {}),
                },
                "output": output,
            }
        input = {
            k: c["input_payload"][k]
            for k in ("bucket", "mediaKey", "selectionKey", "mediaSha256", "selectionSha256")
        }
        if input["bucket"] == output["bucket"] and {
            input["mediaKey"],
            input["selectionKey"],
        } & {output["modelKey"], *output["views"].values()}:
            raise ValueError("Input/output allocation overlap.")
        return {
            "requestId": str(c["id"]),
            "sourceType": c["source_type"],
            "input": input,
            "output": output,
        }

    async def mark_sent(self, claim, payload):
        fingerprint = digest(payload)
        async with self.db.transaction() as c:
            r = await row(
                c,
                """UPDATE workbench.job_execute_log SET sent_at=coalesce(sent_at,clock_timestamp()),execute_fingerprint=:fp
              WHERE id=:id AND lease_owner=:worker AND fence=:fence AND lease_until>clock_timestamp()
              AND (execute_fingerprint IS NULL OR execute_fingerprint=:fp) RETURNING sent_at""",
                id=claim.id,
                worker=self.worker_id,
                fence=claim.fence,
                fp=fingerprint,
            )
            if r:
                claim.values["sent_at"] = r["sent_at"]
                claim.values["execute_fingerprint"] = fingerprint
            return r is not None

    async def heartbeat(self, claim):
        while True:
            await asyncio.sleep(claim.heartbeat_seconds)
            async with self.db.transaction() as c:
                result = await run(
                    c,
                    """UPDATE workbench.job_execute_log SET lease_until=clock_timestamp()+make_interval(secs=>:lease)
                WHERE id=:id AND fence=:fence AND lease_owner=:worker AND lease_until>clock_timestamp()
                AND finished_at IS NULL""",
                    lease=claim.lease_seconds,
                    id=claim.id,
                    fence=claim.fence,
                    worker=self.worker_id,
                )
                if not result.rowcount:
                    return

    @staticmethod
    def inspect_state(claim, receipt, *, execute=False):
        if (
            not isinstance(receipt, dict)
            or receipt.get("requestId") != str(claim.id)
            or set(receipt)
            - {"requestId", "state", "progress", "files", "errorCode", "errorMessage"}
        ):
            raise ProviderUnavailable("Unconfirmed receipt.")
        state = receipt.get("state")
        if (
            not isinstance(state, str)
            or state not in CONFIRMED | {"unknown"}
            or execute
            and state == "unknown"
        ):
            raise ProviderUnavailable("Unconfirmed receipt.")
        if state == "failed":
            if (
                not isinstance(receipt.get("errorCode"), str)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", receipt["errorCode"])
                or not isinstance(receipt.get("errorMessage"), str)
                or not 1 <= len(receipt["errorMessage"]) <= 512
                or any(not ch.isprintable() for ch in receipt["errorMessage"])
            ):
                raise ProviderUnavailable("Unconfirmed failure.")
        if state != "failed" and ("errorCode" in receipt or "errorMessage" in receipt):
            raise ProviderUnavailable("Unconfirmed receipt.")
        if "progress" in receipt:
            progress = receipt["progress"]
            if (
                state != "running"
                or type(progress) not in (int, float)
                or not 0 <= progress <= 1
                or not math.isfinite(progress)
            ):
                raise ProviderUnavailable("Invalid progress.")
        if state != "succeeded" and "files" in receipt:
            raise ProviderUnavailable("Unconfirmed receipt.")
        return state

    async def observe(self, claim, state, receipt=None):
        async with self.db.transaction() as c:
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=claim.values["job_id"],
            )
            latest = await row(
                c,
                """SELECT * FROM workbench.job_execute_log WHERE id=:id AND lease_owner=:worker
              AND fence=:fence AND lease_until>clock_timestamp() FOR UPDATE""",
                id=claim.id,
                worker=self.worker_id,
                fence=claim.fence,
            )
            if not latest:
                return False
            prev = latest["provider_state"]
            # Unknown, transport errors and stale/out-of-order observations never reverse authority.
            if state not in ALLOWED.get(prev, set()):
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET observed_state=:obs,observed_at=clock_timestamp(),
                  state=CASE WHEN state='verifying' THEN state ELSE 'reconciling' END,
                  due_at=clock_timestamp()+make_interval(secs=>:poll),lease_owner=NULL,lease_until=NULL,updated_at=clock_timestamp()
                  WHERE id=:id""",
                    obs=state,
                    poll=claim.poll_seconds,
                    id=claim.id,
                )
                return False
            progress = receipt.get("progress") if receipt else None
            if progress is not None and latest["progress"] is not None:
                progress = max(progress, latest["progress"])
            next_state = "verifying" if state == "succeeded" else "running"
            if state == "failed":
                await self._fail(
                    c,
                    claim,
                    receipt["errorCode"],
                    receipt["errorMessage"],
                    provider_failed=True,
                )
                return False
            # Keep lease during success delivery verification.
            await run(
                c,
                """UPDATE workbench.job_execute_log SET provider_state=:state,observed_state=:state,observed_at=clock_timestamp(),
              state=:next_state,progress=:progress,released_at=CASE WHEN :release THEN coalesce(released_at,clock_timestamp()) ELSE released_at END,
              due_at=clock_timestamp()+make_interval(secs=>:poll),
              lease_owner=CASE WHEN :verify THEN lease_owner ELSE NULL END,lease_until=CASE WHEN :verify THEN lease_until ELSE NULL END,
              updated_at=clock_timestamp() WHERE id=:id""",
                state=state,
                next_state=next_state,
                progress=progress,
                release=state in RELEASE,
                poll=claim.poll_seconds,
                verify=state == "succeeded",
                id=claim.id,
            )
            return state == "succeeded"

    async def _fail(self, c, claim, code, message, *, provider_failed=False):
        await run(
            c,
            """UPDATE workbench.job_execute_log SET state='failed',error_code=:code,error_message=:msg,progress=NULL,
          provider_state=CASE WHEN :pf THEN 'failed' ELSE provider_state END,
          observed_state=CASE WHEN :pf THEN 'failed' ELSE observed_state END,
          observed_at=CASE WHEN :pf THEN clock_timestamp() ELSE observed_at END,
          released_at=coalesce(released_at,clock_timestamp()),finished_at=clock_timestamp(),
          lease_owner=NULL,lease_until=NULL,updated_at=clock_timestamp() WHERE id=:id""",
            id=claim.id,
            code=code,
            msg=message[:512],
            pf=provider_failed,
        )
        await run(
            c,
            "UPDATE workbench.assets SET state='discarded',updated_at=clock_timestamp() WHERE attempt_id=:id AND state='staging'",
            id=claim.id,
        )
        await run(
            c,
            """UPDATE workbench.generation_jobs SET input_expires_at=CASE WHEN source_type='text' THEN NULL ELSE clock_timestamp()+interval '24 hours' END,
          updated_at=clock_timestamp() WHERE id=:id""",
            id=claim.values["job_id"],
        )

    async def fail_delivery(self, claim, message):
        async with self.db.transaction() as c:
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=claim.values["job_id"],
            )
            current = await row(
                c,
                """SELECT id FROM workbench.job_execute_log WHERE id=:id AND state='verifying'
              AND provider_state='succeeded' AND lease_owner=:worker AND fence=:fence AND lease_until>clock_timestamp() FOR UPDATE""",
                id=claim.id,
                worker=self.worker_id,
                fence=claim.fence,
            )
            if current:
                await self._fail(c, claim, "DELIVERY_INVALID", message)

    async def verify_manifest(self, claim, receipt):
        expected = {"model": claim.values["model_key"], **claim.values["preview_keys"]}
        files = receipt.get("files")
        if (
            not isinstance(files, list)
            or len(files) != len(expected)
            or len(set(expected.values())) != len(expected)
        ):
            raise InvalidDelivery("Delivery must match all allocated files.")
        indexed = {}
        for item in files:
            if (
                not isinstance(item, dict)
                or set(item) != {"key", "bytes", "sha256", "contentType"}
                or not isinstance(item.get("key"), str)
                or item["key"] in indexed
            ):
                raise InvalidDelivery("Invalid delivery manifest.")
            indexed[item["key"]] = item
        if set(indexed) != set(expected.values()):
            raise InvalidDelivery("Unassigned delivery keys.")
        manifest = {}
        for role, key in expected.items():
            item = indexed[key]
            mime = MIME[claim.values["format"]] if role == "model" else "image/png"
            maximum = 32 * 1024**2 if role == "model" else 8 * 1024**2
            if (
                item["contentType"] != mime
                or type(item["bytes"]) is not int
                or not 1 <= item["bytes"] <= maximum
                or not isinstance(item["sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])
            ):
                raise InvalidDelivery("Invalid delivery metadata.")
            try:
                stored = await self.storage.get(claim.values["bucket"], key, maximum)
            except FileNotFoundError:
                raise InvalidDelivery("Required delivery object not found.") from None
            except ValueError:
                raise InvalidDelivery("Required delivery object metadata is invalid.") from None
            if (
                not stored.etag
                or stored.content_type != mime
                or len(stored.data) != item["bytes"]
                or hashlib.sha256(stored.data).hexdigest() != item["sha256"]
            ):
                raise InvalidDelivery("Delivery bytes do not match receipt.")
            if role == "model":
                if claim.values["format"] == "glb":
                    await asyncio.to_thread(
                        _glb, stored.data, max_triangles=1_500_000, max_accessor_count=4_500_000
                    )
                else:
                    if claim.values.get("receipt_key") and not is_zipfile(
                        io.BytesIO(stored.data)
                    ):
                        raise InvalidDelivery("Generated URDF delivery is not a ZIP archive.")
                    validated = await asyncio.to_thread(
                        _urdf_package, stored.data, 32 * 1024**2
                    )
                    if claim.values.get("receipt_key") and validated != stored.data:
                        raise InvalidDelivery("Generated ZIP bytes cannot be rewritten.")
            else:
                await asyncio.to_thread(
                    check_preview,
                    stored.data,
                    require_visible=bool(claim.values.get("receipt_key")),
                )
            manifest[role] = {**item, "etag": stored.etag}
        return manifest

    async def finish(self, claim, manifest):
        async with self.db.transaction() as c:
            await row(
                c,
                "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
                id=claim.values["job_id"],
            )
            current = await row(
                c,
                """SELECT id FROM workbench.job_execute_log WHERE id=:id AND state='verifying'
              AND provider_state='succeeded' AND lease_owner=:worker AND fence=:fence AND lease_until>clock_timestamp() FOR UPDATE""",
                id=claim.id,
                worker=self.worker_id,
                fence=claim.fence,
            )
            if not current:
                return False
            a = await run(
                c,
                """UPDATE workbench.assets SET file_manifest=CAST(:manifest AS jsonb),state='pending_review',updated_at=clock_timestamp()
             WHERE attempt_id=:id AND state='staging'""",
                id=claim.id,
                manifest=jsonstr(manifest),
            )
            if a.rowcount != 1:
                raise RuntimeError("Missing staging asset.")
            await run(
                c,
                """UPDATE workbench.job_execute_log SET state='succeeded',finished_at=clock_timestamp(),progress=NULL,
              error_code=NULL,error_message=NULL,lease_owner=NULL,lease_until=NULL,updated_at=clock_timestamp() WHERE id=:id""",
                id=claim.id,
            )
            await run(
                c,
                "UPDATE workbench.generation_jobs SET input_expires_at=CASE WHEN source_type='text' THEN NULL ELSE clock_timestamp() END,updated_at=clock_timestamp() WHERE id=:id",
                id=claim.values["job_id"],
            )
            return True

    async def tick(self):
        claim = await self.claim()
        if not claim:
            return False
        hb = asyncio.create_task(self.heartbeat(claim))
        try:
            payload = self.payload(claim)
            if claim.values["sent_at"] is None:
                if not await self.mark_sent(claim, payload):
                    return True
                receipt = await self.provider.execute(payload, claim.values["source_type"])
                state = self.inspect_state(claim, receipt, execute=True)
            else:
                receipt = await self.provider.receipt(
                    str(claim.id), claim.values["source_type"]
                )
                state = self.inspect_state(claim, receipt)
                # Replay only when a provider capability has explicitly been verified and enabled.
                if (
                    state == "unknown"
                    and claim.values["provider_state"] is None
                    and getattr(self.provider, "durable_exact_replay", False)
                ):
                    age = (datetime.now(timezone.utc) - claim.values["sent_at"]).total_seconds()
                    if age <= min(
                        600, getattr(self.provider, "replay_seconds", 0)
                    ) and claim.values["execute_fingerprint"] == digest(payload):
                        receipt = await self.provider.execute(
                            payload, claim.values["source_type"]
                        )
                        state = self.inspect_state(claim, receipt, execute=True)
            if await self.observe(claim, state, receipt):
                try:
                    manifest = await self.verify_manifest(claim, receipt)
                except InvalidDelivery:
                    await self.fail_delivery(
                        claim, "Generated files failed integrity validation."
                    )
                except OSError:
                    await self.observe(claim, "transport_error")
                else:
                    await self.finish(claim, manifest)
        except (OSError, httpx.HTTPError, TimeoutError, ProviderUnavailable):
            await self.observe(claim, "transport_error")
        finally:
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)
        return True

    async def maintain(self):
        await self.service.expire_uploads()
        await self.service.cleanup_input()
        if self.scope == "image_video":
            await self.service.collect_orphan_garbage()
            await self.service.collect_failed_delivery_garbage()
            await self.service.collect_terminal_receipt_garbage()
            from .v24_metrics import log_queue_snapshot

            await log_queue_snapshot(self.db)
        if self.maintenance is not None:
            await self.maintenance()

    async def serve(self, stop: asyncio.Event):
        """Separate bounded maintenance from admission; do not delay AI claim for deletion I/O."""
        import logging
        import time

        log = logging.getLogger(__name__)
        next_maintenance = 0.0
        pending = None
        try:
            while not stop.is_set():
                if pending is not None and pending.done():
                    try:
                        pending.result()
                    except Exception:
                        log.warning("Generation maintenance interrupted.")
                    pending = None
                if pending is None and time.monotonic() >= next_maintenance:
                    pending = asyncio.create_task(self.maintain())
                    next_maintenance = time.monotonic() + 10
                try:
                    if await self.tick():
                        continue
                except (DBAPIError, TimeoutError):
                    # No transient outage can authorize a release or new execution UUID.
                    log.warning("Generation queue temporarily unavailable.")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                except TimeoutError:
                    pass
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


def check_preview(data, *, require_visible=False):
    try:
        validate_provider_preview(data, require_visible=require_visible)
    except ValueError:
        raise InvalidDelivery("Invalid preview image.") from None
