"""Read only canonical, bounded, private preview objects."""
import contextlib
from typing import Literal, Protocol

from botocore.exceptions import BotoCoreError, ClientError

from .atomic_s3 import (
    StorageIncompatible,
    StorageRetry,
    _BoundedS3,
    _check_time,
    _key_limits,
    _status,
)
from .generated_delivery import Limits, _image
from .generation_worker import InvalidDelivery

View = Literal["front", "back", "left", "right", "top", "bottom"]
_limits = Limits()


class PreviewMissing(LookupError):
    """Preview key not available."""


class PreviewReader(Protocol):
    async def read(self, *, bucket: str, key: str) -> tuple[bytes, str]: ...


class S3PreviewReader(_BoundedS3):
    async def read(self, *, bucket: str, key: str) -> tuple[bytes, str]:
        limit, media = _key_limits(key)
        if bucket != self._bucket or media not in {"image/png", "image/jpeg"}:
            raise StorageIncompatible("Preview is outside the allowed image namespace.")
        return await self._call(self._read, key, min(limit, _limits.image_bytes), media)

    def _read(self, key, limit, media, deadline):
        _check_time(deadline)
        try:
            result = self._client.get_object(Bucket=self._bucket, Key=key)
            body = result.get("Body")
            if body is None:
                raise StorageIncompatible("Preview response body is missing.")
            with contextlib.closing(body):
                size = result.get("ContentLength")
                if (_status(result) != 200 or result.get("ContentType") != media
                        or type(size) is not int or not 0 < size <= limit
                        or bool(result.get("ContentEncoding"))):
                    raise StorageIncompatible("Preview response metadata is invalid.")
                data = bytearray()
                while len(data) <= size:
                    _check_time(deadline)
                    chunk = body.read(min(64 * 1024, size + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
            if len(data) != size:
                raise StorageIncompatible("Preview response length is inconsistent.")
            _check_time(deadline)
            payload = bytes(data)
            format_, _ = _image(payload, _limits.max_image_side, _limits.max_image_pixels)
            if f"image/{format_.lower()}" != media:
                raise StorageIncompatible("Preview content type does not match bytes.")
            _check_time(deadline)
            return payload, media
        except ClientError as error:
            if (_status(error.response), error.response.get("Error", {}).get("Code")) == (
                    404, "NoSuchKey"):
                raise PreviewMissing("Preview is unavailable.") from None
            raise StorageRetry("Private preview storage is unavailable.") from None
        except (BotoCoreError, OSError):
            raise StorageRetry("Private preview storage is unavailable.") from None
        except InvalidDelivery:
            raise StorageIncompatible("Stored preview is not a valid supported image.") from None
