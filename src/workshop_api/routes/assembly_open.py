"""Opt-in protected read of a saved canonical assembly manifest."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from ..assembly_render import AssemblyPreviewError
from ..assembly_sources import ScopedAssemblySources, TeamGeometryStore
from ..atomic_s3 import StorageIncompatible, StorageRetry
from ..normalized_assembly import AssemblyError, NormalizedAssembly
from .generation_reads import ReadBody, _ok


class OpenBody(ReadBody):
    assetId: UUID


def assembly_open_router(
    repo: NormalizedAssembly, *, editor_scope,
    source_factory: Callable[..., Awaitable[ScopedAssemblySources]], manifest_reader: TeamGeometryStore,
):
    """Use the own-team verified editor scope, not a browser-selected workspace."""
    router = APIRouter(prefix="/api/assemblies/v1")

    @router.post("/open")
    async def open_assembly(body: OpenBody, editor: tuple[UUID, str] = Depends(editor_scope)):
        workspace, actor = editor
        source = await source_factory(workspace_id=workspace, actor_id=actor)
        if source.workspace_id != workspace or await source.authorize(workspace) is not True:
            raise HTTPException(403, "Team write is not permitted.")

        async def load_profiles(manifest):
            return await source.profiles_for(manifest, existing=True)

        try:
            checksum, size = await repo.existing_manifest_descriptor(
                workspace_id=workspace, assembly_id=body.assetId,
            )
            raw = await manifest_reader.read_saved_manifest(
                workspace_id=workspace, asset_id=body.assetId, bucket=repo.bucket, checksum=checksum, size=size,
            )
            if await source.authorize(workspace) is not True:
                raise HTTPException(403, "Team write is not permitted.")
            manifest = await repo.validate_existing(
                workspace_id=workspace, assembly_id=body.assetId, stored_bytes=raw, load_profiles=load_profiles,
            )
        except (AssemblyError, AssemblyPreviewError):
            raise HTTPException(404, "Saved assembly is unavailable.") from None
        except (StorageRetry, StorageIncompatible):
            raise HTTPException(503, "Private assembly storage is temporarily unavailable.") from None
        if await source.authorize(workspace) is not True:
            raise HTTPException(403, "Team write is not permitted.")
        return _ok({"assetId": body.assetId, "manifest": manifest.model_dump(mode="json")})

    return router
