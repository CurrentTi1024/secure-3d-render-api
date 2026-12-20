"""Public library metadata and a separate verified stock administrator API."""

import hashlib
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from .. import auth
from ..assets import asset, name_for
from ..library_taxonomy import (
    TaxonomyKind,
    category_choices,
    create_option,
    option_rows,
    search_key,
    vendor_choices,
)
from ..store import project, staging_objects
from ..uploads import display_name, read_upload

router = APIRouter()


def library_admin_attested(request):
    return not auth.DEMO and request.headers.getlist("x-workshop-library-admin") == ["1"]


def library_admin(request: Request, key=Depends(auth.editor)):
    # Only the verified official gateway can attest the stock administrator role.
    if not library_admin_attested(request):
        raise HTTPException(403, "Library administrator access is required.")
    return key


class CreateOption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: TaxonomyKind
    name: str = Field(min_length=1, max_length=128)


@router.get("/api/library/taxonomy")
def public_options(key=Depends(auth.editor)):
    with project(key) as state:
        return {
            "categories": option_rows(category_choices(state), preserve_builtin_order=True),
            "vendors": option_rows(vendor_choices(state)),
        }


@router.get("/api/library-admin/taxonomy")
def search_options(
    kind: TaxonomyKind, query: str = Query(default="", max_length=128), key=Depends(library_admin)
):
    needle = search_key(query)
    with project(key) as state:
        choices = (
            category_choices(state, public=False)
            if kind == "category"
            else vendor_choices(state, public=False)
        )
        filtered = {
            ident: label for ident, label in choices.items()
            if needle in search_key(label) or needle in search_key(ident)
        }
        return {"items": option_rows(filtered, preserve_builtin_order=(kind == "category"))}


@router.post("/api/library-admin/taxonomy")
def add_option(option: CreateOption, key=Depends(library_admin)):
    # The state writer serializes name matching and ID allocation for this project.
    # No geometry or draft changed; leave the editable-asset revision alone.
    with project(key, generation_only=True) as state:
        return create_option(state, option.kind, option.name)


class _ReplayedUpload(Exception):
    def __init__(self, response):
        self.response = response


@router.post("/api/library-admin/assets")
def upload_asset(
    file: UploadFile,
    name: str = Form(min_length=1, max_length=128),
    vendorId: str = Form(min_length=1, max_length=64),
    category: str = Form(min_length=1, max_length=64),
    revision: int = Form(ge=0),
    requestId: str = Form(pattern=r"^[a-zA-Z0-9_-]{1,64}$"),
    key=Depends(library_admin),
):
    _, raw = read_upload(file)
    name = name_for({"assets": []}, display_name(name))
    digest = hashlib.sha256(raw).hexdigest()
    signature = hashlib.sha256(
        json.dumps([name, vendorId, category, digest], ensure_ascii=False).encode()
    ).hexdigest()

    def replay(state):
        previous = state.get("libraryUploads", {}).get(requestId)
        if previous is None:
            return None
        if previous["signature"] != signature:
            raise HTTPException(409, "This request ID is already in use.")
        return previous["response"]

    with project(key) as state:
        previous = replay(state)
        if previous is not None:
            return previous
        if state["revision"] != revision:
            raise HTTPException(409, "The project has changed. Refresh before saving.")
        vendors = vendor_choices(state, public=False)
        if vendorId not in vendors:
            raise HTTPException(422, "Select a vendor defined for this project.")
        if category not in category_choices(state, public=False):
            raise HTTPException(422, "Select a category defined for this project.")

    try:
        with staging_objects() as staged:
            candidate = asset(
                key, state, name, raw, "library", calibrated=True,
                library_storage=(vendorId, category),
            )
            candidate.update(
                category=category,
                vendor=vendorId,
                vendorName=vendors[vendorId],
                libraryEntry=[candidate["name"], category, digest],
            )
            response = {"id": candidate["id"], "revision": revision + 1}
            with project(key, generation_only=True) as latest:
                previous = replay(latest)
                if previous is not None:
                    raise _ReplayedUpload(previous)
                if latest["revision"] != revision:
                    raise HTTPException(409, "The project has changed. Refresh before saving.")
                latest["assets"].append(candidate)
                latest["revision"] += 1
                latest.setdefault("libraryUploads", {})[requestId] = dict(
                    signature=signature, response=response
                )
                staged.clear()
    except _ReplayedUpload as duplicate:
        return duplicate.response
    return response
