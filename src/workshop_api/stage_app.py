"""Opt-in PostgreSQL application composition; no module-level application or identity."""
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from http import HTTPStatus
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as DBTimeout
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as RoutingError

from .db import AsyncDatabase
from .routes.generation_reads import VerifiedReader, generation_read_router
from .routes.generation_writes import VerifiedEditor, generation_write_router
from .stage_multipart import (
    MAX_MULTIPART_BYTES,
    ROBOT_UPLOAD_PATH,
    TEAM_IMPORT_PATH,
    MultipartUploadBoundary,
)

MAX_JSON_BYTES = 64 * 1024
_RESPONSE_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_TRANSPORT = frozenset({401, 413, 415, 429, 500, 502, 503, 504})


def _failure(code, message, *, status=200, headers=None):
    return JSONResponse(
        {"code": code, "message": message, "data": None},
        status_code=status, headers={**(headers or {}), **_RESPONSE_HEADERS},
    )


class _StageBoundary:
    """Origin/CSRF plus actual counted bytes, including chunked POST requests."""

    def __init__(self, app, *, origin, multipart_paths):
        self.app = app
        self.origin = origin
        self.multipart_paths = multipart_paths
        self.multipart = MultipartUploadBoundary() if multipart_paths else None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)

        async def no_cache(event):
            if event["type"] == "http.response.start":
                outbound = MutableHeaders(scope=event)
                for key, value in _RESPONSE_HEADERS.items():
                    outbound[key] = value
            await send(event)

        async def reject(code, message):
            await _failure(code, message, status=code)(scope, receive, no_cache)

        if scope["method"] != "POST":
            await reject(405, "Method Not Allowed")
            return
        if (
            headers.getlist("x-workshop") != ["1"]
            or headers.getlist("origin") not in ([], [self.origin])
            or headers.getlist("sec-fetch-site") not in ([], ["none"], ["same-origin"])
        ):
            await reject(401, "Unauthorized request origin.")
            return
        types = headers.getlist("content-type")
        multipart = self.multipart if scope["path"] in self.multipart_paths else None
        boundary = None
        if multipart is not None:
            boundary = multipart.boundary(types)
            if boundary is None or headers.getlist("content-encoding") not in ([], ["identity"]):
                await reject(415, "Content-Type must be uncompressed multipart/form-data with a boundary.")
                return
        elif len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
            await reject(415, "Content-Type must be application/json.")
            return
        declared = headers.getlist("content-length")
        if declared and (
            len(declared) != 1 or len(declared[0]) > 12 or not declared[0].isascii()
            or not declared[0].isdecimal()
        ):
            await reject(400, "Invalid content length.")
            return
        limit = MAX_MULTIPART_BYTES if multipart is not None else MAX_JSON_BYTES
        if declared and int(declared[0]) > limit:
            await reject(413, "Request body is too large.")
            return
        if multipart is not None:
            async def forward(replay):
                await self.app(scope, replay, no_cache)

            await multipart.handle(scope["path"], boundary, int(declared[0]) if declared else None,
                                   receive, reject, forward)
            return
        body = bytearray()
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            part = event.get("body", b"")
            if len(body) + len(part) > MAX_JSON_BYTES:
                await reject(413, "Request body is too large.")
                return
            body.extend(part)
            if not event.get("more_body", False):
                break
        if declared and int(declared[0]) != len(body):
            await reject(400, "Invalid content length.")
            return
        pending = True

        async def replay():
            nonlocal pending
            if not pending:
                return await receive()
            pending = False
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, no_cache)


def create_stage_app(
    db: AsyncDatabase, *, origin: str,
    verified_reader: Callable[..., Awaitable[VerifiedReader | None]],
    verified_editor: Callable[..., Awaitable[VerifiedEditor | None]],
    additional_routers: Sequence[APIRouter] = (),
    enable_robot_upload: bool = False,
    enable_team_import: bool = False,
) -> FastAPI:
    """Own the injected database for this app's lifetime; never run migrations automatically."""
    parts = urlsplit(origin)
    if (
        parts.scheme not in {"http", "https"} or not parts.hostname
        or origin != f"{parts.scheme}://{parts.netloc}"
        or parts.username is not None or parts.password is not None
        or (parts.scheme == "http" and parts.hostname not in {"127.0.0.1", "::1", "localhost"})
    ):
        raise ValueError("Explicit HTTPS origin or isolated HTTP loopback origin is required.")

    @asynccontextmanager
    async def lifespan(_app):
        try:
            await db.check_schema()
            yield
        finally:
            await db.dispose()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    paths = frozenset(path for enabled, path in (
        (enable_robot_upload, ROBOT_UPLOAD_PATH), (enable_team_import, TEAM_IMPORT_PATH),
    ) if enabled)
    app.add_middleware(_StageBoundary, origin=origin, multipart_paths=paths)

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, _exc: RequestValidationError):
        return _failure(422, "Invalid request parameters. Check the format and value ranges.")

    @app.exception_handler(HTTPException)
    async def business(_request: Request, exc: HTTPException):
        msg = exc.detail if isinstance(exc.detail, str) else "Request could not be completed."
        return _failure(
            exc.status_code, msg, status=exc.status_code if exc.status_code in _TRANSPORT else 200,
            headers=exc.headers,
        )

    @app.exception_handler(RoutingError)
    async def routing(_request: Request, exc: RoutingError):
        return _failure(exc.status_code, HTTPStatus(exc.status_code).phrase,
                        status=exc.status_code, headers=exc.headers)

    @app.exception_handler(DBTimeout)
    async def db_timeout(_request: Request, _exc: DBTimeout):
        return _failure(503, "Database is temporarily unavailable.", status=503)

    @app.exception_handler(DBAPIError)
    async def db_error(_request: Request, exc: DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if exc.connection_invalidated or (
            isinstance(sqlstate, str) and (sqlstate.startswith("08") or sqlstate in {
                "55P03", "57014", "57P01", "57P02", "57P03",
            })
        ):
            return _failure(503, "Database is temporarily unavailable.", status=503)
        raise exc

    @app.exception_handler(Exception)
    async def unexpected(_request: Request, _exc: Exception):
        return _failure(500, "Request could not be completed.", status=500)

    @app.post("/api/system/v1/ready")
    async def readiness():
        try:
            await db.check_schema()
        except (DBAPIError, DBTimeout, RuntimeError, OSError):
            return _failure(503, "Service is not ready.", status=503)
        return {"code": 0, "message": "Success", "data": {"ready": True}}

    routers = (
        generation_read_router(db, verified_reader), generation_write_router(db, verified_editor),
        *additional_routers,
    )
    seen = {"/api/system/v1/ready"}
    for router in routers:
        for route in router.routes:
            path, methods = getattr(route, "path", ""), getattr(route, "methods", None)
            if not path.startswith("/api/") or methods != {"POST"} or path in seen:
                raise ValueError("Stage API routes must be unique, flat POST endpoints.")
            seen.add(path)
        app.include_router(router)
    if enable_robot_upload and ROBOT_UPLOAD_PATH not in seen:
        raise ValueError("Robot Library upload must be mounted before enabling multipart.")
    if enable_team_import and TEAM_IMPORT_PATH not in seen:
        raise ValueError("Team model import must be mounted before enabling multipart.")
    return app
