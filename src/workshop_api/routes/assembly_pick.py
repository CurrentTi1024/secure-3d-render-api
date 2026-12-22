"""Protected one-point selection; no geometry or PNG is returned by this route."""

import unicodedata
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, HTTPException
from pydantic import Field, FiniteFloat

from workshop_api.assembly_render import AssemblyPreviewError
from workshop_api.atomic_s3 import StorageIncompatible, StorageRetry
from workshop_api.normalized_assembly import AssemblyError, Manifest
from workshop_api.render_client_v1 import RenderPickMiss
from workshop_api.routes.generation_reads import ReadBody, _ok

PointComponent = Annotated[FiniteFloat, Field(strict=True, ge=0, le=1)]
CenterComponent = Annotated[FiniteFloat, Field(strict=True, ge=-100000, le=100000)]


class PickBody(ReadBody):
    manifest: Manifest
    view: Literal["iso", "front", "back", "left", "right", "top", "bottom", "orbit"]
    point: tuple[PointComponent, PointComponent]
    span: Annotated[FiniteFloat, Field(strict=True, ge=0, le=1000000)]
    center: tuple[CenterComponent, CenterComponent, CenterComponent]
    azimuth: Annotated[FiniteFloat, Field(strict=True, ge=-360, le=360)]
    elevation: Annotated[FiniteFloat, Field(strict=True, ge=-89.99, le=89.99)]
    frameSeq: Annotated[int, Field(strict=True, ge=0, le=2**53-1)]


def install_pick(router, *, repo, editor_scope, renderer_for):
    @router.post("/pick")
    async def pick(body: PickBody, editor: tuple[UUID, str] = Depends(editor_scope)):
        options = body.model_dump(mode="json", exclude={"manifest", "point", "frameSeq"})
        try:
            source, renderer, profiles = await renderer_for(editor, body.manifest)
            plan = await repo.preview_plan(workspace_id=editor[0], manifest=body.manifest, profiles=profiles)
            try:
                result = await renderer.frame(plan, options | {"points": [list(body.point)]})
            except RenderPickMiss:
                result = None
            if await source.authorize(editor[0]) is not True:
                raise HTTPException(403, "Team write is not permitted.")
        except (AssemblyError, AssemblyPreviewError) as exc:
            raise HTTPException(422, str(exc)) from None
        except (StorageIncompatible, StorageRetry):
            raise HTTPException(503, "Private assembly storage is temporarily unavailable.") from None
        if result is None:
            return _ok({"frameSeq": body.frameSeq, "hit": None})
        selected = result.get("selected")
        link = result.get("linkId")
        if (not isinstance(selected, str)
                or selected not in {item.id for item in body.manifest.instances}
                or (link is not None and (not isinstance(link, str) or not 0 < len(link) <= 64 or not link.strip() or any(unicodedata.category(c).startswith("C") for c in link)))):
            raise HTTPException(502, "Render returned invalid selection metadata.")
        return _ok({"frameSeq": body.frameSeq, "hit": {"instanceId": selected, "linkId": link}})
