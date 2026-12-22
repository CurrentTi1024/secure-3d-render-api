"""Opt-in editor routes for new assemblies. No model data is returned."""
import asyncio
import base64
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, FiniteFloat

from ..assembly_drag_basis import verified_drag_basis
from ..assembly_render import AssemblyPreviewError, AssemblyPreviewRenderer
from ..assembly_sources import ScopedAssemblySources
from ..atomic_s3 import StorageIncompatible, StorageRetry
from ..generated_delivery import ObjectDigestConflict
from ..normalized_assembly import AssemblyError, Manifest, NormalizedAssembly
from .assembly_pick import install_pick
from .generation_reads import ReadBody, _ok

Value = Annotated[FiniteFloat, Field(strict=True, ge=-100000, le=100000)]
Unit = Annotated[FiniteFloat, Field(strict=True, ge=0, le=1)]
Point = tuple[Unit, Unit]
_FRAME_FIELDS = frozenset({
    "view", "azimuth", "elevation", "image", "span", "center", "right", "up", "selected",
    "linkId", "background", "layer", "distance",
})


class SourceBody(ReadBody):
    source: Literal["workspace", "library"]
    assetId: UUID


class PreviewBody(ReadBody):
    manifest: Manifest


class FrameBody(PreviewBody):
    view: Literal["iso", "front", "back", "left", "right", "top", "bottom", "orbit"] = "iso"
    selected: Annotated[str, Field(pattern=r"^(?:[a-zA-Z0-9-]{1,32})?$")] = ""
    points: Annotated[tuple[Point, ...], Field(max_length=2)] = ()
    span: Annotated[FiniteFloat, Field(strict=True, ge=0, le=1000000)] = 0
    center: tuple[Value, Value, Value] = (0, 0, 0)
    azimuth: Annotated[FiniteFloat, Field(strict=True, ge=-360, le=360)] = 0
    elevation: Annotated[FiniteFloat, Field(strict=True, ge=-89.99, le=89.99)] = 0
    frameSeq: Annotated[int, Field(strict=True, ge=0, le=2**53-1)]


class SaveBody(PreviewBody):
    requestId: UUID
    modelName: Annotated[str, Field(min_length=1, max_length=160)]


def assembly_editor_router(
    repo: NormalizedAssembly, *, editor_scope, source_factory: Callable[..., Awaitable[ScopedAssemblySources]],
    render_client, store, concurrent: int = 2,
):
    """Factory must bind a trusted workspace/actor authorizer and bounded stores/rig client."""
    if type(concurrent) is not int or not 1 <= concurrent <= 4:
        raise ValueError("Invalid assembly route concurrency.")
    router = APIRouter(prefix="/api/assemblies/v1")
    shared_capacity = asyncio.Semaphore(concurrent)

    async def renderer_for(scope, manifest):
        workspace, actor = scope
        source = await source_factory(workspace_id=workspace, actor_id=actor)
        if source.workspace_id != workspace or await source.authorize(workspace) is not True:
            raise HTTPException(403, "Team write is not permitted.")
        profiles = await source.profiles_for(manifest)
        renderer = AssemblyPreviewRenderer(source, render_client, capacity=shared_capacity)
        return source, renderer, profiles

    @router.post("/source")
    async def source_metadata(body: SourceBody, editor: tuple[UUID, str] = Depends(editor_scope)):
        workspace, actor = editor
        source = await source_factory(workspace_id=workspace, actor_id=actor)
        if source.workspace_id != workspace:
            raise HTTPException(403, "Team write is not permitted.")
        try:
            try:
                async with asyncio.timeout(3):
                    await shared_capacity.acquire()
            except TimeoutError:
                raise HTTPException(503, "Assembly metadata capacity is busy.") from None
            try:
                data = await source.metadata(
                    workspace_id=workspace, source=body.source, asset_id=body.assetId,
                )
            finally:
                shared_capacity.release()
        except AssemblyPreviewError:
            raise HTTPException(404, "Model metadata is unavailable.") from None
        except (StorageRetry, StorageIncompatible):
            raise HTTPException(503, "Private assembly storage is temporarily unavailable.") from None
        return _ok(data)

    @router.post("/preview")
    async def preview(body: PreviewBody, editor: tuple[UUID, str] = Depends(editor_scope)):
        try:
            source, renderer, profiles = await renderer_for(editor, body.manifest)
            plan = await repo.preview_plan(workspace_id=editor[0], manifest=body.manifest, profiles=profiles)
            views = await renderer.render(plan)
            if await source.authorize(editor[0]) is not True:
                raise HTTPException(403, "Team write is not permitted.")
        except (AssemblyError, AssemblyPreviewError) as exc:
            raise HTTPException(422, str(exc)) from None
        return _ok({"views": {view: base64.b64encode(blob.data).decode("ascii") for view, blob in views.items()}})

    @router.post("/frame")
    async def frame(body: FrameBody, editor: tuple[UUID, str] = Depends(editor_scope)):
        if body.selected and body.selected not in {i.id for i in body.manifest.instances}:
            raise HTTPException(422, "Selected instance is unavailable.")
        try:
            source, renderer, profiles = await renderer_for(editor, body.manifest)
            plan = await repo.preview_plan(workspace_id=editor[0], manifest=body.manifest, profiles=profiles)
            result = await renderer.frame(plan, body.model_dump(mode="json", exclude={"manifest", "frameSeq"}))
            if await source.authorize(editor[0]) is not True:
                raise HTTPException(403, "Team write is not permitted.")
        except (AssemblyError, AssemblyPreviewError) as exc:
            raise HTTPException(422, str(exc)) from None
        basis = verified_drag_basis(
            result, instances=body.manifest.instances, selected=body.selected, points=body.points,
        )
        return _ok({k: v for k, v in result.items() if k in _FRAME_FIELDS}
                   | basis | {"frameSeq": body.frameSeq})

    @router.post("/save")
    async def save(body: SaveBody, editor: tuple[UUID, str] = Depends(editor_scope)):
        try:
            source, renderer, profiles = await renderer_for(editor, body.manifest)
            saved = await repo.create(
                workspace_id=editor[0], actor_id=editor[1], assembly_id=body.requestId,
                name=body.modelName, manifest=body.manifest, store=store, renderer=renderer,
                authorize=source.authorize, profiles=profiles,
            )
        except (AssemblyError, AssemblyPreviewError) as exc:
            raise HTTPException(422, str(exc)) from None
        except ObjectDigestConflict:
            raise HTTPException(409, "Stored assembly data differs from this retry.") from None
        except (StorageRetry, StorageIncompatible):
            raise HTTPException(503, "Private assembly storage is temporarily unavailable.") from None
        return _ok({"assetId": saved.asset_id, "assetState": saved.state, "previewStatus": "ready"})

    install_pick(router, repo=repo, editor_scope=editor_scope, renderer_for=renderer_for)
    return router
