"""Private bounded original model and rig reads for assembly rendering only."""

import hashlib
import json
import math
import re
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass, field
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from sqlalchemy import select

from .assembly_render import MAX_RENDER_SOURCE_BYTES, AssemblyPreviewError, RenderRef
from .atomic_s3 import _BoundedS3, _check_time, _status
from .common_config import CATEGORY, VENDOR
from .db_schema import asset_write_ops, assets, common_configs, robot_library_assets
from .normalized_assembly import MAX_MANIFEST_BYTES, RigProfile, Source
from .robot_library_import import _rig
from .robot_library_upload import _SLUG, RobotStorageConflict, RobotStorageUnavailable
from .team_import import import_prefix

_SHA = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class _Resolved:
    ref: RenderRef
    bucket: str = field(repr=False)
    key: str = field(repr=False)
    imported: bool = False


def _denied():
    return AssemblyPreviewError("The private assembly source is unavailable.")


class TeamGeometryStore(_BoundedS3):
    async def read_original(self, workspace, resolved):
        ref = resolved.ref
        fmt = {"glb": ("model.glb", "model/gltf-binary"),
               "urdf": ("robot.zip", "application/zip")}.get(ref.format)
        if not fmt or ref.source != "workspace" or resolved.bucket != self._bucket:
            raise _denied()
        expected = f"robotic_workshop/workspaces/{workspace}/assets/{ref.asset_id}/{fmt[0]}"
        if resolved.key != expected or not 0 < ref.size_bytes <= MAX_RENDER_SOURCE_BYTES:
            raise _denied()
        return await self._call(self._read_geometry, expected, fmt[1], ref.size_bytes, ref.checksum)

    async def read_saved_manifest(self, *, bucket, workspace_id, asset_id, checksum, size):
        if (bucket != self._bucket or not isinstance(workspace_id, UUID) or not isinstance(asset_id, UUID)
                or not isinstance(checksum, str) or not _SHA.fullmatch(checksum)
                or type(size) is not int or not 0 < size <= MAX_MANIFEST_BYTES):
            raise _denied()
        key = f"robotic_workshop/workspaces/{workspace_id}/assets/{asset_id}/assembly.json"
        return await self._call(self._read_geometry, key, "application/json", size, checksum)

    def _read_geometry(self, key, media, size, checksum, deadline):
        _check_time(deadline)
        try:
            result = self._client.get_object(Bucket=self._bucket, Key=key)
            stream = result.get("Body")
            if stream is None:
                raise _denied()
            with closing(stream):
                if (_status(result) != 200 or type(result.get("ContentLength")) is not int
                        or result["ContentLength"] != size or result.get("ContentType") != media
                        or result.get("ContentEncoding")):
                    raise _denied()
                raw = bytearray()
                digest = hashlib.sha256()
                while len(raw) < size:
                    _check_time(deadline)
                    chunk = stream.read(min(65536, size-len(raw)))
                    if not isinstance(chunk, bytes) or not 0 < len(chunk) <= size-len(raw):
                        raise _denied()
                    digest.update(chunk)
                    raw.extend(chunk)
                _check_time(deadline)
                if stream.read(1) != b"" or digest.hexdigest() != checksum:
                    raise _denied()
                _check_time(deadline)
                return bytes(raw)
        except (ClientError, BotoCoreError, OSError):
            raise _denied() from None


class ScopedAssemblySources:
    """Bind one verified request's workspace and auth provider; never browser-facing."""

    def __init__(self, db, *, workspace_id: UUID, authorize: Callable[[UUID], Awaitable[bool]],
                 team_store: TeamGeometryStore, catalog_store, import_store=None, rig_render=None, rig_capacity=None):
        self.db, self.workspace_id, self.authorize = db, workspace_id, authorize
        self.team_store, self.catalog_store, self.rig_render = team_store, catalog_store, rig_render
        self.import_store = import_store
        self.rig_capacity = rig_capacity if rig_capacity is not None else CapacityLimiter(1)

    async def _resolve(self, workspace: UUID, source: Source, asset_id: UUID, *, existing=False):
        if workspace != self.workspace_id or await self.authorize(workspace) is not True:
            raise _denied()
        async with self.db.transaction() as session:
            if source == "workspace":
                a = assets.c
                stmt = select(a.format, a.size_bytes, a.checksum, a.scale_xyz, a.bucket, a.model_key,
                              a.kind, a.source).where(
                    a.workspace_id == workspace, a.id == asset_id,
                    (a.kind == "single") | ((a.kind == "assembly") & (a.source == "upload")),
                    a.state == "saved",
                    ~select(asset_write_ops.c.id).where(
                        asset_write_ops.c.asset_id == a.id,
                        asset_write_ops.c.state.in_(("writing", "needs_reconcile")),
                    ).exists(),

                )
            elif source == "library":
                r = robot_library_assets.c
                vendor, category = common_configs.alias("vendor"), common_configs.alias("category")
                stmt = select(
                    r.format, r.size_bytes, r.checksum, r.bucket, r.model_key,
                    vendor.c.config_key.label("vendor"), category.c.config_key.label("category"),
                ).select_from(robot_library_assets.join(vendor, vendor.c.id == r.vendor_config_id)
                              .join(category, category.c.id == r.category_config_id)).where(
                    r.id == asset_id, r.status.in_(("published", "unlisted") if existing else ("published",)),
                    vendor.c.config_group == VENDOR, category.c.config_group == CATEGORY,
                )
            else:
                raise _denied()
            row = (await session.execute(stmt)).one_or_none()
        if (row is None or type(row.size_bytes) is not int or not 0 < row.size_bytes <= MAX_RENDER_SOURCE_BYTES
                or not isinstance(row.checksum, str) or not _SHA.fullmatch(row.checksum)):
            raise _denied()
        imported = False
        if source == "library":
            if (row.format not in ("glb", "urdf", "zip", "7z")
                    or not all(_SLUG.fullmatch(s) for s in (row.vendor, row.category))
                    or row.model_key != f"robotic_workshop/robot_library/{row.vendor}/{row.category}/"
                                        f"{asset_id}/model.{row.format}"):
                raise _denied()
        else:
            model_formats = ("glb", "urdf", "zip", "7z")
            imported = (row.source == "upload" and row.format in model_formats
                        and row.model_key == f"{import_prefix(workspace, asset_id)}/model.{row.format}")
            if not imported and (row.kind != "single" or row.format not in ("glb", "urdf")):
                raise _denied()
        ref = RenderRef(source, asset_id, row.format, row.size_bytes, row.checksum,
                        tuple(row.scale_xyz) if source == "workspace" else (1, 1, 1))
        return _Resolved(ref, row.bucket, row.model_key, imported)

    async def _catalog(self, resolved, *, metadata=False):
        store = self.import_store if resolved.imported else self.catalog_store
        if store is None:
            raise _denied()
        try:
            return await store.read_assembly_artifact(
                bucket=resolved.bucket, model_key=resolved.key, source_checksum=resolved.ref.checksum,
                source_size=resolved.ref.size_bytes, rig_metadata=metadata,
            )
        except (RobotStorageConflict, RobotStorageUnavailable):
            raise _denied() from None

    async def read(self, *, workspace_id: UUID, ref: RenderRef):
        before = await self._resolve(workspace_id, ref.source, ref.asset_id)
        if before.ref != ref:
            raise _denied()
        raw = (await self.team_store.read_original(workspace_id, before) if ref.source == "workspace" and not before.imported
               else await self._catalog(before))
        if before != await self._resolve(workspace_id, ref.source, ref.asset_id):
            raise _denied()
        return raw

    async def metadata(self, *, workspace_id: UUID, source: Source, asset_id: UUID):
        """Return editable dimensions and controls without exposing private files."""
        bound = await self._resolve(workspace_id, source, asset_id)
        format_ = bound.ref.format
        try:
            if source == "library" or bound.imported:
                raw = json.loads(await self._catalog(bound, metadata=True))
                if (not isinstance(raw, dict) or set(raw) != {
                    "format", "dimensions_mm", "rig", "render_model",
                } or raw["format"] != format_):
                    raise _denied()
                if format_ == "glb":
                    if raw["rig"] is not None or raw["render_model"] is not None:
                        raise _denied()
                    rig = {"links": [], "controls": []}
                else:
                    if raw["render_model"] != "render.glb" or not isinstance(raw["rig"], dict):
                        raise _denied()
                    rig = _rig(raw["rig"])
                dimensions = raw["dimensions_mm"]
            else:
                if self.rig_render is None:
                    raise _denied()
                geometry = await self.read(workspace_id=workspace_id, ref=bound.ref)
                dimensions, rig = await to_thread.run_sync(
                    lambda: self._inspect_native(format_, geometry), limiter=self.rig_capacity,
                )
            if (not isinstance(dimensions, list) or len(dimensions) != 3
                    or not all(type(value) in (int, float) and
                               0 < value <= 100000000 and math.isfinite(value) for value in dimensions)):
                raise _denied()
            absolute = [size * scale for size, scale in zip(dimensions, bound.ref.scale, strict=True)]
            if not all(0 < value <= 100000000 and math.isfinite(value) for value in absolute):
                raise _denied()
        except (HTTPException, ValueError, RecursionError, OverflowError):
            raise _denied() from None
        if bound != await self._resolve(workspace_id, source, asset_id):
            raise _denied()
        return {
            "assetId": asset_id, "source": source, "dimensions_mm": absolute,
            "links": [link for link in rig["links"] if len(link) <= 64],
            "controls": [control for control in rig["controls"] if len(control["name"]) <= 64],
        }

    def _inspect_native(self, format_, geometry):
        if format_ == "glb":
            glb, rig = geometry, {"links": [], "controls": []}
        else:
            files = {"file": geometry}
            glb = self.rig_render.call("urdf", files)
            rig = _rig(self.rig_render.call("rig", files))
        return self.rig_render.call("inspect", {"model": glb})["dimensions"], rig

    async def profiles_for(self, manifest, *, existing=False):
        """Verify only rigs whose links or named joints are used; no inferred limits."""
        index = {n.id: n for n in manifest.instances}
        requiring = {(i.source, i.assetId) for i in manifest.instances if i.joints}
        for instance in manifest.instances:
            if instance.parentId:
                parent = index.get(instance.parentId)
                if parent is None:
                    raise _denied()
                requiring.add((parent.source, parent.assetId))
        profiles = {}
        for source, asset_id in sorted(requiring):
            before = await self._resolve(self.workspace_id, source, asset_id, existing=existing)
            if before.ref.format == "glb":
                raise _denied()
            try:
                if source == "library" or before.imported:
                    raw = json.loads(await self._catalog(before, metadata=True))
                    if (not isinstance(raw, dict) or raw.get("format") != before.ref.format
                            or raw.get("render_model") != "render.glb"
                            or not isinstance(raw.get("rig"), dict)):
                        raise _denied()
                    rig = _rig(raw["rig"])
                else:
                    if self.rig_render is None:
                        raise _denied()
                    raw = await self.team_store.read_original(self.workspace_id, before)
                    if before != await self._resolve(self.workspace_id, source, asset_id, existing=existing):
                        raise _denied()
                    rig = await to_thread.run_sync(
                        lambda: _rig(self.rig_render.call("rig", {"file": raw})), limiter=self.rig_capacity,
                    )
            except (HTTPException, ValueError, RecursionError):
                raise _denied() from None
            if before != await self._resolve(self.workspace_id, source, asset_id, existing=existing):
                raise _denied()
            profiles[source, asset_id] = RigProfile(
                before.ref.checksum, frozenset(rig["links"]),
                {i["name"]: (i["lower"], i["upper"]) for i in rig["controls"]},
            )
        return profiles
