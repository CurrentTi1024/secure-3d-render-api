"""Private team model imports, independent of AI jobs and assembly JSON."""

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from workshop_api.common_config import ConfigConflict
from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import assets
from workshop_api.robot_library_s3 import RobotLibraryS3Store, _artifact_budget
from workshop_api.robot_library_upload import (
    _MIME,
    MAX_UPLOAD,
    VIEWS,
    InvalidRobotUpload,
    PrivateRobotStorage,
    RobotStorageConflict,
    RobotStorageVerification,
    RobotUploadValidator,
    immutable_import_objects,
)

_PARENT = "robotic_workshop/workspaces"


def import_prefix(workspace: UUID, asset_id: UUID):
    return f"{_PARENT}/{workspace}/assets/{asset_id}/import"


def _team_budget(key):
    parts = key.split("/") if isinstance(key, str) else []
    if (len(parts) not in (7, 8) or "/".join(parts[:2]) != _PARENT
            or parts[3] != "assets" or parts[5] != "import"):
        raise RobotStorageConflict("Object key is outside the team import namespace.")
    try:
        if any(str(UUID(parts[i])) != parts[i] for i in (2, 4)):
            raise ValueError
    except ValueError:
        raise RobotStorageConflict("Team import path is not canonical.") from None
    return _artifact_budget(parts[6:])


class TeamImportS3Store(RobotLibraryS3Store):
    """Same immutable SDK operations, but only team import keys, never catalog/AI keys."""

    _budget = staticmethod(_team_budget)
    _probe_key = f"{_PARENT}/_import-readiness/v1.json"


class VerifiedImportStorage(PrivateRobotStorage, RobotStorageVerification, Protocol):
    pass


def _name(suffix, kind):
    suffix = unicodedata.normalize("NFC", suffix).strip()
    suffix = re.sub(r"\.(?:glb|urdf|zip|7z)$", "", suffix, flags=re.IGNORECASE).rstrip()
    if (not 1 <= len(suffix) <= 120 or suffix in {".", ".."}
            or suffix.upper().startswith(("SINGLE-", "ASSEMBLY-"))
            or any(c in "/\\:" or unicodedata.category(c).startswith("C") for c in suffix)):
        raise InvalidRobotUpload("Enter a model name without a prefix or file extension.")
    return f"{kind.upper()}-{suffix}"


@dataclass(frozen=True)
class ImportedAsset:
    assetId: UUID
    modelName: str
    kind: str
    format: str
    source: str = "upload"
    previewStatus: str = "ready"


class TeamModelImporter:
    def __init__(self, db: AsyncDatabase, *, bucket: str, storage: VerifiedImportStorage,
                 validator: RobotUploadValidator):
        if not bucket:
            raise ValueError("Private team import bucket is required.")
        self.db, self.bucket, self.storage, self.validator = db, bucket, storage, validator

    async def upload(self, *, workspace: UUID, actor: str, request_id: UUID, suffix: str,
                     kind: str, data: bytes) -> ImportedAsset:
        if kind not in ("single", "assembly"):
            raise InvalidRobotUpload("Choose a single or assembly model type.")
        if type(data) is not bytes or not 0 < len(data) <= MAX_UPLOAD:
            raise InvalidRobotUpload("The model file is empty or exceeds 32 MiB.")
        name = _name(suffix, kind)
        digest = hashlib.sha256(data).hexdigest()
        prefix = import_prefix(workspace, request_id)
        scope = (assets.c.workspace_id == workspace, assets.c.id == request_id)
        expected = (actor, "upload", kind, name, self.bucket, len(data), digest)

        def same(row):
            return row is not None and (
                row.created_by, row.source, row.kind, row.name, row.bucket, row.size_bytes, row.checksum,
            ) == expected and row.deleted_at is None and row.format in _MIME and (
                row.model_key == f"{prefix}/model.{row.format}"
            ) and (row.state == "staging" or (
                row.state == "saved" and row.preview_status == "ready"
                and row.preview_keys == {view: f"{prefix}/previews/{view}.png" for view in VIEWS}
            ))

        def receipt(row):
            return ImportedAsset(row.id, row.name, row.kind, row.format)

        async with self.db.engine.connect() as conn:
            previous = (await conn.execute(select(assets).where(*scope))).mappings().one_or_none()
        if previous is not None:
            if not same(previous):
                raise ConfigConflict("Import identifier is already reserved.")
            if previous.state == "saved":
                return receipt(previous)

        valid = await self.validator.validate(data)
        keys, objects = immutable_import_objects(valid, data, prefix)
        model_key = f"{prefix}/model.{valid.file_format}"
        async with self.db.engine.begin() as conn:
            await conn.execute(pg_insert(assets).values(
                id=request_id, workspace_id=workspace, created_by=actor, source="upload", kind=kind,
                state="staging", name=name, bucket=self.bucket, model_key=model_key,
                format=valid.file_format, size_bytes=len(data), checksum=digest, preview_keys={},
                preview_status="absent", created_at=func.now(), updated_at=func.now(),
            ).on_conflict_do_nothing(index_elements=["id"]))
            row = (await conn.execute(select(assets).where(*scope))).mappings().one_or_none()
            if not same(row) or row.model_key != model_key or row.format != valid.file_format:
                raise ConfigConflict("Import identifier is already reserved.")
            if row.state == "saved":
                return receipt(row)

        # The immutable manifest is first; incompatible retries cannot overwrite files.
        for key, value, media in objects:
            await self.storage.create_or_same(bucket=self.bucket, key=key, data=value, content_type=media)
        await self.storage.verify_complete(
            bucket=self.bucket, model_key=model_key, source_checksum=digest,
            source_size=len(data), preview_keys=keys,
        )
        async with self.db.engine.begin() as conn:
            current = (await conn.execute(select(assets).where(*scope).with_for_update())).mappings().one_or_none()
            if not same(current) or current.model_key != model_key:
                raise ConfigConflict("Import is no longer available.")
            if current.state == "staging":
                await conn.execute(update(assets).where(*scope).values(
                    state="saved", preview_status="ready", preview_keys=keys, updated_at=func.now(),
                ))
            elif current.preview_status != "ready" or current.preview_keys != keys:
                raise ConfigConflict("Import is no longer available.")
        return ImportedAsset(request_id, name, kind, valid.file_format)
