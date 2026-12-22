"""Read one verified saved assembly PNG; never read model objects."""

import hashlib
import json
import re
from contextlib import closing
from typing import Protocol
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from .atomic_s3 import StorageIncompatible, StorageRetry, _check_time, _key_limits, _status
from .generated_delivery import VIEWS
from .generated_preview import PreviewMissing, S3PreviewReader, View
from .robot_library_import import verify_catalog_png

_SHA = re.compile(r"[a-f0-9]{64}")


class SavedAssemblyPreviewReader(Protocol):
    async def read_saved(self, *, bucket: str, workspace_id: UUID, asset_id: UUID,
                         checksum: str, view: View) -> bytes: ...


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError
        out[key] = value
    return out


class S3SavedAssemblyPreviewReader(S3PreviewReader):
    async def read_saved(self, *, bucket, workspace_id, asset_id, checksum, view):
        if (bucket != self._bucket or not isinstance(workspace_id, UUID) or not isinstance(asset_id, UUID)
                or view not in VIEWS or not isinstance(checksum, str) or not _SHA.fullmatch(checksum)):
            raise StorageIncompatible("Saved assembly preview is outside the private scope.")
        root = f"robotic_workshop/workspaces/{workspace_id}/assets/{asset_id}"
        return await self._call(self._read_saved, root, checksum, view)

    def _read_saved(self, root, checksum, view, deadline):
        key = f"{root}/assembly-preview-manifest.json"
        maximum, media = _key_limits(key)
        _check_time(deadline)
        try:
            result = self._client.get_object(Bucket=self._bucket, Key=key)
            body = result.get("Body")
            if body is None:
                raise ValueError
            with closing(body):
                size = result.get("ContentLength")
                if (_status(result) != 200 or type(size) is not int or not 0 < size <= maximum
                        or result.get("ContentType") != media or result.get("ContentEncoding")):
                    raise ValueError
                raw = bytearray()
                while len(raw) < size:
                    _check_time(deadline)
                    chunk = body.read(min(16384, size-len(raw)))
                    if not isinstance(chunk, bytes) or not 0 < len(chunk) <= size-len(raw):
                        raise ValueError
                    raw.extend(chunk)
                if body.read(1) != b"":
                    raise ValueError
        except ClientError as exc:
            if _status(exc.response) == 404:
                raise PreviewMissing("Saved assembly preview is unavailable.") from None
            raise StorageRetry("Private assembly preview storage is temporarily unavailable.") from None
        except (BotoCoreError, OSError):
            raise StorageRetry("Private assembly preview storage is temporarily unavailable.") from None
        except ValueError:
            raise StorageIncompatible("Saved assembly preview metadata is invalid.") from None

        try:
            manifest = json.loads(raw, object_pairs_hook=_unique)
            views = manifest["views"]
            if (set(manifest) != {"assembly", "sources", "views"} or manifest["assembly"] != checksum
                    or not _SHA.fullmatch(manifest["sources"]) or set(views) != set(VIEWS)):
                raise ValueError
            for entry in views.values():
                if (set(entry) != {"contentType", "sha256", "size"}
                        or entry["contentType"] != "image/png"
                        or not _SHA.fullmatch(entry["sha256"])
                        or type(entry["size"]) is not int or not 0 < entry["size"] <= 1024**2):
                    raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise StorageIncompatible("Saved assembly preview metadata is invalid.") from None

        key = f"{root}/assembly-previews/{view}.png"
        payload, _ = self._read(key, 1024**2, "image/png", deadline)
        if len(payload) != views[view]["size"] or hashlib.sha256(payload).hexdigest() != views[view]["sha256"]:
            raise StorageIncompatible("Saved assembly PNG differs from its private manifest.")
        try:
            verify_catalog_png(payload)
        except ValueError:
            raise StorageIncompatible("Saved assembly PNG is invalid.") from None
        _check_time(deadline)
        return payload
