"""Restart-safe draft uploads for the normalized Robot Library (staged)."""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from workshop_api.common_config import (
    ConfigConflict,
    ConfigNotFound,
    VerifiedConfigAdmin,
    validate_robot_taxonomy,
)
from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import common_configs
from workshop_api.db_schema import robot_library_assets as assets
from workshop_api.robot_library_read import _reference

MAX_UPLOAD = 32 * 1024 * 1024
MAX_VIEW = 4 * 1024 * 1024
VIEWS = ("front", "back", "left", "right", "top", "bottom")
_MIME = {"glb": "model/gltf-binary", "urdf": "application/xml", "zip": "application/zip",
         "7z": "application/x-7z-compressed"}
_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.ASCII)


class InvalidRobotUpload(ValueError):
    """The validator rejected content without attempting private storage."""


class RobotStorageConflict(Exception):
    """An immutable object exists with different bytes."""


class RobotStorageUnavailable(Exception):
    """A failed or ambiguous storage operation may be retried as-is."""


class PrivateRobotStorage(Protocol):
    async def create_or_same(self, *, bucket: str, key: str, data: bytes,
                             content_type: str) -> None:
        """Create atomically or verify exact bytes on duplicate; never overwrite."""


class RobotStorageVerification(Protocol):
    async def verify_complete(self, *, bucket: str, model_key: str, source_checksum: str,
                              source_size: int, preview_keys: dict[str, str]) -> None:
        """Verify every persisted artifact against the pinned immutable manifest."""


@dataclass(frozen=True)
class ValidatedRobot:
    file_format: str
    png_previews: dict[str, bytes]
    render_glb: bytes | None = None
    metadata_json: bytes | None = None


class RobotUploadValidator(Protocol):
    async def validate(self, upload: bytes) -> ValidatedRobot:
        """Inspect real geometry/dependencies and render all six actual PNG previews."""


def _admin(admin):
    if not isinstance(admin, VerifiedConfigAdmin):
        raise PermissionError("Administrator access is required.")


def _clean(text, limit):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= limit or any(
        ord(c) < 32 or ord(c) == 127 for c in text
    ):
        raise InvalidRobotUpload("Invalid model name or number.")
    return text.strip()


def _sha(data):
    return hashlib.sha256(data).hexdigest()



def _validated_artifacts(valid):
    if valid.file_format not in _MIME or set(valid.png_previews) != set(VIEWS):
        raise InvalidRobotUpload("The validator did not provide six supported views.")
    if any(type(png) is not bytes or not 8 < len(png) <= MAX_VIEW
           or not png.startswith(b"\x89PNG\r\n\x1a\n")
           for png in valid.png_previews.values()):
        raise InvalidRobotUpload("The validator returned an invalid preview.")
    extras = []
    if valid.render_glb is not None:
        if (valid.file_format == "glb" or not isinstance(valid.render_glb, bytes)
                or not 20 <= len(valid.render_glb) <= MAX_UPLOAD
                or not valid.render_glb.startswith(b"glTF")):
            raise InvalidRobotUpload("The validator returned an invalid render asset.")
        extras.append(("render.glb", valid.render_glb, _MIME["glb"]))
    if valid.metadata_json is not None:
        if not isinstance(valid.metadata_json, bytes) or not 0 < len(valid.metadata_json) <= 256 * 1024:
            raise InvalidRobotUpload("The validator returned invalid render metadata.")
        extras.append(("render-metadata.json", valid.metadata_json, "application/json"))
    return extras

def immutable_import_objects(valid, upload: bytes, prefix: str, *, extras=None):
    """Manifest first, then original, derived artifacts and the canonical views."""
    if extras is None:
        extras = _validated_artifacts(valid)
    ext = valid.file_format
    keys = {view: f"{prefix}/previews/{view}.png" for view in VIEWS}
    manifest_items = {
        "model": _sha(upload), "format": ext,
        "previews": {view: _sha(png) for view, png in valid.png_previews.items()},
    }
    if extras:
        manifest_items["render_artifacts"] = {name: _sha(data) for name, data, _ in extras}
    manifest = json.dumps(manifest_items, sort_keys=True, separators=(",", ":")).encode("ascii")
    return keys, [
        (f"{prefix}/manifest.json", manifest, "application/json"),
        (f"{prefix}/model.{ext}", upload, _MIME[ext]),
        *((f"{prefix}/{name}", data, kind) for name, data, kind in extras),
        *((keys[view], valid.png_previews[view], "image/png") for view in VIEWS),
    ]

@dataclass(frozen=True)
class AssetDraft:
    id: UUID
    status: str
    ready: bool


class RobotLibraryUploader:
    def __init__(self, db: AsyncDatabase, *, bucket: str, storage: PrivateRobotStorage,
                 validator: RobotUploadValidator,
                 verification: RobotStorageVerification | None = None):
        if not bucket:
            raise ValueError("Private Robot Library bucket is required.")
        self.db = db
        self.bucket = bucket
        self.storage = storage
        self.validator = validator
        self.verification = verification

    async def upload_draft(
        self, admin: VerifiedConfigAdmin, *, request_id: UUID, vendor: UUID, category: UUID,
        model_name: str, upload: bytes, model_number: str | None = None,
        reference_url: str | None = None,
    ) -> AssetDraft:
        _admin(admin)
        model_name = _clean(model_name, 120)
        model_number = _clean(model_number, 120) if model_number is not None else None
        if reference_url is not None and _reference(reference_url) is None:
            raise InvalidRobotUpload("Provide a valid HTTP or HTTPS reference link.")
        if type(upload) is not bytes or not 0 < len(upload) <= MAX_UPLOAD:
            raise InvalidRobotUpload("The model file is empty or exceeds 32 MiB.")

        # Preserve the existing single immutable payload even when a user retries a
        # published/unlisted ID. Avoid re-rendering and uploading finished requests.
        no_storage = await self._existing(
            admin, request_id, vendor, category, model_name, model_number, reference_url, upload,
        )
        if no_storage is not None:
            return no_storage
        valid = await self.validator.validate(upload)
        extras = _validated_artifacts(valid)
        ext = valid.file_format
        checksum = _sha(upload)
        async with self.db.engine.begin() as conn:
            await validate_robot_taxonomy(conn, vendor=vendor, category=category)
            rows = (await conn.execute(select(common_configs.c.id, common_configs.c.config_key)
                    .where(common_configs.c.id.in_([vendor, category])))).all()
            slugs = {row.id: row.config_key for row in rows}
            if any(not _SLUG.fullmatch(slug) for slug in slugs.values()):
                raise InvalidRobotUpload("The vendor or category uses an invalid storage slug.")
            prefix = f"robotic_workshop/robot_library/{slugs[vendor]}/{slugs[category]}/{request_id}"
            model_key = f"{prefix}/model.{ext}"
            stmt = insert(assets).values(
                id=request_id, vendor_config_id=vendor, category_config_id=category,
                model_name=model_name, model_number=model_number, reference_url=reference_url,
                status="draft", uploaded_by=admin.subject, bucket=self.bucket, model_key=model_key,
                format=ext, size_bytes=len(upload), checksum=checksum, preview_keys={},
                created_at=func.now(), updated_at=func.now(),
            ).on_conflict_do_nothing(index_elements=["id"])
            await conn.execute(stmt)
            row = (await conn.execute(select(assets).where(assets.c.id == request_id))).mappings().one()
            self._same(row, admin, vendor, category, model_name, model_number, reference_url, upload)
            if row.model_key != model_key or row.format != ext or row.bucket != self.bucket:
                raise ConfigConflict("Upload identifier belongs to a different file format or storage target.")
            if row.preview_keys:
                return AssetDraft(row.id, row.status, True)

        keys, objects = immutable_import_objects(valid, upload, prefix, extras=extras)
        for key, data, content_type in objects:
            await self.storage.create_or_same(bucket=self.bucket, key=key, data=data,
                                              content_type=content_type)

        await self._verify(model_key, checksum, len(upload), keys)
        async with self.db.engine.begin() as conn:
            await validate_robot_taxonomy(conn, vendor=vendor, category=category)
            stmt = (update(assets).where(assets.c.id == request_id, assets.c.status == "draft",
                                         assets.c.preview_keys == {})
                    .values(preview_keys=keys, updated_at=func.now()).returning(assets.c.status))
            status = (await conn.execute(stmt)).scalar_one_or_none()
            if status is None:
                row = (await conn.execute(select(assets).where(assets.c.id == request_id))).mappings().one()
                if row.preview_keys != keys:
                    raise ConfigConflict("Draft changed during upload.")
                status = row.status
        return AssetDraft(request_id, status, True)

    async def _existing(self, admin, request_id, vendor, category, name, number, ref, upload):
        async with self.db.engine.connect() as conn:
            row = (await conn.execute(select(assets).where(assets.c.id == request_id))).mappings().one_or_none()
        if row is None:
            return None
        self._same(row, admin, vendor, category, name, number, ref, upload)
        if row.preview_keys:
            return AssetDraft(row.id, row.status, True)
        return None

    @staticmethod
    def _same(row, admin, vendor, category, name, number, ref, upload):
        if (row.uploaded_by, row.vendor_config_id, row.category_config_id, row.model_name,
                row.model_number, row.reference_url, row.size_bytes, row.checksum) != (
                admin.subject, vendor, category, name, number, ref, len(upload), _sha(upload)):
            raise ConfigConflict("Upload identifier was already used for a different request.")

    async def _verify(self, key, checksum, size, previews):
        if self.verification is not None:
            await self.verification.verify_complete(bucket=self.bucket, model_key=key,
                                                    source_checksum=checksum, source_size=size,
                                                    preview_keys=previews)

    @staticmethod
    def _publishable(row):
        if row is None:
            raise ConfigNotFound("Robot Library model was not found.")
        prefix = row.model_key.rsplit("/", 1)[0]
        keys = {view: f"{prefix}/previews/{view}.png" for view in VIEWS}
        if row.preview_keys != keys:
            raise ConfigConflict("The model is not ready for publication.")
        return (row.bucket, row.model_key, row.checksum, row.size_bytes, keys)

    async def publish(self, admin: VerifiedConfigAdmin, ident: UUID) -> AssetDraft:
        _admin(admin)
        # No database row lock is held while S3 hashes up to the entire payload.
        async with self.db.engine.connect() as conn:
            row = (await conn.execute(select(assets).where(assets.c.id == ident))).mappings().one_or_none()
        snapshot = self._publishable(row)
        bucket, model_key, checksum, size, previews = snapshot
        if bucket != self.bucket:
            raise ConfigConflict("Robot Library model is outside the configured private bucket.")
        await self._verify(model_key, checksum, size, previews)
        async with self.db.engine.begin() as conn:
            row = (await conn.execute(
                select(assets).where(assets.c.id == ident).with_for_update()
            )).mappings().one_or_none()
            if self._publishable(row) != snapshot:
                raise ConfigConflict("Model metadata changed during publication.")
            if row.status == "published":
                return AssetDraft(row.id, row.status, True)
            await validate_robot_taxonomy(conn, vendor=row.vendor_config_id, category=row.category_config_id)
            await conn.execute(update(assets).where(assets.c.id == ident)
                               .values(status="published", updated_at=func.now()))
        return AssetDraft(ident, "published", True)

    async def unlist(self, admin: VerifiedConfigAdmin, ident: UUID) -> AssetDraft:
        _admin(admin)
        async with self.db.engine.begin() as conn:
            stmt = (update(assets).where(assets.c.id == ident, assets.c.status == "published")
                    .values(status="unlisted", updated_at=func.now()).returning(assets.c.id))
            if (await conn.execute(stmt)).scalar_one_or_none() is None:
                row = (await conn.execute(select(assets.c.status).where(assets.c.id == ident))).scalar_one_or_none()
                if row is None:
                    raise ConfigNotFound("Robot Library model was not found.")
                if row != "unlisted":
                    raise ConfigConflict("Only a published model can be unlisted.")
        return AssetDraft(ident, "unlisted", True)
