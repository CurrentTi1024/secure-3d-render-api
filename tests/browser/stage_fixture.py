"""Test-only subprocess for loopback Chromium integration; not a deployment entry point."""
import asyncio
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import uvicorn
from PIL import Image
from sqlalchemy import insert, update
from sqlalchemy.engine import make_url

from workshop_api.common_config import CommonConfigService
from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import job_execution_logs, job_runtime_config, team_workspaces
from workshop_api.generation_queue import Delivery, GenerationQueue
from workshop_api.generation_review import GenerationReview
from workshop_api.routes.common_config import (
    VerifiedConfigPrincipal,
    create_common_config_router,
)
from workshop_api.routes.generation_decisions import generation_review_router
from workshop_api.routes.generation_preview import generation_preview_router
from workshop_api.routes.generation_reads import VerifiedReader, generation_read_workspace
from workshop_api.routes.generation_writes import VerifiedEditor, generation_editor_scope
from workshop_api.routes.saved_assets import saved_assets_router
from workshop_api.stage_app import create_stage_app

VIEWS = ("front", "back", "left", "right", "top", "bottom")
BUCKET = "private-fixture"
HOME = UUID("f2a16acb-302f-4c90-977d-12e8758444bc")
OTHER = UUID("315f6f21-bae6-4940-8748-1de89dc94070")
ACTOR = "test-fixture-editor"
EVENT = "synthetic-browser-test"


async def reader():
    return VerifiedReader(EVENT, "alpha", frozenset({"alpha", "beta"}))


async def editor():
    return VerifiedEditor(EVENT, ACTOR, "alpha", frozenset({"alpha"}))


async def config_identity():
    return VerifiedConfigPrincipal(ACTOR, False)


class FixturePreview:
    """Deterministic image bytes in lieu of a private object store, not HTTP interception."""

    def __init__(self):
        self.blobs = {}

    async def read(self, *, bucket, key):
        assert bucket == BUCKET
        return self.blobs[key], "image/png"


async def seed(db, preview):
    queue = GenerationQueue(db)
    async with db.transaction() as conn:
        now = await queue._now(conn)
        await conn.execute(insert(team_workspaces), [
            {"id": HOME, "event_id": EVENT, "official_team_id": "alpha", "created_at": now},
            {"id": OTHER, "event_id": EVENT, "official_team_id": "beta", "created_at": now},
        ])
        await conn.execute(update(job_runtime_config).values(admission_limit=20))

    async def create(team, name, outcome):
        job = await queue.enqueue(workspace_id=team, actor=ACTOR, request_id=uuid4(),
                                  fingerprint="test", source_type="text", payload={"modelName": name})
        claim = await queue.claim("test-worker")
        assert claim.job_id == job
        remote = f"fake-{job}"
        await queue.submission_accepted(claim, remote)
        async with db.transaction() as conn:
            await conn.execute(update(job_execution_logs).where(job_execution_logs.c.job_id == job)
                               .values(due_at=await queue._now(conn)))
        claim = await queue.claim("test-worker")
        await queue.provider_finished(claim, provider_job_id=remote, outcome=outcome)
        if outcome == "failed":
            return str(job), None
        claim = await queue.claim("test-worker")
        a = await queue.reserve_asset(claim, actor=ACTOR, name=name, bucket=BUCKET, format_="glb")
        prefix = f"robotic_workshop/workspaces/{team}/assets/{a.id}/previews"
        views = {view: f"{prefix}/{view}.png" for view in VIEWS}
        for i, view in enumerate(VIEWS):
            stream = io.BytesIO()
            Image.new("RGB", (16 + i, 16), (i * 30, 80, 150)).save(stream, format="PNG")
            preview.blobs[views[view]] = stream.getvalue()
        fixture_model = b"synthetic model receipt; no model bytes served"
        await queue.delivery_succeeded(claim, a.id, Delivery(
            len(fixture_model), hashlib.sha256(fixture_model).hexdigest(), views,
        ))
        return str(job), str(a.id)

    beta_saved = await create(OTHER, "SINGLE-Beta-Saved", "succeeded")
    await GenerationReview(db).decide(
        workspace_id=OTHER, job_id=UUID(beta_saved[0]), expected_attempt=1, action="save",
    )
    return {
        "betaSaved": beta_saved,
        "alphaSave": await create(HOME, "SINGLE-EFEM", "succeeded"),
        "alphaDiscard": await create(HOME, "SINGLE-Discard", "succeeded"),
        "alphaFailed": await create(HOME, "SINGLE-Failed", "failed"),
        "beta": await create(OTHER, "SINGLE-Beta", "succeeded"),
    }


def main():
    dsn = os.environ["WORKSHOP_PHASE1_TEST_DSN"]
    parsed = make_url(dsn)
    if not (parsed.host and ipaddress.ip_address(parsed.host).is_loopback
            and parsed.database and parsed.database.startswith("browser_")):
        raise RuntimeError("Browser fixture requires its disposable loopback database.")
    async_dsn = parsed.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
    seed_db = AsyncDatabase(async_dsn, allow_local_plaintext=True)
    fake = FixturePreview()

    async def prepare():
        try:
            return await seed(seed_db, fake)
        finally:
            await seed_db.dispose()

    ids = asyncio.run(prepare())
    Path(os.environ["WORKSHOP_TEST_IDS"]).write_text(json.dumps(ids), encoding="utf-8")
    db = AsyncDatabase(async_dsn, allow_local_plaintext=True)
    scope = generation_read_workspace(db, reader)
    edit = generation_editor_scope(db, editor)
    app = create_stage_app(
        db, origin=os.environ["WORKSHOP_TEST_ORIGIN"],
        verified_reader=reader, verified_editor=editor, additional_routers=(
            create_common_config_router(CommonConfigService(db), config_identity),
            generation_review_router(db, edit),
            generation_preview_router(db, scope, fake),
            saved_assets_router(db, scope, edit),
        ),
    )
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["WORKSHOP_API_PORT"]))


if __name__ == "__main__":
    main()
