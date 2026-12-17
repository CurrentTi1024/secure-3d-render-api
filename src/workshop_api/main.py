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
from .routes import catalog, drafts, legacy
from .schemas import MAX_UPLOAD_BYTES
from .store import project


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
        return failure(exc.status_code, exc.detail, status=exc.status_code, headers=exc.headers)

    return public


app = create_app()


@app.middleware("http")
async def no_store(req: Request, call_next):
    size = req.headers.get("content-length", "0")
    if not size.isascii() or not size.isdecimal() or len(size) > 18:
        res = failure(400, "Invalid content length.")
    elif int(size) > MAX_UPLOAD_BYTES + 65536:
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


app.include_router(legacy.router)
app.include_router(catalog.router)
app.include_router(drafts.router)
install(app, editor, project, asset, name_for, worker, path, node)
