"""Fail-closed same-key replacement of saved canonical AI GLBs."""

import hashlib
from contextlib import closing
from dataclasses import dataclass, field
from uuid import UUID

from anyio import CapacityLimiter, to_thread
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import func, select

from .asset_overwrite import _DIGEST, _ETAG, AssetUnavailable, OverwriteConflict, Reservation
from .atomic_s3 import StorageRetry, _BoundedS3, _check_time, _status
from .db_schema import asset_write_ops as ops
from .db_schema import assets
from .generated_delivery import _glb
from .schemas import MAX_UPLOAD_BYTES


@dataclass(frozen=True)
class _Target:
    workspace_id: UUID
    asset_id: UUID
    operation_id: UUID
    old_sha: str
    new_sha: str
    old_etag: str = field(repr=False)
    bucket: str = field(repr=False)
    key: str = field(repr=False)


@dataclass(frozen=True)
class _Observed:
    sha: str
    size: int
    etag: str = field(repr=False)


class ConditionalGLBStore(_BoundedS3):
    def __init__(self, client, *, bucket, enable_verified_if_match=False, **options):
        if (enable_verified_if_match is not True
                or (client.meta.config.retries or {}).get("total_max_attempts") != 1
                or "IfMatch" not in client.meta.service_model.operation_model("PutObject").input_shape.members):
            raise ValueError("The target bucket's conditional replacement capability must be verified.")
        super().__init__(client, bucket=bucket, **options)

    def _assert_scope(self, target):
        expected = f"robotic_workshop/workspaces/{target.workspace_id}/assets/{target.asset_id}/model.glb"
        if not isinstance(target.workspace_id, UUID) or not isinstance(target.asset_id, UUID) or (
            target.bucket != self._bucket or target.key != expected
        ):
            raise OverwriteConflict("Asset is outside the verified replacement storage scope.")

    async def put_once(self, target, data):
        self._assert_scope(target)
        if (not isinstance(data, bytes) or not 0 < len(data) <= MAX_UPLOAD_BYTES
                or hashlib.sha256(data).hexdigest() != target.new_sha):
            raise OverwriteConflict("The proposed bytes do not match their reserved digest.")
        return await self._call(self._put_and_confirm, target, data)

    async def observe(self, target):
        self._assert_scope(target)
        return await self._call(self._observe, target)

    def _put_and_confirm(self, target, data, deadline):
        old = self._observe(target, deadline)
        if old.sha != target.old_sha or old.etag != target.old_etag:
            raise OverwriteConflict("The current object no longer matches the reserved precondition.")
        try:
            _check_time(deadline)
            result = self._client.put_object(
                Bucket=self._bucket, Key=target.key, Body=data, IfMatch=target.old_etag,
                ContentType="model/gltf-binary", ContentLength=len(data),
            )
        except (ClientError, BotoCoreError, OSError):
            # No automatic replay, even on a precondition failure.
            raise StorageRetry("Conditional GLB outcome needs reconciliation.") from None
        if _status(result) != 200:
            raise StorageRetry("Conditional GLB outcome needs reconciliation.")
        return self._observe(target, deadline)

    def _observe(self, target, deadline):
        _check_time(deadline)
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=target.key)
            body = response.get("Body")
            if body is None:
                raise StorageRetry("Private GLB readback is unavailable.")
            with closing(body):
                size, etag = response.get("ContentLength"), response.get("ETag")
                if (_status(response) != 200 or type(size) is not int or not 0 < size <= MAX_UPLOAD_BYTES
                        or response.get("ContentType") != "model/gltf-binary" or response.get("ContentEncoding")
                        or not isinstance(etag, str) or not _ETAG.fullmatch(etag)):
                    raise StorageRetry("Private GLB readback metadata is invalid.")
                received = 0
                digest = hashlib.sha256()
                while received < size:
                    _check_time(deadline)
                    chunk = body.read(min(65536, size-received))
                    if not isinstance(chunk, bytes) or not 0 < len(chunk) <= size-received:
                        raise StorageRetry("Private GLB readback is incomplete.")
                    received += len(chunk)
                    digest.update(chunk)
                _check_time(deadline)
                if body.read(1) != b"":
                    raise StorageRetry("Private GLB readback length differs.")
                _check_time(deadline)
                return _Observed(digest.hexdigest(), size, etag)
        except (ClientError, BotoCoreError, OSError):
            raise StorageRetry("Private GLB readback is unavailable.") from None


class AssetGLBReplacement:
    def __init__(self, db, store: ConditionalGLBStore):
        self.db, self.store = db, store
        self._validate_capacity = CapacityLimiter(1)

    async def write(self, *, workspace_id, asset_id, operation_id, actor_id, data):
        """Only the process that commits prepared→writing may issue the single PUT."""
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_UPLOAD_BYTES:
            raise ValueError("Invalid bounded GLB data.")
        await to_thread.run_sync(_glb, data, limiter=self._validate_capacity)
        new_sha = hashlib.sha256(data).hexdigest()
        result, target = await self._start(
            workspace_id, asset_id, operation_id, actor_id, new_sha=new_sha,
        )
        if target is None:
            return result
        try:
            observed = await self.store.put_once(target, data)
            return await self._confirm(target, actor_id, observed)
        except (StorageRetry, OverwriteConflict):
            return await self._uncertain(target, actor_id)
        # Cancellation or a process crash leaves writing persisted and recoverable;
        # there is no lease expiry back to prepared.

    async def reconcile(self, *, workspace_id, asset_id, operation_id, actor_id):
        result, target = await self._start(workspace_id, asset_id, operation_id, actor_id)
        if target is None:
            return result
        try:
            return await self._confirm(target, actor_id, await self.store.observe(target))
        except (StorageRetry, OverwriteConflict):
            return await self._uncertain(target, actor_id)

    async def _locked(self, session, workspace, asset, operation, actor):
        a, o = assets.c, ops.c
        row = (await session.execute(select(a.source, a.kind, a.format, a.checksum, a.bucket,
                                            a.model_key, a.preview_status).where(
            a.workspace_id == workspace, a.id == asset, a.state == "saved", a.deleted_at.is_(None),
        ).with_for_update(of=assets))).one_or_none()
        if row is None:
            raise AssetUnavailable("Saved asset not found.")
        key = f"robotic_workshop/workspaces/{workspace}/assets/{asset}/model.glb"
        if (row.source, row.kind, row.format, row.model_key) != ("ai", "single", "glb", key):
            raise OverwriteConflict("Only canonical generated GLBs permit this replacement.")
        op = (await session.execute(select(o.state, o.expected_checksum, o.previous_etag,
                                            o.staging_key).where(
            o.id == operation, o.asset_id == asset, o.requested_by == actor,
        ).with_for_update(of=ops))).one_or_none()
        if op is None or op.staging_key is not None or not isinstance(row.checksum, str) or (
            not _DIGEST.fullmatch(row.checksum) or not _DIGEST.fullmatch(op.expected_checksum)
            or not isinstance(op.previous_etag, str) or not _ETAG.fullmatch(op.previous_etag)
        ):
            raise OverwriteConflict("The reserved replacement is unavailable.")
        return row, op

    async def _start(self, workspace, asset, operation, actor, *, new_sha=None):
        async with self.db.transaction() as session:
            row, op = await self._locked(session, workspace, asset, operation, actor)
            if new_sha is not None and new_sha != op.expected_checksum:
                raise OverwriteConflict("The proposed bytes do not match the reserved digest.")
            result = Reservation(operation, asset, op.state)
            target = _Target(workspace, asset, operation, row.checksum,
                             op.expected_checksum, op.previous_etag, row.bucket, row.model_key)
            self.store._assert_scope(target)
            if new_sha is None:
                return result, target if op.state in ("writing", "needs_reconcile") else None
            if op.state != "prepared":
                return result, None
            if row.checksum == op.expected_checksum:
                raise OverwriteConflict("New geometry must have a different digest.")
            await session.execute(ops.update().where(ops.c.id == operation).values(state="writing"))
            await session.execute(assets.update().where(assets.c.id == asset).values(preview_status="stale"))
            return Reservation(operation, asset, "writing"), target

    async def _confirm(self, target, actor, observed):
        if observed.sha != target.new_sha:
            # Old bytes cannot distinguish 'never sent' from a still in-flight PUT.
            return await self._uncertain(target, actor)
        async with self.db.transaction() as session:
            row, op = await self._locked(
                session, target.workspace_id, target.asset_id, target.operation_id, actor,
            )
            if op.state == "done":
                return Reservation(target.operation_id, target.asset_id, "done")
            if (op.state not in ("writing", "needs_reconcile") or row.checksum != target.old_sha
                    or op.expected_checksum != target.new_sha or row.bucket != target.bucket
                    or row.model_key != target.key):
                raise OverwriteConflict("Replacement publication is no longer current.")
            await session.execute(assets.update().where(assets.c.id == target.asset_id).values(
                checksum=observed.sha, size_bytes=observed.size, updated_at=func.clock_timestamp(),
                preview_status="stale",
            ))
            await session.execute(ops.update().where(ops.c.id == target.operation_id).values(
                state="done", finished_at=func.clock_timestamp(),
            ))
        return Reservation(target.operation_id, target.asset_id, "done")

    async def _uncertain(self, target, actor):
        async with self.db.transaction() as session:
            _, op = await self._locked(
                session, target.workspace_id, target.asset_id, target.operation_id, actor,
            )
            state = op.state
            if state == "writing":
                state = "needs_reconcile"
                await session.execute(ops.update().where(ops.c.id == target.operation_id).values(state=state))
            return Reservation(target.operation_id, target.asset_id, state)
