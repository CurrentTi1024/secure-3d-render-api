"""Private immutable object storage for Workshop V2.3.

Each operation uses a server-assigned key, conditional creation, and byte readback.
A timeout means unconfirmed, never permission to replace a conflicting object.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import BinaryIO
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

_MAX_OBJECT = 250_000_000
_KEY = re.compile(r"^[A-Za-z0-9_./-]{1,1024}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")
_MIME = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}$")


@dataclass(frozen=True)
class S3Limits:
    slots: int = 4
    queue_seconds: float = 3
    connect_seconds: float = 3
    read_seconds: float = 30
    operation_seconds: float = 120
    shutdown_seconds: float = 5

    def __post_init__(self):
        if not (
            type(self.slots) is int
            and 1 <= self.slots <= 8
            and 0 < self.queue_seconds <= 30
            and 0 < self.connect_seconds <= 30
            and 0 < self.read_seconds <= 30
            and 0 < self.operation_seconds <= 120
            and 0 <= self.shutdown_seconds <= 30
        ):
            raise ValueError("Invalid storage operation limits.")


def sdk_client(
    *,
    endpoint,
    access_key,
    secret_key,
    region,
    limits,
    ca_file=None,
    allow_loopback_http=False,
    allow_compose_local=False,
):
    uri = urlsplit(endpoint)
    if (
        uri.scheme not in ("https", "http")
        or not uri.hostname
        or uri.username
        or uri.password
        or uri.path not in ("", "/")
        or uri.query
        or uri.fragment
        or not access_key
        or not secret_key
        or not region
    ):
        raise ValueError("An explicit private S3 origin and credentials are required.")
    if allow_compose_local and (ca_file or uri.hostname != "minio" or uri.port != 9000):
        raise ValueError("Compose plaintext is restricted to its isolated local MinIO.")
    if uri.scheme == "http" and not (
        allow_compose_local
        or (allow_loopback_http and uri.hostname in ("127.0.0.1", "::1", "localhost"))
    ):
        raise ValueError("Plain storage HTTP is limited to isolated local tests.")
    return boto3.session.Session().client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        verify=ca_file or True,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path", "payload_signing_enabled": True},
            retries={"total_max_attempts": 1, "mode": "standard"},
            proxies={},
            connect_timeout=limits.connect_seconds,
            read_timeout=limits.read_seconds,
            max_pool_connections=limits.slots,
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


@dataclass(frozen=True)
class ObjectData:
    data: bytes
    content_type: str
    etag: str


class V23ObjectStore:
    """One store per process; bounded network operations and readback."""

    def __init__(
        self,
        client,
        *,
        bucket: str,
        limits: S3Limits = S3Limits(
            slots=4,
            operation_seconds=120,
            read_seconds=30,
        ),
    ):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ValueError("Invalid private object bucket.")
        self.bucket = bucket
        self._client = client
        self._limits = limits
        self._executor = ThreadPoolExecutor(
            max_workers=limits.slots, thread_name_prefix="v23-s3"
        )
        self._slots = asyncio.Semaphore(limits.slots)
        self._inflight: set[asyncio.Future] = set()
        self._closed = False

    @classmethod
    def configure(
        cls,
        *,
        endpoint,
        bucket,
        access_key,
        secret_key,
        region,
        ca_file=None,
        allow_loopback_http=False,
        allow_compose_local=False,
    ):
        if allow_compose_local and bucket != "workshop-local":
            raise ValueError(
                "Compose local storage requires the dedicated workshop-local bucket."
            )
        limits = S3Limits(slots=4, operation_seconds=120, read_seconds=30)
        client = sdk_client(
            endpoint=endpoint,
            access_key=access_key,
            secret_key=secret_key,
            region=region,
            ca_file=ca_file,
            limits=limits,
            allow_loopback_http=allow_loopback_http,
            allow_compose_local=allow_compose_local,
        )
        return cls(client, bucket=bucket, limits=limits)

    def _key(self, bucket, key):
        if (
            bucket != self.bucket
            or not isinstance(key, str)
            or not _KEY.fullmatch(key)
            or not key.startswith("robotic_workshop/")
            or any(p in ("", ".", "..") for p in key.split("/"))
        ):
            raise ValueError("Object is outside its assigned private storage scope.")

    @staticmethod
    def _budget(size):
        if type(size) is not int or not 0 < size <= _MAX_OBJECT:
            raise ValueError("Object exceeds its byte budget.")

    @staticmethod
    def _metadata(content_type, sha256):
        if not isinstance(content_type, str) or not _MIME.fullmatch(content_type):
            raise ValueError("Unsupported object media type.")
        if not isinstance(sha256, str) or not _HASH.fullmatch(sha256):
            raise ValueError("Invalid object digest.")

    @staticmethod
    def _deadline(deadline):
        if monotonic() >= deadline:
            raise OSError("Object storage deadline expired.")

    @staticmethod
    def _handle(error):
        code = error.response.get("Error", {}).get("Code")
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status == 404 or code in ("NoSuchKey", "NotFound"):
            return FileNotFoundError("Private object is unavailable.")
        return OSError("Object storage could not confirm the operation.")

    async def _call(self, fn, *args, cleanup=None):
        submitted = False
        acquired = False
        try:
            if self._closed:
                raise OSError("Object storage is shutting down.")
            try:
                async with asyncio.timeout(self._limits.queue_seconds):
                    await self._slots.acquire()
                acquired = True
            except TimeoutError:
                raise OSError("Object storage capacity is busy.") from None
            if self._closed:
                raise OSError("Object storage is shutting down.")
            future = asyncio.get_running_loop().run_in_executor(
                self._executor, fn, *args, monotonic() + self._limits.operation_seconds
            )
            submitted = True
            self._inflight.add(future)

            def finished(f):
                self._inflight.discard(f)
                self._slots.release()
                if cleanup is not None:
                    cleanup()
                if not f.cancelled():
                    f.exception()

            future.add_done_callback(finished)
            try:
                async with asyncio.timeout(self._limits.operation_seconds):
                    return await asyncio.shield(future)
            except TimeoutError:
                # Executor still owns both the slot and stream until SDK drains.
                raise OSError("Object storage result is not confirmed.") from None
        finally:
            if not submitted:
                if acquired:
                    self._slots.release()
                if cleanup is not None:
                    cleanup()

    def _read(self, key, max_bytes, expected, retain, deadline):
        self._deadline(deadline)
        try:
            obj = self._client.get_object(Bucket=self.bucket, Key=key)
            body = obj.get("Body")
            if body is None:
                raise OSError("Object storage returned no body.")
            try:
                size, media, etag = (
                    obj.get("ContentLength"),
                    obj.get("ContentType"),
                    obj.get("ETag"),
                )
                if (
                    type(size) is not int
                    or size < 1
                    or size > max_bytes
                    or not isinstance(media, str)
                    or not _MIME.fullmatch(media)
                    or not isinstance(etag, str)
                    or not 0 < len(etag) <= 256
                    or obj.get("ContentEncoding") not in (None, "", "identity")
                ):
                    raise ValueError("Private object metadata is invalid.")
                if expected and (size != expected[1] or media != expected[2]):
                    raise ValueError("Existing object does not match the assigned metadata.")
                digest = hashlib.sha256()
                remaining = size
                collected = bytearray() if retain else None
                while remaining:
                    self._deadline(deadline)
                    chunk = body.read(min(65536, remaining))
                    if not isinstance(chunk, bytes) or not chunk or len(chunk) > remaining:
                        raise OSError("Private object read was incomplete.")
                    digest.update(chunk)
                    if collected is not None:
                        collected.extend(chunk)
                    remaining -= len(chunk)
                self._deadline(deadline)
                if body.read(1):
                    raise ValueError("Private object body exceeded its declared size.")
                if expected and digest.hexdigest() != expected[0]:
                    raise ValueError("Existing object digest differs from assigned content.")
                if collected is None:
                    return etag
                return ObjectData(bytes(collected), media, etag)
            finally:
                body.close()
        except ClientError as error:
            raise self._handle(error) from None
        except BotoCoreError:
            raise OSError("Private object read could not be confirmed.") from None

    def _put_file(self, key, file, content_type, sha256, size, deadline):
        file.seek(0)
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            self._deadline(deadline)
            chunk = file.read(min(65536, remaining))
            if not isinstance(chunk, bytes) or not chunk or len(chunk) > remaining:
                raise ValueError("The source file is incomplete.")
            digest.update(chunk)
            remaining -= len(chunk)
        if file.read(1) or digest.hexdigest() != sha256:
            raise ValueError("Source bytes differ from the assigned digest.")
        file.seek(0)
        self._deadline(deadline)
        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=file,
                ContentLength=size,
                ContentType=content_type,
                IfNoneMatch="*",
            )
            if response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200:
                raise OSError("Conditional creation was not confirmed.")
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = error.response.get("Error", {}).get("Code")
            if status != 412 and code != "PreconditionFailed":
                raise self._handle(error) from None
        except BotoCoreError:
            raise OSError("Conditional creation was not confirmed.") from None
        # A 412 is a successful replay only after exact byte and MIME validation.
        return self._read(key, size, (sha256, size, content_type), False, deadline)

    async def put_file(
        self, bucket: str, key: str, file: BinaryIO, content_type: str, sha256: str, size: int
    ) -> str:
        self._key(bucket, key)
        self._budget(size)
        self._metadata(content_type, sha256)
        # The request parser may close its stream after an ambiguous timeout.
        # Duplicate an actual spool descriptor (rolling SpooledTemporaryFile to disk)
        # or retain independent immutable in-memory bytes until the executor drains.
        if isinstance(file, io.BytesIO):
            owned = io.BytesIO(file.getvalue())
        else:
            try:
                owned = os.fdopen(os.dup(file.fileno()), "rb")
            except (OSError, ValueError, AttributeError):
                raise ValueError("A seekable owned upload stream is required.") from None
        return await self._call(
            self._put_file, key, owned, content_type, sha256, size, cleanup=owned.close
        )

    async def put_bytes(self, bucket: str, key: str, data: bytes, content_type: str) -> str:
        if type(data) is not bytes:
            raise ValueError("Expected bytes.")
        # The executor owns this temporary stream until the SDK operation drains.
        return await self.put_file(
            bucket,
            key,
            io.BytesIO(data),
            content_type,
            hashlib.sha256(data).hexdigest(),
            len(data),
        )

    async def verify(self, bucket, key, sha256, size, content_type) -> str:
        self._key(bucket, key)
        self._budget(size)
        self._metadata(content_type, sha256)
        return await self._call(self._read, key, size, (sha256, size, content_type), False)

    async def get(self, bucket: str, key: str, max_bytes: int) -> ObjectData:
        self._key(bucket, key)
        self._budget(max_bytes)
        # Large source files must use verify/spooled reads rather than allocating a video in heap.
        if max_bytes > 32 * 1024 * 1024:
            raise ValueError("Use streaming object verification for large files.")
        return await self._call(self._read, key, max_bytes, None, True)

    def _list_candidate(self, prefix, with_age, deadline):
        self._deadline(deadline)
        try:
            result = self._client.list_objects_v2(
                Bucket=self.bucket, Prefix=prefix, MaxKeys=129
            )
        except ClientError as error:
            raise self._handle(error) from None
        except BotoCoreError:
            raise OSError("Candidate listing could not be confirmed.") from None
        entries = result.get("Contents", [])
        if (
            not isinstance(entries, list)
            or len(entries) > 128
            or result.get("IsTruncated") is True
        ):
            raise OSError("Candidate object count exceeded its recovery budget.")
        keys = []
        aged = []
        for entry in entries:
            key = entry.get("Key") if isinstance(entry, dict) else None
            if not isinstance(key, str) or not key.startswith(prefix):
                raise OSError("Object storage returned an unexpected candidate key.")
            self._key(self.bucket, key)
            keys.append(key)
            if with_age:
                modified = entry.get("LastModified")
                if (
                    not isinstance(modified, datetime)
                    or modified.tzinfo is None
                    or modified.utcoffset() is None
                ):
                    raise OSError(
                        "Object storage did not provide an authoritative modified time."
                    )
                aged.append({"key": key, "lastModified": modified})
        if len(set(keys)) != len(keys):
            raise OSError("Object storage returned duplicate candidate keys.")
        return aged if with_age else keys

    async def list_prefix(self, bucket: str, prefix: str) -> list[str]:
        """List only one fenced edit operation's immutable candidate folder.

        Deliberately cannot list team or asset roots, library folders, or arbitrary keys.
        """
        if not isinstance(prefix, str):
            raise ValueError("Invalid edit candidate prefix.")
        clean = prefix.rstrip("/")
        self._key(bucket, clean)
        if not re.fullmatch(
            r"robotic_workshop/3d_workbench/[A-Za-z0-9_-]+/\d{4}/\d{2}/\d{2}/"
            r"assets/[a-f0-9-]{36}/ops/[a-f0-9-]{36}",
            clean,
        ):
            raise ValueError("Only an individual edit candidate may be listed.")
        return await self._call(self._list_candidate, clean + "/", False)

    async def list_job_input(self, bucket: str, prefix: str) -> list[dict]:
        """Bounded recovery listing for one known durable Job's isolated input subtree."""
        if not isinstance(prefix, str):
            raise ValueError("Invalid job input prefix.")
        clean = prefix.rstrip("/")
        self._key(bucket, clean)
        if not re.fullmatch(
            r"robotic_workshop/3d_workbench/[A-Za-z0-9_-]+/\d{4}/\d{2}/\d{2}/"
            r"jobs/[a-f0-9-]{36}/input",
            clean,
        ):
            raise ValueError("Only an individual job input subtree may be listed.")
        return await self._call(self._list_candidate, clean + "/", True)

    async def list_creation_prefix(self, bucket: str, prefix: str) -> list[str]:
        """Bounded listing for exactly one fenced initial model/library candidate."""
        if not isinstance(prefix, str):
            raise ValueError("Invalid creation candidate prefix.")
        clean = prefix.rstrip("/")
        self._key(bucket, clean)
        workspace = (
            r"robotic_workshop/3d_workbench/[A-Za-z0-9_-]+/\d{4}/\d{2}/\d{2}/"
            r"assets/[a-f0-9-]{36}/create/[1-9][0-9]{0,17}"
        )
        library = (
            r"robotic_workshop/robot_library/[a-z0-9][a-z0-9_-]{0,127}/"
            r"[a-z0-9][a-z0-9_-]{0,127}/[a-f0-9-]{36}/create/[1-9][0-9]{0,17}"
        )
        if not (re.fullmatch(workspace, clean) or re.fullmatch(library, clean)):
            raise ValueError("Only an individual fenced creation candidate may be listed.")
        return await self._call(self._list_candidate, clean + "/", False)

    def _delete(self, key, deadline):
        self._deadline(deadline)
        try:
            result = self._client.delete_object(Bucket=self.bucket, Key=key)
            if result.get("ResponseMetadata", {}).get("HTTPStatusCode") not in (200, 204):
                raise OSError("Private object deletion was not confirmed.")
        except ClientError as error:
            raise self._handle(error) from None
        except BotoCoreError:
            raise OSError("Private object deletion was not confirmed.") from None

    async def delete(self, bucket: str, key: str) -> None:
        """Only call after DB reference and grace-period checks. Never deletes a prefix."""
        self._key(bucket, key)
        await self._call(self._delete, key)

    async def aclose(self):
        self._closed = True
        self._executor.shutdown(wait=False)
        if self._inflight:
            _, pending = await asyncio.wait(
                tuple(self._inflight), timeout=self._limits.shutdown_seconds
            )
            if pending:
                return False
        self._client.close()
        return True
