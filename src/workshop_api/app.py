"""V2.4 public HTTP application, composed explicitly from verified dependencies.

The earlier phase-one application is not the production entry point.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
from collections.abc import Sequence
from contextlib import asynccontextmanager
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as DBTimeout
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as RoutingError

from .ap_paths import (
    GLOBAL_ADMIN_PATHS,
    PRIVATE_HEALTH_PATHS,
    PRIVATE_LIVE,
    PRIVATE_READY,
    ROLE_PATHS,
    TEAM_PATHS,
)
from .generation_input import validate_unicode_scalars
from .v24_upload_boundary import FIELDS as STRICT_UPLOADS
from .v24_upload_boundary import boundary_from_type, spool_and_forward

_TRANSPORT = frozenset({400, 401, 405, 408, 413, 415, 429, 500, 502, 503, 504})
_SECURITY = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_MULTIPART = {
    "/api/workbench/v1/job/create": 250_000_000,
    "/api/workbench/v1/asset/import": 32 * 1024**2 + 256 * 1024,
    "/api/workbench/v1/library/upload": 32 * 1024**2 + 256 * 1024,
}
_MAX_JSON = 1024 * 1024
JSON_RECEIVE_TIMEOUT_SECONDS = 20
JSON_RECEIVE_QUEUE_SECONDS = 2
_LOG = logging.getLogger("uvicorn.error")


def failure(code, message, *, status=200, headers=None):
    return JSONResponse(
        {"code": code, "message": message, "data": None},
        status_code=status,
        headers={**(headers or {}), **_SECURITY},
    )


def _message(exc):
    return exc.detail if isinstance(exc.detail, str) else "Request could not be completed."


def _unique_object(items):
    obj = {}
    for k, v in items:
        if k in obj:
            raise ValueError("Duplicate JSON key.")
        obj[k] = v
    return obj


def _invalid_constant(_v):
    raise ValueError("Non-finite JSON number.")


def _finite_float(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number.")
    return value


def _strict_json(data):
    value = json.loads(
        data.decode("utf-8", errors="strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_invalid_constant,
        parse_float=_finite_float,
    )
    validate_unicode_scalars(value)
    if type(value) is not dict:
        raise ValueError("Expected JSON object.")
    return value


_WORKSPACE_WRITES = frozenset({
    "/api/workbench/v1/job/create", "/api/workbench/v1/job/text-create", "/api/workbench/v1/job/retry", "/api/workbench/v1/job/decide",
    "/api/workbench/v1/asset/import", "/api/workbench/v1/asset/rename", "/api/workbench/v1/asset/delete", "/api/workbench/v1/editor/save",
    "/api/workbench/v1/editor/open", "/api/workbench/v1/editor/frame",
    "/api/workbench/v1/editor/surface-cut-source", "/api/workbench/v1/editor/surface-cut-preview",
    "/api/workbench/v1/editor/surface-cut-apply",
})
_SHARED_WRITES = frozenset({
    "/api/workbench/v1/config/upsert", "/api/workbench/v1/config/delete", "/api/workbench/v1/runtime/update",
    "/api/workbench/v1/library/upload", "/api/workbench/v1/library/reference", "/api/workbench/v1/library/visibility",
    "/api/workbench/v1/library/update", "/api/workbench/v1/library/delete",
    "/api/workbench/v1/library/display-prepare",
})


class WorkbenchBoundary:
    """Count actual bytes; authenticate before multipart body parsing/spooling."""

    def __init__(self, app, *, origin, identity, routes=(), callback_keys=None):
        self.app, self.origin, self.identity = app, origin, identity
        self.routes = frozenset(routes)
        self.callback_keys = callback_keys
        # Local per-process admission for large request spooling. No AI job quota here.
        self.spool_slots = asyncio.Semaphore(2)
        # Body slots are released before handlers run (including long prompt checks).
        # A busy public reader cannot starve the separate private callback body lane.
        self.json_slots = asyncio.BoundedSemaphore(16)
        self.callback_body_slots = asyncio.BoundedSemaphore(4)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id, start = uuid4().hex, perf_counter()
        path = scope.get("path", "")
        route = path if path in self.routes else "unmatched"
        state = scope.setdefault("state", {})
        status = None

        async def observed_send(event):
            nonlocal status
            if event["type"] == "http.response.start":
                status = event["status"]
                outgoing = MutableHeaders(scope=event)
                outgoing["X-Request-Id"] = request_id
            await send(event)

        try:
            await self.dispatch(scope, receive, observed_send)
        except Exception as exc:
            # Unexpected dependency/handler failures still use the same envelope.
            # Do not log exception messages, request data, tokens, names or query strings.
            if status is not None:
                raise  # A streaming response cannot be replaced after headers.
            _LOG.error(
                "workshop_api unexpected_failure request_id=%s type=%s",
                request_id,
                type(exc).__name__,
            )
            state["workbench_business_code"] = 500
            await failure(500, "The service could not complete the request.", status=500)(
                scope, receive, observed_send
            )
        finally:
            _LOG.info(
                "workshop_api request_id=%s route=%s http_status=%s business_code=%s duration_ms=%.1f",
                request_id,
                route,
                status or 0,
                state.get("workbench_business_code", 0 if status == 200 else (status or 0)),
                (perf_counter() - start) * 1000,
            )

    async def dispatch(self, scope, receive, send):
        headers = Headers(scope=scope)
        path = scope.get("path", "")
        state = scope.setdefault("state", {})

        async def protected_send(event):
            if event["type"] == "http.response.start":
                outbound = MutableHeaders(scope=event)
                for k, v in _SECURITY.items():
                    outbound[k] = v
            await send(event)

        async def reject(code, message, *, transport=True, extra=None):
            state["workbench_business_code"] = code
            await failure(code, message, status=code if transport else 200, headers=extra)(
                scope, receive, protected_send
            )

        # Private infrastructure GET: no browser credentials, no business body.
        if path in PRIVATE_HEALTH_PATHS:
            if scope["method"] != "GET":
                return await reject(405, "Method Not Allowed.")
            if scope.get("query_string"):
                return await reject(400, "Health probes take no query parameters.")
            if headers.getlist("content-length") not in ([], ["0"]) or headers.getlist("transfer-encoding"):
                return await reject(400, "Health probes take no request body.")
            if any(headers.getlist(k) for k in ("origin","sec-fetch-site","cookie","authorization","x-forwarded-user")):
                return await reject(403, "Private health probe access required.")
            return await self.app(scope, receive, protected_send)
        if scope["method"] != "POST":
            return await reject(405, "Method Not Allowed.")
        if not path.startswith("/api/workbench/v1/"):
            return await reject(404, "Not Found.")
        if scope.get("query_string"):
            return await reject(400, "Business request parameters must be in the POST body.")
        private_callback = path == "/api/workbench/v1/internal/job-callback"
        if private_callback:
            source_scope = (
                self.callback_keys.resolve(scope, headers)
                if path in self.routes and self.callback_keys is not None
                else None
            )
            if source_scope is None:
                return await reject(403, "Private callback access required.")
            state["v24_callback_source"] = source_scope
        else:
            if headers.getlist("origin") not in ([], [self.origin]) or headers.getlist(
                "sec-fetch-site"
            ) not in ([], ["same-origin"], ["none"]):
                return await reject(403, "Unauthorized request origin.")
            authorization = headers.getlist("authorization")
            if (
                len(authorization) != 1
                or not authorization[0].startswith("Bearer ")
                or not 8 < len(authorization[0]) <= 8192
            ):
                return await reject(401, "Authentication is required.")
            try:
                principal = await self.identity.resolve(Request(scope, receive))
            except HTTPException as exc:
                return await reject(
                    exc.status_code,
                    _message(exc),
                    transport=exc.status_code in _TRANSPORT,
                    extra=exc.headers,
                )
            except (DBAPIError, DBTimeout, OSError, TimeoutError):
                return await reject(503, "Authentication service is temporarily unavailable.")
            if principal is None:
                return await reject(401, "Authentication is required.")
            state["workbench_principal"] = principal
            # Context is the only public route for a verified but ineligible actor.
            # Reject before reading/spooling any body; private callbacks and readiness
            # use their independent authentication above.
            if path in ROLE_PATHS and not principal.is_super_admin:
                return await reject(403, "Super administrator access is required.", transport=False)
            if path in TEAM_PATHS and (not principal.is_admin or principal.role != "admin" or principal.priority not in (0, 1)):
                return await reject(403, "Administrator access is required.", transport=False)
            if path not in GLOBAL_ADMIN_PATHS and path != "/api/workbench/v1/access/context" and (
                not principal.team_id or not principal.can_read
            ):
                return await reject(403, "No eligible workspace.", transport=False)
            if path in _WORKSPACE_WRITES and not principal.can_edit:
                return await reject(403, "This workspace is read-only.", transport=False)
            if path in _SHARED_WRITES and getattr(principal, "global_read_only", False) and not principal.is_admin:
                return await reject(403, "The workshop is read-only.", transport=False)

        if headers.getlist("content-encoding") not in ([], ["identity"]):
            return await reject(415, "Compressed requests are not supported.")
        types = headers.getlist("content-type")
        multipart = path in _MULTIPART
        if len(types) != 1:
            return await reject(415, "A valid Content-Type is required.")
        media = types[0].split(";", 1)[0].strip().lower()
        if (
            multipart
            and (media != "multipart/form-data" or "boundary=" not in types[0].lower())
            or not multipart
            and media != "application/json"
        ):
            return await reject(415, "Unsupported request Content-Type.")
        declared = headers.getlist("content-length")
        if declared and headers.getlist("transfer-encoding"):
            return await reject(400, "Conflicting HTTP body framing.")
        if declared and (
            len(declared) != 1
            or len(declared[0]) > 12
            or not declared[0].isascii()
            or not declared[0].isdecimal()
        ):
            return await reject(400, "Invalid content length.")
        limit = 64 * 1024 if private_callback else _MULTIPART.get(path, _MAX_JSON)
        length = int(declared[0]) if declared else None
        if length is not None and length > limit:
            return await reject(413, "Request body is too large.")

        upload_boundary = None
        if path in STRICT_UPLOADS:
            upload_boundary = boundary_from_type(types[0])
            if upload_boundary is None:
                return await reject(415, "Invalid multipart Content-Type or boundary.")
            if headers.getlist("transfer-encoding") not in ([], ["chunked"]):
                return await reject(400, "Invalid transfer encoding.")

        count = 0

        async def limited_receive():
            nonlocal count
            event = await receive()
            if event["type"] == "http.request":
                count += len(event.get("body", b""))
                if count > limit:
                    state["workbench_body_limited"] = 413
                    raise HTTPException(413, "Request body is too large.")
                if length is not None and (
                    count > length or (not event.get("more_body", False) and count != length)
                ):
                    state["workbench_body_limited"] = 400
                    raise HTTPException(400, "Invalid content length.")
            return event

        if multipart:
            try:
                async with asyncio.timeout(2):
                    await self.spool_slots.acquire()
            except TimeoutError:
                return await reject(429, "Upload capacity is busy.", extra={"Retry-After": "2"})
            try:
                if upload_boundary is not None:
                    try:
                        return await spool_and_forward(
                            path=path,
                            boundary=upload_boundary,
                            receive=limited_receive,
                            reject=reject,
                            forward=lambda replay: self.app(scope, replay, protected_send),
                        )
                    except HTTPException as exc:
                        return await reject(exc.status_code, _message(exc))
                return await self.app(scope, limited_receive, protected_send)
            finally:
                self.spool_slots.release()

        body = bytearray()
        body_slots = self.callback_body_slots if private_callback else self.json_slots
        try:
            async with asyncio.timeout(JSON_RECEIVE_QUEUE_SECONDS):
                await body_slots.acquire()
        except TimeoutError:
            return await reject(
                429, "Request body capacity is busy.", extra={"Retry-After": "2"}
            )
        try:
            async with asyncio.timeout(JSON_RECEIVE_TIMEOUT_SECONDS):
                while True:
                    event = await limited_receive()
                    if event["type"] == "http.disconnect":
                        return
                    body.extend(event.get("body", b""))
                    if not event.get("more_body", False):
                        break
            _strict_json(body)
        except TimeoutError:
            return await reject(408, "Request body timed out.")
        except HTTPException as exc:
            return await reject(exc.status_code, _message(exc))
        except (UnicodeError, json.JSONDecodeError):
            return await reject(400, "Malformed JSON request.")
        except (ValueError, RecursionError):
            return await reject(
                422,
                "Invalid request parameters. Check the format and value ranges.",
                transport=False,
            )
        finally:
            body_slots.release()

        pending = True

        async def replay():
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, protected_send)


def identity_dependency(identity):
    async def resolve_identity(request: Request):
        if hasattr(request.state, "workbench_principal"):
            return request.state.workbench_principal
        return await identity.resolve(request)

    return resolve_identity


def _fixture_lan_ipv4(host):
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return False
    return any(
        address in ipaddress.IPv4Network(network)
        for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )


def create_workbench_app(
    db,
    *,
    origin,
    identity,
    routers: Sequence[APIRouter],
    resources=(),
    readiness_checker=None,
    probe_checker=None,
    callback_keys=None,
    allow_fixture_lan_http=False,
) -> FastAPI:
    """Build from injected identity, database and storage. Refuse mismatched DB at startup."""
    url = urlsplit(origin)
    if (
        origin != f"{url.scheme}://{url.netloc}"
        or not url.hostname
        or url.username
        or url.password
        or url.scheme not in ("http", "https")
        or url.scheme == "http"
        and url.hostname not in ("127.0.0.1", "::1", "localhost")
        and not (allow_fixture_lan_http and _fixture_lan_ipv4(url.hostname))
    ):
        raise ValueError(
            "A trusted HTTPS website origin or explicitly isolated test HTTP origin is required."
        )

    @asynccontextmanager
    async def lifespan(_):
        try:
            await db.check_schema()
            if readiness_checker is not None:
                await readiness_checker()
            yield
        finally:
            for resource in reversed(tuple(resources)):
                await resource.aclose()
            await db.dispose()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    registered = {route.path for router in routers for route in router.routes}
    registered.update(PRIVATE_HEALTH_PATHS)
    app.add_middleware(
        WorkbenchBoundary,
        origin=origin,
        identity=identity,
        routes=registered,
        callback_keys=callback_keys,
    )

    @app.exception_handler(RequestValidationError)
    async def invalid(request, _exc):
        limited = getattr(request.state, "workbench_body_limited", None)
        request.state.workbench_business_code = limited or 422
        if limited is not None:
            return failure(
                limited, "Request body exceeded its limit or length.", status=limited
            )
        return failure(422, "Invalid request parameters. Check the format and value ranges.")

    @app.exception_handler(HTTPException)
    async def business(request, exc):
        code = getattr(request.state, "workbench_body_limited", exc.status_code)
        request.state.workbench_business_code = code
        return failure(
            code, _message(exc), status=code if code in _TRANSPORT else 200, headers=exc.headers
        )

    @app.exception_handler(RoutingError)
    async def routing(request, exc):
        code = getattr(request.state, "workbench_body_limited", exc.status_code)
        request.state.workbench_business_code = code
        return failure(code, _message(exc), status=code, headers=exc.headers)

    @app.exception_handler(DBTimeout)
    @app.exception_handler(DBAPIError)
    @app.exception_handler(OSError)
    @app.exception_handler(TimeoutError)
    async def unavailable(request, _exc):
        request.state.workbench_business_code = 503
        return failure(503, "The service is temporarily unavailable.", status=503)

    @app.get(PRIVATE_LIVE, include_in_schema=False)
    async def live():
        return {"code": 0, "message": "Success", "data": {"alive": True}}

    @app.get(PRIVATE_READY, include_in_schema=False)
    async def ready():
        try:
            async with asyncio.timeout(3):
                if probe_checker is not None:
                    await probe_checker()
                else:
                    await db.check_schema()  # Explicit test/application composition fallback.
        except Exception:
            return failure(503, "The service is not ready.", status=503)
        return {"code": 0, "message": "Success", "data": {"ready": True}}

    for router in routers:
        app.include_router(router)
    return app
