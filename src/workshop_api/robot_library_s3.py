"""Fixed-bucket Robot Library object adapter; no generic object store API."""

import hashlib
import json
import re
from contextlib import suppress
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from workshop_api.atomic_s3 import (
    _TRANSIENT_SDK,
    StorageIncompatible,
    StorageRetry,
    _check_time,
    _error,
    _ImmutableS3,
    _status,
    _storage_error,
)
from workshop_api.generated_delivery import Blob, ObjectDigestConflict
from workshop_api.robot_library_import import verify_catalog_png
from workshop_api.robot_library_upload import (
    _MIME,
    _SLUG,
    MAX_UPLOAD,
    MAX_VIEW,
    VIEWS,
    RobotStorageConflict,
    RobotStorageUnavailable,
)

_ROWS = "robotic_workshop/robot_library"
_PROBE_KEY = f"{_ROWS}/_readiness/v1.json"
_PROBE_BYTES = b'{"robot_library_storage":1}'
_DIGEST = re.compile(r"[0-9a-f]{64}", re.ASCII)
_MANIFEST = "manifest.json"
_EXTRAS = {"render.glb": (MAX_UPLOAD, _MIME["glb"]),
           "render-metadata.json": (256 * 1024, "application/json")}


def _key_budget(key):
    items = key.split("/") if isinstance(key, str) else []
    if (len(items) not in (6, 7) or "/".join(items[:2]) != _ROWS
            or not all(_SLUG.fullmatch(token) for token in items[2:4])):
        raise RobotStorageConflict("Storage key is outside the Robot Library namespace.")
    try:
        if str(UUID(items[4])) != items[4]:
            raise ValueError
    except ValueError:
        raise RobotStorageConflict("Storage key does not contain a canonical asset ID.") from None
    return _artifact_budget(items[5:])


def _artifact_budget(items):
    leaf = items[-1]
    if len(items) == 2:
        if items[0] == "previews" and leaf in {f"{view}.png" for view in VIEWS}:
            return MAX_VIEW, "image/png"
    elif len(items) == 1 and leaf in _EXTRAS:
        return _EXTRAS[leaf]
    elif len(items) == 1 and leaf == _MANIFEST:
        return 16 * 1024, "application/json"
    elif len(items) == 1 and leaf.startswith("model.") and leaf[6:] in _MIME:
        return MAX_UPLOAD, _MIME[leaf[6:]]
    raise RobotStorageConflict("Storage key does not name a supported Robot Library artifact.")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate manifest field.")
        result[key] = value
    return result


class RobotLibraryS3Store(_ImmutableS3):
    """One private catalog bucket, bounded SDK concurrency and immutable object writes."""

    _budget = staticmethod(_key_budget)
    _probe_key = _PROBE_KEY

    async def _catalog_call(self, operation, *args):
        try:
            return await self._call(operation, *args)
        except ObjectDigestConflict:
            raise RobotStorageConflict(
                "Stored bytes differ from this retry. Restart with a new upload ID; "
                "the existing draft was not modified."
            ) from None
        except (StorageRetry, StorageIncompatible):
            raise RobotStorageUnavailable("Private Robot Library storage is unavailable.") from None

    async def create_or_same(self, *, bucket: str, key: str, data: bytes,
                             content_type: str) -> None:
        limit, media = self._budget(key)
        if (bucket != self._bucket or type(data) is not bytes
                or not 0 < len(data) <= limit or content_type != media):
            raise RobotStorageConflict("Robot Library object is outside its allowed storage scope.")
        await self._catalog_call(self._put, key, Blob.of(data, media))

    async def assert_ready(self):
        """Opt-in preflight that creates one fixed marker then verifies true 412 and GET."""
        await self._catalog_call(self._probe)

    def _probe(self, deadline):
        marker = Blob.of(_PROBE_BYTES, "application/json")
        self._put(self._probe_key, marker, deadline)
        _check_time(deadline)
        try:
            self._client.put_object(
                Bucket=self._bucket, Key=self._probe_key, Body=marker.data, IfNoneMatch="*",
                ContentType=marker.content_type, ContentLength=len(marker.data),
            )
        except ClientError as error:
            status, code = _error(error)
            if (status, code) != (412, "PreconditionFailed"):
                raise _storage_error(status, code) from None
        except _TRANSIENT_SDK:
            raise StorageRetry("Readiness marker result is unconfirmed.") from None
        except BotoCoreError:
            raise StorageIncompatible("S3 client cannot prove conditional writes.") from None
        else:
            raise StorageIncompatible("Storage readiness requires genuine conditional writes.")
        self._verify(self._probe_key, marker, deadline)

    async def verify_complete(self, *, bucket: str, model_key: str, source_checksum: str,
                              source_size: int, preview_keys: dict[str, str]):
        limit, _ = self._budget(model_key)
        prefix, leaf = model_key.rsplit("/", 1)
        if (bucket != self._bucket or not leaf.startswith("model.")
                or not isinstance(source_checksum, str) or not _DIGEST.fullmatch(source_checksum)
                or type(source_size) is not int or not 0 < source_size <= limit
                or preview_keys != {name: f"{prefix}/previews/{name}.png" for name in VIEWS}):
            raise RobotStorageConflict("Robot Library object metadata is inconsistent.")
        await self._catalog_call(self._complete, prefix, model_key, leaf[6:],
                                 source_checksum, source_size, preview_keys)

    async def read_published_preview(self, *, bucket: str, model_key: str, source_checksum: str,
                                     view: str) -> bytes:
        self._budget(model_key)
        prefix, leaf = model_key.rsplit("/", 1)
        if (bucket != self._bucket or not leaf.startswith("model.")
                or view not in VIEWS or not isinstance(source_checksum, str)
                or not _DIGEST.fullmatch(source_checksum)):
            raise RobotStorageConflict("Preview is outside the allowed Robot Library image scope.")
        return await self._catalog_call(self._preview, prefix, leaf[6:], source_checksum, view)

    async def read_assembly_artifact(self, *, bucket, model_key, source_checksum, source_size,
                                     rig_metadata=False):
        limit, _ = self._budget(model_key)
        prefix, leaf = model_key.rsplit("/", 1)
        if (bucket != self._bucket or not leaf.startswith("model.")
                or not _DIGEST.fullmatch(source_checksum)
                or type(source_size) is not int or not 0 < source_size <= limit
                or rig_metadata and leaf == "model.glb"):
            raise RobotStorageConflict("Assembly source is outside the Robot Library scope.")
        return await self._catalog_call(
            self._assembly_artifact, prefix, leaf[6:], source_checksum, source_size, rig_metadata,
        )

    def _assembly_artifact(self, prefix, fmt, checksum, size, metadata, deadline):
        spec = self._manifest(prefix, fmt, checksum, deadline)
        name = "render-metadata.json" if metadata else f"model.{fmt}"
        expected = spec["render_artifacts"][name] if metadata else checksum
        actual, raw = self._read(
            f"{prefix}/{name}", deadline, retain=True, expected_length=None if metadata else size,
        )
        if actual != expected:
            raise ObjectDigestConflict("Robot Library assembly artifact digest differs.")
        return bytes(raw)

    def _preview(self, prefix, fmt, digest, view, deadline):
        manifest = self._manifest(prefix, fmt, digest, deadline)
        actual, data = self._read(f"{prefix}/previews/{view}.png", deadline, retain=True)
        if actual != manifest["previews"][view]:
            raise ObjectDigestConflict("Robot Library stored preview digest differs.")
        data = bytes(data)
        try:
            verify_catalog_png(data)
        except ValueError:
            raise StorageIncompatible("Robot Library stored preview is invalid.") from None
        _check_time(deadline)
        return data

    def _manifest(self, prefix, fmt, digest, deadline):
        manifest_key = f"{prefix}/{_MANIFEST}"
        _, raw = self._read(manifest_key, deadline, retain=True)
        try:
            spec = json.loads(raw, object_pairs_hook=_unique)
            if not isinstance(spec, dict) or set(spec) != {"model", "format", "previews", "render_artifacts"}:
                raise ValueError
            if spec["model"] != digest or spec["format"] != fmt:
                raise ValueError
            expected_art = {"render-metadata.json"} if fmt == "glb" else set(_EXTRAS)
            if not isinstance(spec["render_artifacts"], dict) or set(spec["render_artifacts"]) != expected_art:
                raise ValueError
            if not isinstance(spec["previews"], dict) or set(spec["previews"]) != set(VIEWS):
                raise ValueError
            digests = (*spec["previews"].values(), *spec["render_artifacts"].values())
            if any(not isinstance(value, str) or not _DIGEST.fullmatch(value) for value in digests):
                raise ValueError
        except (ValueError, RecursionError, UnicodeError):
            raise StorageIncompatible("Robot Library manifest does not match the required artifacts.") from None
        return spec

    def _complete(self, prefix, model_key, fmt, digest, size, preview_keys, deadline):
        spec = self._manifest(prefix, fmt, digest, deadline)
        checks = {preview_keys[name]: value for name, value in spec["previews"].items()}
        checks.update({f"{prefix}/{name}": value for name, value in spec["render_artifacts"].items()})
        checks[model_key] = digest
        for key, expected in checks.items():
            actual, _ = self._read(key, deadline, expected_length=size if key == model_key else None)
            if actual != expected:
                raise ObjectDigestConflict("Robot Library stored object digest differs.")

    def _read(self, key, deadline, *, retain=False, expected_length=None):
        limit, media = self._budget(key)
        _check_time(deadline)
        body = None
        try:
            result = self._client.get_object(Bucket=self._bucket, Key=key)
            body = result.get("Body")
            size = result.get("ContentLength")
            if (_status(result) != 200 or body is None or type(size) is not int or not 0 < size <= limit
                    or (expected_length is not None and size != expected_length)
                    or result.get("ContentType") != media or bool(result.get("ContentEncoding"))):
                raise StorageIncompatible("Robot Library object metadata cannot be verified.")
            checksum = hashlib.sha256()
            chunks = bytearray() if retain else None
            remaining = size
            while remaining:
                _check_time(deadline)
                data = body.read(min(64 * 1024, remaining))
                if not isinstance(data, bytes) or not 0 < len(data) <= remaining:
                    raise StorageRetry("Robot Library object read was incomplete.")
                remaining -= len(data)
                checksum.update(data)
                if chunks is not None:
                    chunks.extend(data)
            _check_time(deadline)
            if body.read(1) != b"":
                raise StorageRetry("Robot Library object did not match its declared size.")
            _check_time(deadline)
            return checksum.hexdigest(), chunks
        except ClientError as exc:
            raise _storage_error(*_error(exc), comparing=True) from None
        except _TRANSIENT_SDK:
            raise StorageRetry("Robot Library object could not be verified.") from None
        except BotoCoreError:
            raise StorageIncompatible("S3 client cannot verify Robot Library contents.") from None
        finally:
            if body is not None:
                with suppress(OSError):
                    body.close()
