"""Only public boundary for the editor. Internal worker never receives browser URLs."""

from http import HTTPStatus

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as RoutingError

from .assets import asset, name_for, node, path
from .auth import editor
from .generation import install
from .render_client import worker
from .routes import catalog, drafts, legacy, library_taxonomy
from .schemas import MAX_UPLOAD_BYTES
from .store import StorageUnavailable, project

# Count delivered bytes on JSON routes even when the transport cannot advertise a length.
# Multipart parsing is streamed separately; deploy behind an ingress limits policy, and retain
# per-file validation in the upload handler.
MAX_BODY_BYTES = MAX_UPLOAD_BYTES + 65536


class JsonBodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/api/upload":
            await self.app(scope, receive, send)
            return

        size = 0

        async def limited_receive():
            nonlocal size
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > MAX_BODY_BYTES:
                    # FastAPI maps receive failures inside body processing to routing HTTP 400.
                    # Preserve the actual size-limit result in the shared exception handler.
                    scope.setdefault("state", {})["workshop_body_limited"] = True
                    raise HTTPException(413, "Request body is too large.")
            return message

        await self.app(scope, limited_receive, send)


class Success(JSONResponse):
    def render(self, content):
        return super().render({"code": 0, "message": "Success", "data": content})


def failure(code, message, *, status=200, headers=None):
    return JSONResponse(
        {"code": code, "message": message, "data": None}, status_code=status, headers=headers
    )


def create_app():
    public = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, default_response_class=Success
    )

    @public.exception_handler(RequestValidationError)
    async def invalid(req, exc):
        return failure(422, "Invalid request parameters. Check the format and value ranges.")

    @public.exception_handler(StorageUnavailable)
    async def unavailable(req, exc):
        return failure(503, "Project storage is temporarily unavailable.")

    @public.exception_handler(HTTPException)
    async def business(req, exc):
        # Explicit application failures. Authentication is a transport-level exception.
        status = 401 if exc.status_code == 401 else 200
        return failure(
            exc.status_code,
            exc.detail or HTTPStatus(exc.status_code).phrase,
            status=status,
            headers=exc.headers,
        )

    @public.exception_handler(RoutingError)
    async def routing(req, exc):
        if getattr(req.state, "workshop_body_limited", False):
            return failure(413, "Request body is too large.")
        return failure(exc.status_code, exc.detail, status=exc.status_code, headers=exc.headers)

    return public


app = create_app()


@app.middleware("http")
async def no_store(req: Request, call_next):
    size = req.headers.get("content-length", "0")
    if not size.isascii() or not size.isdecimal() or len(size) > 18:
        res = failure(400, "Invalid content length.")
    elif int(size) > MAX_BODY_BYTES:
        res = failure(413, "The file exceeds the 32 MiB upload limit.")
    elif req.method != "GET" and (
        req.headers.get("sec-fetch-site", "same-origin") not in ("none", "same-origin")
        or req.headers.get("x-workshop") != "1"
    ):
        res = failure(401, "Unauthorized request origin.", status=401)
    else:
        res = await call_next(req)
    res.headers["Cache-Control"] = "private, no-store"
    res.headers["X-Content-Type-Options"] = "nosniff"
    return res


app.add_middleware(JsonBodyLimit)
app.include_router(legacy.router)
app.include_router(catalog.router)
app.include_router(drafts.router)
app.include_router(library_taxonomy.router)
install(app, editor, project, asset, name_for, worker, path, node)
