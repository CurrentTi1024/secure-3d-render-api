"""Explicit V2.4 public Workshop generation routes; no implicit identity."""

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from python_multipart.exceptions import MultipartParseError
from sqlalchemy.exc import DBAPIError
from starlette.requests import ClientDisconnect

from .generation_input import MultipartInput, strict_json, strict_uuid
from .generation_service import PHASES, VIEWS, GenerationService, Scope


def ok(data):
    return {"code": 0, "message": "Success", "data": data}


def invalid():
    return HTTPException(422, "Invalid request parameters. Check the format and value ranges.")


def fields(body, required, optional=()):
    if (
        not isinstance(body, dict)
        or not set(required) <= set(body)
        or set(body) - set(required) - set(optional)
    ):
        raise invalid()
    return body


def bounded(v, lo, hi):
    if type(v) is not int or not lo <= v <= hi:
        raise invalid()
    return v


def job_id(v):
    try:
        if not isinstance(v, str):
            raise ValueError()
        return UUID(v)
    except ValueError:
        raise invalid() from None


async def json_body(request):
    try:
        return strict_json(await request.body())
    except HTTPException:
        raise HTTPException(400, "Invalid JSON request.") from None


def generation_router(
    service: GenerationService, resolve_identity: Callable[..., Awaitable]
):
    router = APIRouter(prefix="/api/workbench/v1/job")

    async def scope(request, write=False):
        principal = await resolve_identity(request)
        if principal is None:
            raise HTTPException(401, "Authentication required.")
        if not principal.team_id:
            raise HTTPException(422, "Select a workspace.")
        if not principal.can_read or (write and not principal.can_edit):
            raise HTTPException(403, "Workspace access is not permitted.")
        return Scope(
            principal.nt,
            principal.team_id,
            principal.can_edit,
            principal.is_admin,
            principal.explicit_workspace,
            principal.owns_active_team,
            principal.admin_role_create_time,
            principal.actor_user_id,
        )

    async def refresh(request, write=False):
        if hasattr(request.state, "workbench_principal"):
            delattr(request.state, "workbench_principal")
        return await scope(request, write)

    @router.post("/create")
    async def create(request: Request):
        member = await scope(request, True)
        try:
            await asyncio.wait_for(service.upload_slots.acquire(), timeout=1)
        except TimeoutError:
            raise HTTPException(429, "Upload capacity is full.") from None
        parser = None
        reservation = None
        try:
            media = await service.media_policy()
            parser = MultipartInput(
                request.headers.get("content-type", ""), spool_dir=service.spool_dir,
                multi_image_limits=media.multi_limits(),
                image_max_bytes=media.image_max_bytes,
            )
            async with asyncio.timeout(180):
                async for chunk in request.stream():
                    # Limit the work per parser step even if a gateway delivers a giant frame.
                    for offset in range(0, len(chunk), 1024 * 1024):
                        parser.feed(chunk[offset : offset + 1024 * 1024])
                        if parser.meta is not None and reservation is None:
                            reservation = await service.reserve_upload(member, parser.meta)
            parser.finish()
            if reservation is None:
                raise invalid()
            # The file remains owned until all validation/storage operations complete.
            task = asyncio.create_task(
                service.finish_upload(
                    member,
                    reservation,
                    parser.meta,
                    parser.file,
                    parser.size,
                    reauthorize=lambda: refresh(request, True),
                    multi_files=parser.files if parser.meta.image_bundle else None,
                )
            )
            try:
                return ok(await asyncio.shield(task))
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
        except (
            HTTPException,
            MultipartParseError,
            ClientDisconnect,
            TimeoutError,
            OSError,
            DBAPIError,
            ValueError,
        ) as exc:
            try:
                await service.upload_fail(
                    reservation, "UPLOAD_INTERRUPTED", "Upload was interrupted or invalid."
                )
            except (OSError, DBAPIError, TimeoutError):
                pass
            if isinstance(exc, HTTPException):
                raise
            if isinstance(exc, (MultipartParseError, ValueError)):
                raise invalid() from None
            if isinstance(exc, ClientDisconnect):
                raise HTTPException(400, "Upload disconnected.") from None
            if isinstance(exc, TimeoutError):
                raise HTTPException(504, "Upload timed out.") from None
            raise HTTPException(503, "Upload could not be completed.") from None
        finally:
            if parser is not None:
                parser.close()
            service.upload_slots.release()

    @router.post("/text-create")
    async def text_create(request: Request):
        member = await scope(request, True)
        raw = await json_body(request)
        if isinstance(raw, dict) and ("messages" in raw or "conversationId" in raw):
            body = fields(raw, ("conversationId", "requestId", "name", "messages"), ("locale",))
            if "locale" in body and body["locale"] is None:
                raise invalid()
            return ok(
                await service.create_text_interview(
                    member,
                    strict_uuid(body["conversationId"]),
                    strict_uuid(body["requestId"]),
                    body["name"],
                    body["messages"],
                    locale=body.get("locale"),
                    reauthorize=lambda: refresh(request, True),
                )
            )
        # Final prompt submission is distinct from the stateless quality-check round.
        body = fields(raw, ("requestId", "name", "prompt"), ("options", "locale"))
        if ("options" in body and body["options"] is None) or (
            "locale" in body and body["locale"] is None
        ):
            raise invalid()
        return ok(
            await service.create_text(
                member,
                strict_uuid(body["requestId"]),
                body["name"],
                body["prompt"],
                body.get("options"),
                locale=body.get("locale"),
                reauthorize=lambda: refresh(request, True),
            )
        )

    @router.post("/list")
    async def list_jobs(request: Request):
        member = await scope(request)
        body = fields(
            await json_body(request), ("page", "pageSize"), ("keyword", "sourceType", "phase")
        )
        page = bounded(body["page"], 1, 1_000_000)
        page_size = bounded(body["pageSize"], 1, 36)
        keyword = body.get("keyword")
        source = body.get("sourceType")
        phase = body.get("phase")
        if (
            (
                "keyword" in body
                and (
                    not isinstance(keyword, str)
                    or len(keyword) > 128
                    or any(
                        ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF or ord(ch) == 127
                        for ch in keyword
                    )
                )
            )
            or (
                "sourceType" in body and source not in ("image", "video", "image_video", "text")
            )
            or ("phase" in body and phase not in PHASES)
        ):
            raise invalid()
        keyword = (keyword.strip() or None) if keyword is not None else None
        return ok(await service.list_jobs(member, page, page_size, keyword, source, phase))

    @router.post("/detail")
    async def detail(request: Request):
        member = await scope(request)
        body = fields(await json_body(request), ("jobId",))
        return ok(await service.detail(member, job_id(body["jobId"])))

    @router.post("/retry")
    async def retry(request: Request):
        member = await scope(request, True)
        body = fields(await json_body(request), ("jobId", "requestId", "expectedAttemptNo"))
        return ok(
            await service.retry(
                member,
                job_id(body["jobId"]),
                strict_uuid(body["requestId"]),
                bounded(body["expectedAttemptNo"], 1, 2147483647),
                reauthorize=lambda: refresh(request, True),
            )
        )

    @router.post("/delete")
    async def delete_job(request: Request):
        member = await scope(request, True)
        body = fields(await json_body(request), ("jobId", "expectedAttemptNo", "expectedPhase"))
        if body["expectedPhase"] not in ("upload_failed", "failed", "pending_review", "saved", "discarded"):
            raise invalid()
        return ok(await service.remove_task(member, job_id(body["jobId"]),
                                            bounded(body["expectedAttemptNo"], 0, 2147483647), body["expectedPhase"]))

    @router.post("/cancel")
    async def cancel_job(request: Request):
        member = await scope(request, True)
        body = fields(await json_body(request), ("jobId", "expectedAttemptNo", "expectedPhase"))
        if body["expectedPhase"] != "queued":
            raise invalid()
        return ok(await service.remove_task(member, job_id(body["jobId"]),
                                            bounded(body["expectedAttemptNo"], 1, 2147483647), body["expectedPhase"], cancel=True))

    @router.post("/preview")
    async def preview(request: Request):
        member = await scope(request)
        body = fields(await json_body(request), ("jobId", "attemptNo", "view"))
        if body["view"] not in VIEWS:
            raise invalid()
        png = await service.preview(
            member,
            job_id(body["jobId"]),
            bounded(body["attemptNo"], 1, 2147483647),
            body["view"],
            reauthorize=lambda: refresh(request),
        )
        return Response(
            png,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.post("/decide")
    async def decide(request: Request):
        member = await scope(request, True)
        body = fields(
            await json_body(request), ("jobId", "attemptNo", "requestId", "action"), ("name",)
        )
        if body["action"] not in ("save", "discard") or (
            "name" in body
            and (body["action"] == "discard" or not isinstance(body["name"], str))
        ):
            raise invalid()
        return ok(
            await service.decide(
                member,
                job_id(body["jobId"]),
                bounded(body["attemptNo"], 1, 2147483647),
                strict_uuid(body["requestId"]),
                body["action"],
                body.get("name"),
            )
        )

    return router
