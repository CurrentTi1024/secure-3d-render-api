"""Narrow, opt-in S3 adapter for immutable generated deliveries."""
import asyncio
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    IncompleteReadError,
    ReadTimeoutError,
    ResponseStreamingError,
)

from .generated_delivery import VIEWS, Blob, ObjectDigestConflict
from .generation_worker import InvalidDelivery
from .schemas import MAX_UPLOAD_BYTES

_TRANSIENT_SDK = (
    ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError,
    IncompleteReadError, ReadTimeoutError, ResponseStreamingError,
)
_RETRYABLE_CODES = {408, 429, 500, 502, 503, 504}
_UNSUPPORTED = {"InvalidRequest", "NotImplemented", "UnsupportedHeader"}


class StorageRetry(OSError):
    """Unconfirmed result; retry the same immutable delivery."""


class StorageIncompatible(InvalidDelivery):
    """Endpoint cannot safely honor the storage contract."""


@dataclass(frozen=True)
class S3Limits:
    slots: int = 2
    queue_seconds: float = 3
    connect_seconds: float = 3
    read_seconds: float = 5
    operation_seconds: float = 20
    shutdown_seconds: float = 5

    def __post_init__(self):
        if not (type(self.slots) is int and 1 <= self.slots <= 8 and 0 < self.queue_seconds <= 30
                and 0 < self.connect_seconds <= 30 and 0 < self.read_seconds <= 30
                and 0 < self.operation_seconds <= 120 and 0 <= self.shutdown_seconds <= 30):
            raise ValueError("Object storage transport bounds are invalid.")


def sdk_client(
    *, endpoint: str, access_key: str, secret_key: str, region: str, limits: S3Limits,
    ca_file: str | None = None, allow_loopback_http: bool = False,
):
    """Only a fixed, configured origin; sign using the public boto3 client."""
    target = urlsplit(endpoint)
    if (target.scheme not in {"https", "http"} or not target.hostname or target.username is not None
            or target.path not in {"", "/"} or target.query or target.fragment
            or not access_key or not secret_key or not region):
        raise ValueError("An explicit private S3 origin and service credentials are required.")
    if target.scheme == "http" and (
        not allow_loopback_http or target.hostname not in {"127.0.0.1", "::1"}
    ):
        raise ValueError("Plain HTTP object storage is limited to explicit loopback tests.")
    return boto3.session.Session().client(
        "s3", endpoint_url=endpoint, region_name=region,
        aws_access_key_id=access_key, aws_secret_access_key=secret_key, verify=ca_file or True,
        config=Config(
            signature_version="s3v4", s3={"addressing_style": "path", "payload_signing_enabled": True},
            retries={"total_max_attempts": 1, "mode": "standard"}, proxies={},
            connect_timeout=limits.connect_seconds, read_timeout=limits.read_seconds,
            max_pool_connections=limits.slots,
            request_checksum_calculation="when_required", response_checksum_validation="when_required",
        ),
    )


class _BoundedS3:
    """Shared bounded S3 transport; one instance and event loop per process."""

    def __init__(self, client, *, bucket: str, limits: S3Limits = S3Limits()):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ValueError("A valid private bucket is required.")
        self._client, self._bucket, self._limits = client, bucket, limits
        self._executor = ThreadPoolExecutor(max_workers=limits.slots, thread_name_prefix="atomic-s3")
        self._slots = asyncio.Semaphore(limits.slots)
        self._inflight = set()
        self._closed = self._client_closed = False

    async def _call(self, operation, *args):
        if self._closed:
            raise StorageRetry("Object storage is shutting down.")
        try:
            async with asyncio.timeout(self._limits.queue_seconds):
                await self._slots.acquire()
        except TimeoutError:
            raise StorageRetry("Object storage concurrency is full; retry later.") from None
        try:
            if self._closed:
                raise StorageRetry("Object storage is shutting down.")
            future = asyncio.get_running_loop().run_in_executor(
                self._executor, operation, *args, monotonic() + self._limits.operation_seconds,
            )
        except BaseException:
            self._slots.release()
            raise
        self._inflight.add(future)
        future.add_done_callback(self._completed)
        try:
            async with asyncio.timeout(self._limits.operation_seconds):
                return await asyncio.shield(future)
        except TimeoutError:
            # A canceled waiter must not free capacity for an SDK call still draining.
            raise StorageRetry("Storage deadline expired; result is unconfirmed.") from None

    def _completed(self, future):
        self._inflight.discard(future)
        self._slots.release()
        if not future.cancelled():
            future.exception()

    async def aclose(self) -> bool:
        """Stop accepting work; return False if SDK calls have not drained at the deadline."""
        self._closed = True
        self._executor.shutdown(wait=False)
        if self._inflight:
            _, pending = await asyncio.wait(tuple(self._inflight), timeout=self._limits.shutdown_seconds)
            if pending:
                return False
        if not self._client_closed:
            self._client.close()
            self._client_closed = True
        return True

class _ImmutableS3(_BoundedS3):
    """Shared private immutable write semantics; subclasses enforce distinct key policies."""

    def _put(self, key, blob, deadline):
        if hashlib.sha256(blob.data).hexdigest() != blob.sha256:
            raise StorageIncompatible("Delivery object digest does not match its submitted bytes.")
        _check_time(deadline)
        try:
            result = self._client.put_object(
                Bucket=self._bucket, Key=key, Body=blob.data, IfNoneMatch="*",
                ContentType=blob.content_type, ContentLength=len(blob.data),
            )
        except ClientError as error:
            status, code = _error(error)
            if (status, code) == (412, "PreconditionFailed"):
                self._verify(key, blob, deadline)
                return
            raise _storage_error(status, code) from None
        except _TRANSIENT_SDK:
            raise StorageRetry("Conditional write outcome is unconfirmed; retry the same result.") from None
        except BotoCoreError:
            raise StorageIncompatible("S3 client cannot make the required conditional write.") from None
        if _status(result) != 200:
            raise StorageIncompatible("S3 returned an incompatible conditional write response.")
        _check_time(deadline)
        if _assembly_object(key):
            # This newly introduced format must read back the committed bytes even on
            # initial 200 before PostgreSQL may make the manifest available.
            self._verify(key, blob, deadline)

    def _verify(self, key, blob, deadline):
        _check_time(deadline)
        try:
            result = self._client.get_object(Bucket=self._bucket, Key=key)
            body = result.get("Body")
            if body is None:
                raise StorageIncompatible("S3 returned no readable object body.")
            try:
                size = result.get("ContentLength")
                if _status(result) != 200 or type(size) is not int or size < 0:
                    raise StorageIncompatible("Existing S3 object length cannot be verified.")
                if _assembly_object(key) and (result.get("ContentType") != blob.content_type
                                              or result.get("ContentEncoding")):
                    raise ObjectDigestConflict("An immutable assembly object has a different content type.")
                if size != len(blob.data):
                    raise ObjectDigestConflict("An immutable delivery object already has different bytes.")
                digest, read = hashlib.sha256(), 0
                while read < size:
                    _check_time(deadline)
                    chunk = body.read(min(64 * 1024, size - read))
                    if not isinstance(chunk, bytes) or not chunk or len(chunk) > size - read:
                        raise StorageRetry("Existing delivery object read was incomplete.")
                    digest.update(chunk)
                    read += len(chunk)
                _check_time(deadline)
                if body.read(1) != b"":
                    raise StorageRetry("Existing object body did not match its declared size.")
                _check_time(deadline)
                if digest.hexdigest() != blob.sha256:
                    raise ObjectDigestConflict("An immutable delivery object already has different bytes.")
            finally:
                body.close()
        except ClientError as error:
            raise _storage_error(*_error(error), comparing=True) from None
        except _TRANSIENT_SDK:
            raise StorageRetry("Existing delivery object could not be fully verified.") from None
        except BotoCoreError:
            raise StorageIncompatible("S3 client cannot read the conditional conflict object.") from None



class S3AtomicObjectStore(_ImmutableS3):
    """Write or verify immutable data in the configured private delivery bucket."""

    async def create_or_same(self, *, bucket: str, key: str, blob: Blob) -> None:
        limit, media = _key_limits(key)
        if (bucket != self._bucket or not isinstance(blob, Blob) or not isinstance(blob.data, bytes)
                or not 0 < len(blob.data) <= limit or blob.content_type != media):
            raise StorageIncompatible("Delivery object is outside its bucket, byte or content-type budget.")
        await self._call(self._put, key, blob)

def _status(response):
    return response.get("ResponseMetadata", {}).get("HTTPStatusCode")


def _error(error):
    return _status(error.response), error.response.get("Error", {}).get("Code")


def _storage_error(status, code, *, comparing=False):
    if code in _UNSUPPORTED or status in {400, 401, 403, 405, 501}:
        return StorageIncompatible("S3 endpoint rejected required conditional delivery operations.")
    if (status, code) == (409, "ConditionalRequestConflict") or status in _RETRYABLE_CODES:
        return StorageRetry("Conditional result is unconfirmed; retry the same immutable delivery.")
    if comparing and (status, code) == (404, "NoSuchKey"):
        return StorageRetry("Conditional conflict object was not available for verification.")
    return StorageIncompatible("S3 returned an incompatible conditional delivery response.")


def _check_time(deadline):
    if monotonic() >= deadline:
        raise StorageRetry("Storage deadline expired; result is unconfirmed.")


def _assembly_object(key):
    return key.rsplit("/", 1)[-1] in {"assembly.json", "assembly-preview-manifest.json"} or (
        key.rsplit("/", 2)[-2] == "assembly-previews"
    )


def _key_limits(key):
    parts = key.split("/") if isinstance(key, str) else []
    message = "Object key is outside the normalized generated delivery namespace."
    if len(parts) not in {6, 7} or parts[:2] != ["robotic_workshop", "workspaces"] or parts[3] != "assets":
        raise StorageIncompatible(message)
    try:
        if any(str(UUID(value)) != value for value in (parts[2], parts[4])):
            raise ValueError
    except ValueError:
        raise StorageIncompatible(message) from None
    if len(parts) == 6:
        caps = {"delivery-manifest.json": (16 * 1024, "application/json"),
                "assembly.json": (512 * 1024, "application/json"),
                "assembly-preview-manifest.json": (16 * 1024, "application/json"),
                "model.glb": (MAX_UPLOAD_BYTES, "model/gltf-binary"),
                "robot.zip": (MAX_UPLOAD_BYTES, "application/zip")}
        if parts[-1] in caps:
            return caps[parts[-1]]
    elif parts[-2] == "previews":
        view, _, suffix = parts[-1].partition(".")
        if view in VIEWS and suffix in {"png", "jpeg"}:
            return 4 * 1024**2, f"image/{suffix}"
    elif parts[-2] == "assembly-previews":
        view, _, suffix = parts[-1].partition(".")
        if view in VIEWS and suffix == "png":
            return 1024**2, "image/png"
    raise StorageIncompatible(message)
