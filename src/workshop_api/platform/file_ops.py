"""Exact-key durable file transactions. Candidate prefixes are never reused."""

import json
from dataclasses import dataclass
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text


@dataclass(frozen=True)
class FileOp:
    id: UUID
    target_type: str
    target_id: UUID
    prefix: str
    bucket: str


def conflict(message):
    raise HTTPException(409, message)


def manifest_keys(value):
    """Collect only descriptors; all keys are bucket-local and exact."""
    if not isinstance(value, dict):
        return set()
    keys = set()
    for item in (
        value.get("model"),
        *value.get("views", {}).values(),
        *value.get("extras", []),
        *value.get("dependencies", []),
    ):
        if isinstance(item, dict) and isinstance(item.get("key"), str):
            keys.add(item["key"])
    return keys


def source_material_keys(value):
    if not isinstance(value, dict) or value.get("type") != "image":
        return set()
    keys=set()
    for item in value.get("files",[]):
        if isinstance(item,dict):
            if isinstance(item.get("key"),str):
                keys.add(item["key"])
            mask=item.get("mask")
            if isinstance(mask,dict) and isinstance(mask.get("key"),str):
                keys.add(mask["key"])
    return keys


async def existing_op(s, *, target_type, target_id, actor, request_id, fingerprint):
    op = (
        (
            await s.execute(
                text("""
        SELECT * FROM workbench.file_ops WHERE target_type=:type AND target_id=:target
        AND requested_by=lower(:actor) AND request_id=:request FOR UPDATE
    """),
                dict(type=target_type, target=target_id, actor=actor, request=request_id),
            )
        )
        .mappings()
        .one_or_none()
    )
    if op is not None and op["request_fingerprint"] != fingerprint:
        conflict("This request ID is already used for another operation.")
    return op


async def reserve(
    s,
    *,
    target_type,
    target_id,
    actor,
    request_id,
    fingerprint,
    expected_revision,
    bucket,
    root,
):
    if await s.scalar(
        text("""
        SELECT EXISTS(SELECT 1 FROM workbench.file_ops
        WHERE target_type=:type AND target_id=:target AND state='writing')
    """),
        dict(type=target_type, target=target_id),
    ):
        conflict("This model is already being saved.")
    operation = uuid4()
    prefix = root + "/candidate/" + str(operation)
    await s.execute(
        text("""
        INSERT INTO workbench.file_ops
        (id,target_type,target_id,requested_by,request_id,request_fingerprint,expected_revision,
         bucket,candidate_prefix,state,cleanup_keys,updated_by)
        VALUES(:id,:type,:target,:actor,:request,:fp,:revision,:bucket,:prefix,'writing','[]',:actor)
    """),
        dict(
            id=operation,
            type=target_type,
            target=target_id,
            actor=actor,
            request=request_id,
            fp=fingerprint,
            revision=expected_revision,
            bucket=bucket,
            prefix=prefix,
        ),
    )
    return FileOp(operation, target_type, target_id, prefix, bucket)


async def assert_writing(s, op):
    row = (
        (
            await s.execute(
                text("""
        SELECT * FROM workbench.file_ops WHERE id=:id AND target_type=:type AND target_id=:target
        AND candidate_prefix=:prefix AND state='writing' FOR UPDATE
    """),
                dict(id=op.id, type=op.target_type, target=op.target_id, prefix=op.prefix),
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        conflict("Save ownership has expired.")
    return row


async def register_key(db, op, key=None):
    """Before each PUT, register that exact candidate key, not just its prefix."""
    if key is not None and (
        not key.startswith(op.prefix + "/")
        or any(part in ("", ".", "..") for part in key.split("/"))
    ):
        raise ValueError("Candidate key is outside operation.")
    async with db.transaction() as s:
        row = await assert_writing(s, op)
        if key is not None:
            planned = set(row["cleanup_keys"])
            planned.add(key)
            await s.execute(
                text("""
                UPDATE workbench.file_ops SET cleanup_keys=CAST(:keys AS jsonb),
                updated_at=clock_timestamp() WHERE id=:id
            """),
                dict(id=op.id, keys=json.dumps(sorted(planned))),
            )
        else:
            await s.execute(
                text("""
                UPDATE workbench.file_ops SET updated_at=clock_timestamp() WHERE id=:id
            """),
                dict(id=op.id),
            )


async def commit(s, op, *, previous=None, current):
    await commit_keys(s, op, previous_keys=manifest_keys(previous), current_keys=manifest_keys(current))


async def commit_keys(s, op, *, previous_keys=None, current_keys):
    row = await assert_writing(s, op)
    planned = set(row["cleanup_keys"])
    if not current_keys or not current_keys.issubset(planned):
        raise ValueError("Manifest was not fully registered.")
    retired = ((previous_keys or set()) | planned) - current_keys
    await s.execute(
        text("""
        UPDATE workbench.file_ops SET state='committed',cleanup_keys=CAST(:keys AS jsonb),
        updated_at=clock_timestamp() WHERE id=:id
    """),
        dict(id=op.id, keys=json.dumps(sorted(retired))),
    )


async def fail(db, op, *, code="WRITE_FAILED", message="Model write did not complete."):
    async with db.transaction() as s:
        # If commit completed or ownership changed, no effect. Keep all exact candidates.
        await s.execute(
            text("""
            UPDATE workbench.file_ops SET state='failed',error_code=:code,error_message=:message,
            updated_at=clock_timestamp() WHERE id=:id AND state='writing' AND candidate_prefix=:prefix
        """),
            dict(id=op.id, prefix=op.prefix, code=code, message=message),
        )
