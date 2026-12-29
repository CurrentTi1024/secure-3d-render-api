"""V2.4 callback HTTP transport and fenced generation worker primitives."""

import asyncio
import hashlib
import io
import logging
import re
import ssl
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zipfile import is_zipfile

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError

from .access_policy import global_read_only
from .generated_delivery import InvalidDelivery, _glb, _urdf_package
from .generation_input import strict_json
from .generation_service import MIME, job_policy, jsonstr, row, rows, run
from .image_cad_timeout import as_time, attempt_timing, verify_deadline
from .internal_auth import configured_key, validate_key
from .platform.file_ops import commit_keys, fail, source_material_keys
from .protected_png import validate_provider_preview
from .source_material import prepare_source


class Provider(Protocol):
    async def execute(self, payload: dict, source_type: str) -> dict: ...


class ProviderUnavailable(OSError):
    pass


class ProviderRejected(ProviderUnavailable):
    """Explicit non-transient client/contract rejection (never proof of stop)."""


PERMANENT_REJECTION_CODES = {400, 401, 403, 404, 405, 413, 415, 422}


class CallbackHTTPProvider:
    """Private origin, no browser Authorization; Text2CAD is a separate injected provider."""

    module = "reconstruction"

    def __init__(
        self,
        origin,
        *,
        api_key=None,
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
        self.api_key = (
            configured_key("WORKSHOP_INTERNAL_API_KEY")
            if api_key is None
            else validate_key(api_key, name="WORKSHOP_INTERNAL_API_KEY")
        )
        self.origin = origin.rstrip("/")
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
                    self.origin
                    + (
                        "/api/image2cad/v1/"
                        if self.module == "reconstruction"
                        else "/api/text2cad/v1/"
                    )
                    + self.module
                    + "/"
                    + path,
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
                    if response.status_code in PERMANENT_REJECTION_CODES:
                        raise ProviderRejected("Provider rejected the request.")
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
                isinstance(result, dict)
                and type(result.get("code")) is int
                and result["code"] in PERMANENT_REJECTION_CODES
            ):
                raise ProviderRejected("Provider rejected the request.")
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
        except ProviderRejected:
            raise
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
        return self.values["lease_token"]


class CallbackWorkerBase:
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
        self.multi_image_enabled = getattr(service, "multi_image_limits", None) is not None

    async def claim(self):
        token = uuid4()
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
            cfg.update(
                lease_seconds=240,
                heartbeat_seconds=30,
                poll_seconds=60,
                dispatch_grant_window_seconds=45,
                execute_deadline_seconds=40,
            )
            # Upgrade only in-flight legacy records, using original PG clocks.
            # A prior delivering event may have scheduled an unnecessary 15min
            # wait; bring its due_at forward on the first new worker scan.
            legacy = await rows(c, """SELECT e.* FROM workbench.job_execute_log e
                JOIN workbench.generation_jobs j ON j.id=e.job_id
                WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
                AND e.state IN ('running','verifying') AND e.execution_id IS NOT NULL
                AND NOT (e.callback_receipt ? 'timing') FOR UPDATE OF j,e SKIP LOCKED""",scope=self.scope)
            for old in legacy:
                timing = attempt_timing(old,self.scope)
                ledger = {**old["callback_receipt"],"timing":timing}
                if old["state"] == "verifying":
                    end = verify_deadline(timing,old["released_at"] or old["claimed_at"])
                    timing["verifyDeadlineAt"] = end.isoformat()
                else:
                    end = as_time(timing["deadlineAt"])
                await run(c, """UPDATE workbench.job_execute_log SET due_at=least(due_at,:due),
                    callback_receipt=CAST(:ledger AS jsonb) WHERE id=:id""",
                    due=end,ledger=jsonstr(ledger),id=old["id"])
            selected = await row(
                c,
                """SELECT e.id,e.execution_id FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
                AND e.state IN ('dispatching','running','verifying') AND e.due_at<=clock_timestamp()
                AND (e.lease_until IS NULL OR e.lease_until<=clock_timestamp()
                    OR (e.execution_id IS NULL AND e.dispatch_deadline<=clock_timestamp()))
                ORDER BY e.due_at,e.id FOR UPDATE OF j SKIP LOCKED LIMIT 1""",
                scope=self.scope,
            )
            if selected:
                # Granted recovery/verification does not depend on mutable
                # dispatch retry policy; a bad DBA setting must not strand it.
                if selected["execution_id"] is None:
                    try:
                        cfg.update(await job_policy(c))
                    except HTTPException:
                        cfg["invalid_dispatch_policy"] = True
                result = await run(
                    c,
                    """UPDATE workbench.job_execute_log SET lease_token=:token,
                   lease_until=clock_timestamp()+interval '240 seconds',updated_at=clock_timestamp(),updated_by='worker'
                   WHERE id=:id AND state IN ('dispatching','running','verifying') AND due_at<=clock_timestamp()
                   AND (lease_until IS NULL OR lease_until<=clock_timestamp()
                   OR (execution_id IS NULL AND dispatch_deadline<=clock_timestamp()))""",
                    token=token,
                    id=selected["id"],
                )
                if result.rowcount != 1:
                    return None
            else:
                try:
                    cfg.update(await job_policy(c))
                except HTTPException:
                    logging.getLogger(__name__).warning("Invalid generation dispatch policy. Admission paused.")
                    return None
                now = (await row(c, "SELECT clock_timestamp() now"))["now"]
                if any(
                    not r["admission_open"]
                    or (r["cooldown_until"] and r["cooldown_until"] > now)
                    for r in (global_cfg, cfg)
                ):
                    return None
                counts = await row(
                    c,
                    """SELECT count(*) active,
                    count(*) FILTER(WHERE admission_worker_id=:worker) worker_active,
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
                        self.scope == "image_video"
                        and counts["worker_active"] >= cfg["worker_max_active"]
                    )
                ):
                    return None
                selected = await row(
                    c,
                    """SELECT e.id FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
                   JOIN workbench.team_workspaces w ON w.team_id=j.team_id
                   WHERE (CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END)=:scope
                   AND ((NOT :site_frozen AND NOT w.read_only) OR EXISTS(SELECT 1 FROM workbench.user_roles g WHERE g.nt=lower(e.created_by) AND g.role='admin' AND g.priority IN (0,1) FOR SHARE SKIP LOCKED))
                   AND e.state='queued' AND j.input_state='ready' AND e.due_at<=clock_timestamp()
                   AND (:multi_enabled OR NOT (j.source_type='image'
                        AND coalesce(j.input_payload->>'mediaContentType','')='application/zip'))
                   ORDER BY e.due_at,e.id FOR UPDATE OF j SKIP LOCKED FOR SHARE OF w SKIP LOCKED LIMIT 1""",
                    scope=self.scope,
                    site_frozen=site_frozen,
                    multi_enabled=self.multi_image_enabled,
                )
                if not selected:
                    return None
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET state='dispatching',admission_worker_id=:worker,
                admitted_at=clock_timestamp(),lease_token=:token,lease_until=clock_timestamp()+interval '240 seconds',
                dispatch_id=:dispatch,dispatch_deadline=clock_timestamp()+interval '45 seconds',
                callback_receipt='{}'::jsonb,updated_at=clock_timestamp(),updated_by='worker'
                WHERE id=:id AND state='queued'""",
                    worker=self.worker_id,
                    token=token,
                    dispatch=uuid4(),
                    id=selected["id"],
                )
            r = await row(
                c,
                """SELECT e.*,j.source_type,j.input_payload,a.id asset_id,a.format,
             e.reserved_output_keys->>'bucket' bucket,e.reserved_output_keys->>'modelKey' model_key,
             e.reserved_output_keys->'views' preview_keys,e.reserved_output_keys->>'receiptKey' receipt_key
             FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
             JOIN workbench.assets a ON a.attempt_id=e.id WHERE e.id=:id""",
                id=selected["id"],
            )
            return Claim(r, 240, 30, 60, cfg)

    def multi_image_paused(self, claim):
        return (
            not self.multi_image_enabled
            and claim.values["source_type"] == "image"
            and claim.values["input_payload"].get("mediaContentType") == "application/zip"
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

    async def heartbeat(self, claim):
        while True:
            await asyncio.sleep(claim.heartbeat_seconds)
            async with self.db.transaction() as c:
                result = await run(
                    c,
                    """UPDATE workbench.job_execute_log SET lease_until=clock_timestamp()+interval '240 seconds'
                    WHERE id=:id AND lease_token=:token AND lease_until>clock_timestamp()
                    AND state NOT IN ('succeeded','failed')""",
                    id=claim.id,
                    token=claim.fence,
                )
                if not result.rowcount:
                    return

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
                AND lease_token=:token AND lease_until>clock_timestamp() FOR UPDATE""",
                id=claim.id,
                token=claim.fence,
            )
            if current:
                await run(
                    c,
                    """UPDATE workbench.job_execute_log SET state='failed',error_code='DELIVERY_INVALID',error_message=:msg,
                     lease_token=NULL,lease_until=NULL,due_at=NULL,updated_at=clock_timestamp(),updated_by='worker' WHERE id=:id""",
                    id=claim.id,
                    msg=message,
                )
                await run(
                    c,
                    "UPDATE workbench.assets SET state='discarded',updated_at=clock_timestamp(),updated_by='worker' WHERE attempt_id=:id AND state='staging'",
                    id=claim.id,
                )

    async def verify_manifest(self, claim, receipt):
        if not claim.values.get("receipt_key") or set(claim.values["preview_keys"]) != {
            "front",
            "back",
            "left",
            "right",
            "top",
            "bottom",
            "iso",
        }:
            raise InvalidDelivery(
                "Current callback delivery requires a receipt and seven allocated views."
            )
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
                    if not is_zipfile(io.BytesIO(stored.data)):
                        raise InvalidDelivery("Generated URDF delivery is not a ZIP archive.")
                    validated = await asyncio.to_thread(
                        _urdf_package, stored.data, 32 * 1024**2
                    )
                    if validated != stored.data:
                        raise InvalidDelivery("Generated ZIP bytes cannot be rewritten.")
            else:
                await asyncio.to_thread(
                    check_preview,
                    stored.data,
                    require_visible=True,
                )
            manifest[role] = {**item, "etag": stored.etag}
        return manifest

    async def finish(self, claim, manifest):
        material, op = await prepare_source(self.db, self.storage, claim)
        if (claim.values["source_type"] == "image" or (claim.values["source_type"]=="video" and
                claim.values["input_payload"].get("mediaContentType")=="application/zip")) and op is None:
            return False
        committed = False
        try:
            async with self.db.transaction() as c:
                await row(c, "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE", id=claim.values["job_id"])
                current = await row(c, """SELECT *,clock_timestamp() AS now FROM workbench.job_execute_log WHERE id=:id AND state='verifying'
                    AND lease_token=:token AND lease_until>clock_timestamp() FOR UPDATE""", id=claim.id, token=claim.fence)
                if not current:
                    return False
                timing = attempt_timing(current,self.scope)
                if current["now"] >= verify_deadline(timing,current["released_at"] or current["claimed_at"]):
                    return False
                nested = {"model": manifest["model"], "views": {k: v for k, v in manifest.items() if k != "model"},
                          "extras": [], "dependencies": []}
                a = await run(c, """UPDATE workbench.assets SET file_manifest=CAST(:manifest AS jsonb),
                    source_material=CAST(:material AS jsonb),state='pending_review',updated_at=clock_timestamp(),updated_by='worker'
                    WHERE attempt_id=:id AND state='staging'""", id=claim.id, manifest=jsonstr(nested),
                    material=jsonstr(material) if material is not None else None)
                if a.rowcount != 1:
                    raise RuntimeError("Missing staging asset.")
                if op is not None:
                    await commit_keys(c, op, current_keys=source_material_keys(material))
                await run(c, """UPDATE workbench.job_execute_log SET state='succeeded',error_code=NULL,error_message=NULL,
                    lease_token=NULL,lease_until=NULL,due_at=NULL,updated_at=clock_timestamp(),updated_by='worker' WHERE id=:id""", id=claim.id)
            committed = True
            return True
        finally:
            if op is not None and not committed:
                # If COMMIT was uncertain, fail only a still-writing op.
                try:
                    await fail(self.db, op, code="SOURCE_PUBLICATION_FAILED", message="Original source publication did not complete.")
                except Exception:
                    pass

    async def tick(self):
        raise RuntimeError("Use the V2.4 callback worker.")

    async def maintain(self):
        if self.scope == "image_video":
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
                    await asyncio.wait_for(stop.wait(), timeout=60)
                except TimeoutError:
                    pass
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


def check_preview(data, *, require_visible=True):
    try:
        validate_provider_preview(data, require_visible=require_visible)
    except ValueError:
        raise InvalidDelivery("Invalid preview image.") from None
