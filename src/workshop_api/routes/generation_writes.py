"""Explicitly mounted staged generation writes. No implicit admin or upstream transport."""
import hashlib
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy import select

from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import team_workspaces
from workshop_api.generation_queue import GenerationQueue, QueueConflict

from .generation_reads import ReadBody, Source, _ok

_PREFIXES = re.compile(r"^(?:SINGLE-)+", re.IGNORECASE)


@dataclass(frozen=True)
class VerifiedEditor:
    event_id: str
    actor_id: str
    default_team_id: str | None
    editable_team_ids: frozenset[str]


class SubmitBody(ReadBody):
    clientRequestId: UUID
    sourceType: Source
    modelName: Annotated[str, Field(min_length=1, max_length=200)]
    prompt: Annotated[str, Field(min_length=1, max_length=16_000)] | None = None


class RetryBody(ReadBody):
    jobId: UUID
    expectedAttempt: Annotated[int, Field(strict=True, ge=1, le=2_147_483_646)]


def _model_name(raw: str) -> str:
    suffix = _PREFIXES.sub("", unicodedata.normalize("NFC", raw).strip()).strip()
    if (not suffix or len(suffix) > 120 or suffix in {".", ".."}
            or any(c in "/\\\\:" or unicodedata.category(c).startswith("C") for c in suffix)):
        raise HTTPException(422, "Enter a valid model name.")
    return f"SINGLE-{suffix}"


def generation_editor_scope(
    db: AsyncDatabase, verified_editor: Callable[..., Awaitable[VerifiedEditor | None]]
):
    async def scope(
        identity: VerifiedEditor | None = Depends(verified_editor),
        team_id: str | None = Query(None, alias="teamId", min_length=1, max_length=128),
    ) -> tuple[UUID, str]:
        if not isinstance(identity, VerifiedEditor) or not (
            identity.event_id and identity.actor_id and len(identity.actor_id) <= 256
        ):
            raise HTTPException(401, "Authentication required.")
        team = identity.default_team_id
        if (not team or team not in identity.editable_team_ids
                or (team_id is not None and team_id != team)):
            raise HTTPException(403, "Team write is not permitted.")
        w = team_workspaces.c
        async with db.transaction() as conn:
            workspace = await conn.scalar(select(w.id).where(
                w.event_id == identity.event_id, w.official_team_id == team
            ))
        if workspace is None:
            raise HTTPException(404, "Team workspace not found.")
        return workspace, identity.actor_id

    return scope


def generation_write_router(
    db: AsyncDatabase, verified_editor: Callable[..., Awaitable[VerifiedEditor | None]]
) -> APIRouter:
    router = APIRouter(prefix="/api/generation/v1")
    queue = GenerationQueue(db)
    scope = generation_editor_scope(db, verified_editor)

    @router.post("/submit")
    async def submit(body: SubmitBody, editor: tuple[UUID, str] = Depends(scope)):
        if body.sourceType != "text":
            raise HTTPException(422, "Image/video generation upload is not available yet.")
        prompt = (body.prompt or "").strip()
        if not prompt or any(unicodedata.category(c) == "Cs" or c == "\x00" for c in prompt):
            raise HTTPException(422, "Enter a valid generation prompt.")
        payload = {"modelName": _model_name(body.modelName), "prompt": prompt}
        canonical = json.dumps(
            {"version": 1, "sourceType": body.sourceType, "input": payload},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        workspace, actor = editor
        try:
            job = await queue.enqueue(
                workspace_id=workspace, actor=actor, request_id=body.clientRequestId,
                fingerprint=hashlib.sha256(canonical).hexdigest(),
                source_type=body.sourceType, payload=payload,
            )
        except QueueConflict as exc:
            raise HTTPException(409, "Request ID is already associated with different input.") from exc
        return _ok({"jobId": job})

    @router.post("/retry")
    async def retry(body: RetryBody, editor: tuple[UUID, str] = Depends(scope)):
        try:
            attempt = await queue.retry(
                workspace_id=editor[0], job_id=body.jobId, expected_attempt=body.expectedAttempt,
            )
        except QueueConflict as exc:
            raise HTTPException(409, "Generation attempt is unavailable or ineligible for retry.") from exc
        return _ok({"jobId": body.jobId, "attemptNo": attempt})

    return router
