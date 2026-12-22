"""Validate and assemble normalized, stable model references without a Render call."""
import hashlib
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from .assembly_render import (
    AssemblyPreviewRenderer,
    RenderRef,
    plan_render,
    publish_assembly_previews,
)
from .db import AsyncDatabase
from .db_schema import asset_write_ops, assets, robot_library_assets
from .generated_delivery import AtomicObjectStore, Blob

MAX_SCENE_BYTES = 64 * 1024**2
MAX_MANIFEST_BYTES = 512 * 1024
_HASH = re.compile(r"[a-f0-9]{64}")
_MAX_COMPONENTS = 24
Source = Literal["workspace", "library"]
Position = Annotated[FiniteFloat, Field(strict=True, ge=-100000, le=100000)]
Angle = Annotated[FiniteFloat, Field(strict=True, ge=-360, le=360)]
Scale = Annotated[FiniteFloat, Field(strict=True, ge=0.000001, le=1000)]
Joint = Annotated[FiniteFloat, Field(strict=True, ge=-100000, le=100000)]
InstanceID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9-]{1,32}$")]
Link = Annotated[str, Field(min_length=1, max_length=128)]


class AssemblyError(ValueError):
    """Stable scene cannot be safely accepted or materialized."""


class Instance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: InstanceID
    assetId: UUID
    source: Source
    positionMm: tuple[Position, Position, Position] = (0, 0, 0)
    rotationDeg: tuple[Angle, Angle, Angle] = (0, 0, 0)
    scaleXYZ: tuple[Scale, Scale, Scale] = (1, 1, 1)
    parentId: InstanceID | None = None
    linkId: Link | None = None
    joints: Annotated[dict[Link, Joint], Field(max_length=256)] = Field(default_factory=dict)

    @field_validator("linkId")
    @classmethod
    def clean_link(cls, value):
        if value is not None and (not value.strip()
                                  or any(unicodedata.category(c).startswith("C") for c in value)):
            raise ValueError("Invalid link identifier.")
        return value


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schemaVersion: Literal[1]
    instances: Annotated[tuple[Instance, ...], Field(min_length=1, max_length=_MAX_COMPONENTS)]

    @field_validator("schemaVersion", mode="before")
    @classmethod
    def strict_schema(cls, value):
        if type(value) is not int:
            raise ValueError("Invalid assembly schema version.")
        return value


@dataclass(frozen=True)
class RigProfile:
    """Server-derived, verified native metadata for the currently referenced source bytes."""
    checksum: str
    links: frozenset[str]
    joint_limits: Mapping[str, tuple[float, float]]


@dataclass(frozen=True)
class AssemblyReservation:
    asset_id: UUID
    checksum: str
    manifest_bytes: bytes
    state: str


def manifest_bytes(manifest: Manifest) -> bytes:
    raw = json.dumps(
        manifest.model_dump(mode="json"), ensure_ascii=True, allow_nan=False,
        sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    if len(raw) > MAX_MANIFEST_BYTES:
        raise AssemblyError("The assembly manifest is too large.")
    return raw


def assembly_name(raw):
    normalized = unicodedata.normalize("NFC", raw).strip()
    suffix = re.sub(r"^(?:ASSEMBLY-)+", "", normalized, flags=re.IGNORECASE).strip()
    if (not 1 <= len(suffix) <= 120 or suffix in (".", "..")
            or any(c in "/\\:" or unicodedata.category(c).startswith("C") for c in suffix)):
        raise AssemblyError("Enter a valid assembly name.")
    return "ASSEMBLY-" + suffix


def _hierarchy(manifest):
    index = {item.id: item for item in manifest.instances}
    if len(index) != len(manifest.instances):
        raise AssemblyError("Duplicate instance ID.")
    for item in manifest.instances:
        if bool(item.parentId) != bool(item.linkId):
            raise AssemblyError("An attachment requires a parent and a link.")
        visited = {item.id}
        node = item
        while node.parentId is not None:
            if node.parentId in visited:
                raise AssemblyError("Assembly attachments contain a cycle.")
            visited.add(node.parentId)
            node = index.get(node.parentId)
            if node is None:
                raise AssemblyError("Attachment parent is not in this assembly.")
    return index


def _canonical_key(workspace_id, assembly_id):
    return f"robotic_workshop/workspaces/{workspace_id}/assets/{assembly_id}/assembly.json"


class NormalizedAssembly:
    def __init__(self, db: AsyncDatabase, *, bucket: str):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ValueError("A valid private assembly bucket is required.")
        self.db, self.bucket = db, bucket

    async def reserve(
        self, *, workspace_id: UUID, actor_id: str, assembly_id: UUID, name: str,
        manifest: Manifest, profiles: Mapping[tuple[Source, UUID], RigProfile] | None = None,
    ) -> AssemblyReservation:
        """Caller verifies team editor entitlement and assigns a stable opaque attempt ID."""
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 256:
            raise AssemblyError("A verified editor is required.")
        if not isinstance(assembly_id, UUID) or assembly_id.version != 4:
            raise AssemblyError("A valid assembly identifier is required.")
        normalized = assembly_name(name)
        raw = manifest_bytes(manifest)
        manifest = Manifest.model_validate_json(raw)
        digest = hashlib.sha256(raw).hexdigest()
        key = _canonical_key(workspace_id, assembly_id)
        a = assets.c
        async with self.db.transaction() as session:
            previous = await self._reservation_row(session, workspace_id, assembly_id)
            if previous is not None:
                state = self._exact_state(previous, actor_id, normalized, key, raw, digest)
                if state == "saved":
                    return AssemblyReservation(assembly_id, digest, raw, state)
            # Serialize with source soft-delete/unlisting until reservation commits.
            await self._validate(session, workspace_id, manifest, profiles or {}, existing=False)
            created = await session.scalar(insert(assets).values(
                id=assembly_id, workspace_id=workspace_id, created_by=actor_id,
                source="assembly", kind="assembly", state="staging",
                name=normalized, bucket=self.bucket, model_key=key, format="assembly_json",
                size_bytes=len(raw), checksum=digest, preview_status="absent",
                created_at=func.clock_timestamp(), updated_at=func.clock_timestamp(),
            ).on_conflict_do_nothing().returning(a.id))
            if created is None:
                previous = await self._reservation_row(session, workspace_id, assembly_id)
                state = self._exact_state(previous, actor_id, normalized, key, raw, digest)
                return AssemblyReservation(assembly_id, digest, raw, state)
            return AssemblyReservation(assembly_id, digest, raw, "staging")

    async def create(
        self, *, workspace_id: UUID, actor_id: str, assembly_id: UUID, name: str,
        manifest: Manifest, store: AtomicObjectStore,
        renderer: AssemblyPreviewRenderer | None = None,
        authorize: Callable[[UUID], Awaitable[bool]] | None = None,
        profiles: Mapping[tuple[Source, UUID], RigProfile] | None = None,
    ) -> AssemblyReservation:
        """Publish a new canonical manifest only after private storage confirms exact bytes.

        The store must be trusted and its assembly path must read back initial writes.
        The caller must already have authorized the workspace editor scope.
        """
        if authorize is not None and await authorize(workspace_id) is not True:
            raise AssemblyError("Team write access is not permitted.")
        reserved = await self.reserve(
            workspace_id=workspace_id, actor_id=actor_id, assembly_id=assembly_id,
            name=name, manifest=manifest, profiles=profiles,
        )
        if reserved.state == "saved":
            # Identical replay of an already committed operation; don't mutate the object.
            if renderer is not None:
                async with self.db.transaction() as session:
                    previous = await self._reservation_row(session, workspace_id, assembly_id)
                    if previous is None or previous.preview_status != "ready" or previous.deleted_at:
                        raise AssemblyError("This assembly was saved without current six views.")
            return reserved
        key = _canonical_key(workspace_id, assembly_id)
        raw, digest = reserved.manifest_bytes, reserved.checksum
        manifest = Manifest.model_validate_json(raw)
        preview_keys = {}
        fingerprint = None
        views = None
        if renderer is not None:
            async with self.db.transaction() as session:
                refs = await self._validate(session, workspace_id, manifest, profiles or {}, existing=False)
            plan = plan_render(workspace_id, manifest, refs)
            fingerprint = plan.fingerprint
            views = await renderer.render(plan)

        await store.create_or_same(
            bucket=self.bucket, key=key, blob=Blob(raw, "application/json", digest),
        )
        if renderer is not None:
            preview_keys = await publish_assembly_previews(
                store, bucket=self.bucket, root=key.rsplit("/", 1)[0],
                manifest_checksum=digest, source_fingerprint=fingerprint, views=views,
            )
        normalized = assembly_name(name)
        if authorize is not None and await authorize(workspace_id) is not True:
            raise AssemblyError("Team write access is not permitted.")
        async with self.db.transaction() as session:
            previous = await self._reservation_row(session, workspace_id, assembly_id)
            state = self._exact_state(previous, actor_id, normalized, key, raw, digest)
            if state == "staging":
                # No transaction spans object IO. Recheck sources under row locks before
                # publication. A delete/unlist during upload leaves an invisible orphan
                # for explicit reconciliation, not a newly saved broken reference.
                refs = await self._validate(session, workspace_id, manifest, profiles or {}, existing=False)
                if (renderer is not None
                        and plan_render(workspace_id, manifest, refs).fingerprint != fingerprint):
                    raise AssemblyError("Assembly sources changed while preparing the six views.")
                previous = await self._reservation_row(session, workspace_id, assembly_id, lock=True)
                state = self._exact_state(previous, actor_id, normalized, key, raw, digest)
                if state == "staging":
                    a = assets.c
                    await session.execute(assets.update().where(
                        a.workspace_id == workspace_id, a.id == assembly_id, a.state == "staging",
                    ).values(
                        state="saved", updated_at=func.clock_timestamp(),
                        preview_keys=preview_keys,
                        preview_status="ready" if preview_keys else "absent",
                    ))
                elif renderer is not None and previous.preview_status != "ready":
                    raise AssemblyError("This assembly was saved without current six views.")
            elif renderer is not None and previous.preview_status != "ready":
                raise AssemblyError("This assembly was saved without current six views.")
        return AssemblyReservation(assembly_id, digest, raw, "saved")

    @staticmethod
    async def _reservation_row(session, workspace_id, assembly_id, *, lock=False):
        a = assets.c
        stmt = select(
            a.created_by, a.source, a.kind, a.state, a.name, a.bucket,
            a.model_key, a.format, a.size_bytes, a.checksum, a.deleted_at, a.preview_status,
        ).where(a.workspace_id == workspace_id, a.id == assembly_id)
        if lock:
            stmt = stmt.with_for_update(of=assets)
        return (await session.execute(stmt)).one_or_none()

    def _exact_state(self, row, actor_id, normalized, key, raw, digest):
        if row is None or row.state not in ("staging", "saved") or tuple(row)[:-1] != (
            actor_id, "assembly", "assembly", row.state, normalized, self.bucket,
            key, "assembly_json", len(raw), digest, None,
        ):
            raise AssemblyError("Assembly identifier is unavailable or bound to different input.")
        return row.state

    async def preview_plan(self, *, workspace_id, manifest, profiles):
        manifest_bytes(manifest)
        async with self.db.transaction() as session:
            refs = await self._validate(session, workspace_id, manifest, profiles, existing=False)
        return plan_render(workspace_id, manifest, refs)

    async def existing_manifest_descriptor(self, *, workspace_id: UUID, assembly_id: UUID):
        async with self.db.transaction() as session:
            return await self._existing_manifest_descriptor(session, workspace_id, assembly_id)

    async def _existing_manifest_descriptor(self, session, workspace_id, assembly_id):
        a = assets.c
        key = _canonical_key(workspace_id, assembly_id)
        row = (await session.execute(select(a.checksum, a.size_bytes).where(
            a.workspace_id == workspace_id, a.id == assembly_id, a.state == "saved",
            a.kind == "assembly", a.source == "assembly", a.format == "assembly_json",
            a.bucket == self.bucket, a.model_key == key, a.deleted_at.is_(None),
        ))).one_or_none()
        if (row is None or type(row.size_bytes) is not int or not 0 < row.size_bytes <= MAX_MANIFEST_BYTES
                or not isinstance(row.checksum, str) or not _HASH.fullmatch(row.checksum)):
            raise AssemblyError("The stored assembly is unavailable.")
        return row.checksum, row.size_bytes

    async def validate_existing(
        self, *, workspace_id: UUID, assembly_id: UUID, stored_bytes: bytes,
        profiles: Mapping[tuple[Source, UUID], RigProfile] | None = None,
        load_profiles: Callable[[Manifest], Awaitable[Mapping[tuple[Source, UUID], RigProfile]]] | None = None,
    ) -> Manifest:
        """Authenticate exact canonical private bytes before looking up persisted references."""
        if not isinstance(stored_bytes, bytes) or not 0 < len(stored_bytes) <= MAX_MANIFEST_BYTES:
            raise AssemblyError("The stored assembly is unavailable.")
        expected = (hashlib.sha256(stored_bytes).hexdigest(), len(stored_bytes))
        if await self.existing_manifest_descriptor(
            workspace_id=workspace_id, assembly_id=assembly_id,
        ) != expected:
            raise AssemblyError("The stored assembly is unavailable.")
        try:
            manifest = Manifest.model_validate_json(stored_bytes)
            if manifest_bytes(manifest) != stored_bytes:
                raise AssemblyError("Noncanonical assembly manifest.")
        except ValueError:
            # Legacy pinned geometry is deliberately not normalized as a side effect.
            raise AssemblyError("The stored assembly needs explicit migration review.") from None
        # Rig/object IO occurs outside SQL transactions, only after authenticating the scene.
        if load_profiles is not None:
            profiles = await load_profiles(manifest)
        async with self.db.transaction() as session:
            if await self._existing_manifest_descriptor(session, workspace_id, assembly_id) != expected:
                raise AssemblyError("The stored assembly is unavailable.")
            await self._validate(session, workspace_id, manifest, profiles or {}, existing=True)
        return manifest

    async def _validate(self, session, workspace_id, manifest, profiles, *, existing):
        index = _hierarchy(manifest)
        ids = {src: {i.assetId for i in manifest.instances if i.source == src}
               for src in ("workspace", "library")}
        a, r = assets.c, robot_library_assets.c
        rows = {}
        if ids["workspace"]:
            team = select(a.id, a.format, a.size_bytes, a.checksum, a.scale_xyz).where(
                a.workspace_id == workspace_id, a.id.in_(ids["workspace"]),
                a.state == "saved",
                (a.kind == "single") | ((a.kind == "assembly") & (a.source == "upload")
                                       & a.format.in_(("glb", "urdf", "zip", "7z"))),
            )
            team = team.where(~select(asset_write_ops.c.id).where(
                asset_write_ops.c.asset_id == a.id,
                asset_write_ops.c.state.in_(("writing", "needs_reconcile")),
            ).exists())
            if not existing:
                team = team.where(a.deleted_at.is_(None))
            for row in (await session.execute(team.order_by(a.id).with_for_update(read=True))).all():
                rows["workspace", row.id] = row
        if ids["library"]:
            shared = select(r.id, r.format, r.size_bytes, r.checksum).where(
                r.id.in_(ids["library"]),
                r.status.in_(("published", "unlisted") if existing else ("published",)),
            )
            for row in (await session.execute(shared.order_by(r.id).with_for_update(read=True))).all():
                rows["library", row.id] = row
        if len(rows) != sum(map(len, ids.values())) or any(
            row.format not in ("glb", "urdf", "zip", "7z") or not row.size_bytes
            or not isinstance(row.checksum, str) or not _HASH.fullmatch(row.checksum)
            for row in rows.values()
        ):
            raise AssemblyError("An assembly reference is unavailable.")
        if sum(row.size_bytes for row in rows.values()) > MAX_SCENE_BYTES:
            raise AssemblyError("The assembly exceeds the 64 MiB source budget.")
        for item in index.values():
            ref = (item.source, item.assetId)
            row = rows[ref]
            if item.source == "library" and item.scaleXYZ != (1, 1, 1):
                raise AssemblyError("Shared models have locked dimensions.")
            if row.format != "glb" and len(set(item.scaleXYZ)) != 1:
                raise AssemblyError("Articulated models require uniform scale.")
            if item.joints:
                profile = _profile(ref, rows, profiles)
                for joint, angle in item.joints.items():
                    limits = profile.joint_limits.get(joint)
                    if limits is None or not limits[0] <= angle <= limits[1]:
                        raise AssemblyError("A joint is unknown or outside its allowed range.")
            if item.parentId is not None:
                parent = index[item.parentId]
                profile = _profile((parent.source, parent.assetId), rows, profiles)
                if item.linkId not in profile.links:
                    raise AssemblyError("Attachment link is unavailable.")
        return tuple(
            RenderRef(source, asset_id, row.format, row.size_bytes, row.checksum,
                      tuple(row.scale_xyz) if source == "workspace" else (1, 1, 1))
            for (source, asset_id), row in rows.items()
        )


def _profile(ref, rows, profiles):
    profile = profiles.get(ref)
    if rows[ref].format == "glb" or not profile or profile.checksum != rows[ref].checksum:
        raise AssemblyError("Verified native rig metadata is unavailable.")
    return profile
