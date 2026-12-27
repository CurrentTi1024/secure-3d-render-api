"""Fenced retirement of *previous* committed model sets, never active assets or inputs."""

import re
from datetime import datetime
from uuid import uuid4

from sqlalchemy import text

from .creation import base_root, expire_one_creation, retirement_due
from .metadata import jsonstr

_SAFE = re.compile(r"^[A-Za-z0-9_./-]{1,1024}$")


def _prior(row):
    descriptors = (
        list(row["previous_manifest"].values())
        + row["previous_dependencies"]
        + row["previous_extra_files"]
    )
    target_keys = {
        d.get("key")
        for d in list(row["target_manifest"].values())
        + row["target_dependencies"]
        + row["target_extra_files"]
    }
    out = {}
    boundary = "robotic_workshop/3d_workbench/" + row["official_team_id"] + "/"
    for d in descriptors:
        if not isinstance(d, dict):
            raise ValueError("Invalid retirement descriptor.")
        key = d.get("key")
        if (
            not isinstance(key, str)
            or not _SAFE.fullmatch(key)
            or not key.startswith(boundary)
            or "/assets/" + str(row["asset_id"]) + "/" not in key
            or any(x in ("", ".", "..") for x in key.split("/"))
            or key in target_keys
            or not isinstance(d.get("sha256"), str)
            or not re.fullmatch("[a-f0-9]{64}", d["sha256"])
            or type(d.get("bytes")) is not int
            or not 0 < d["bytes"] <= 33554432
            or not isinstance(d.get("contentType"), str)
        ):
            raise ValueError("Retirement descriptor does not belong to this retired asset set.")
        if key in out and out[key] != d:
            raise ValueError("Conflicting retirement descriptors.")
        out[key] = d
    return out


async def _reachable(s, bucket, key, *, ignore_team=None, ignore_stock=None):
    """All current asset states including soft-deleted, staging and global catalog."""
    return await s.scalar(
        text("""
        SELECT EXISTS(
          SELECT 1 FROM workbench.assets a WHERE a.bucket=:bucket AND (CAST(:ignore_team AS uuid) IS NULL OR a.id<>:ignore_team OR a.file_manifest IS NOT NULL) AND
            (a.model_key=:key OR EXISTS(SELECT 1 FROM jsonb_each_text(a.preview_keys) p WHERE p.value=:key)
             OR EXISTS(SELECT 1 FROM jsonb_each(a.file_manifest) p WHERE p.value->>'key'=:key)
             OR EXISTS(SELECT 1 FROM jsonb_array_elements(a.assembly_dependencies||a.extra_files) p WHERE p->>'key'=:key))
          UNION ALL
          SELECT 1 FROM workbench.robot_library_assets a WHERE a.bucket=:bucket AND (CAST(:ignore_stock AS uuid) IS NULL OR a.id<>:ignore_stock OR a.file_manifest IS NOT NULL) AND
            (a.model_key=:key OR EXISTS(SELECT 1 FROM jsonb_each_text(a.preview_keys) p WHERE p.value=:key)
             OR EXISTS(SELECT 1 FROM jsonb_each(a.file_manifest) p WHERE p.value->>'key'=:key)
             OR EXISTS(SELECT 1 FROM jsonb_array_elements(a.extra_files) p WHERE p->>'key'=:key))
          UNION ALL
          SELECT 1 FROM workbench.asset_write_ops o JOIN workbench.assets a ON a.id=o.asset_id
          WHERE a.bucket=:bucket AND o.finished_at IS NULL AND
            (EXISTS(SELECT 1 FROM jsonb_each(o.previous_manifest) p WHERE p.value->>'key'=:key)
             OR EXISTS(SELECT 1 FROM jsonb_each(o.target_manifest) p WHERE p.value->>'key'=:key)
             OR EXISTS(SELECT 1 FROM jsonb_array_elements(o.previous_dependencies||o.target_dependencies||o.previous_extra_files||o.target_extra_files) p WHERE p->>'key'=:key)
             OR (left(:key,length(o.staging_map->>'prefix')+1)=(o.staging_map->>'prefix')||'/'))
          UNION ALL
          SELECT 1 FROM workbench.generation_jobs j
          WHERE j.input_payload->>'bucket'=:bucket AND (:key=j.input_payload->>'mediaKey' OR :key=j.input_payload->>'selectionKey')
        )
    """),
        {
            "bucket": bucket,
            "key": key,
            "ignore_team": ignore_team,
            "ignore_stock": ignore_stock,
        },
    )


async def _claim(db):
    owner = str(uuid4())
    async with db.transaction() as s:
        row = (
            (
                await s.execute(
                    text("""
            SELECT o.*,a.bucket,w.official_team_id FROM workbench.asset_write_ops o
            JOIN workbench.assets a ON a.id=o.asset_id
            JOIN workbench.team_workspaces w ON w.id=a.workspace_id
            WHERE o.state IN ('done','failed') AND o.gc_after<=clock_timestamp() AND o.gc_done_at IS NULL
              AND (CASE WHEN jsonb_typeof(o.observations->'gcLeaseEpoch')='number'
                    THEN (o.observations->>'gcLeaseEpoch')::numeric ELSE 0 END)
                  < extract(epoch from clock_timestamp())
            ORDER BY o.gc_after,o.id LIMIT 1 FOR UPDATE OF o SKIP LOCKED
        """)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        await s.execute(
            text("""
            UPDATE workbench.asset_write_ops SET
              observations=observations||jsonb_build_object('gcOwner',CAST(:owner AS text),
                 'gcLeaseEpoch',extract(epoch from clock_timestamp())+900)
            WHERE id=:id
        """),
            {"owner": owner, "id": row["id"]},
        )
    return row, owner


async def _renew_and_check(db, row, owner, key):
    async with db.transaction() as s:
        updated = await s.scalar(
            text("""
            UPDATE workbench.asset_write_ops SET
              observations=observations||jsonb_build_object('gcLeaseEpoch',extract(epoch from clock_timestamp())+900)
            WHERE id=:id AND state IN ('done','failed') AND gc_done_at IS NULL
              AND observations->>'gcOwner'=:owner
              AND (observations->>'gcLeaseEpoch')::numeric>=extract(epoch from clock_timestamp())
            RETURNING id
        """),
            {"id": row["id"], "owner": owner},
        )
        if updated is None:
            return False
        return not await _reachable(s, row["bucket"], key)


async def _finish(db, row, owner, done):
    async with db.transaction() as s:
        if done:
            # Clear retired descriptors after verified absence; preserve execution/audit receipt.
            # Do not clear target manifest receipt, which is the committed save ledger.
            await s.execute(
                text("""
                UPDATE workbench.asset_write_ops SET gc_done_at=clock_timestamp(),
                  previous_manifest='{}'::jsonb,previous_dependencies='[]'::jsonb,
                  previous_extra_files='[]'::jsonb,previous_metadata='{}'::jsonb,
                  target_manifest='{}'::jsonb,target_dependencies='[]'::jsonb,
                  target_extra_files='[]'::jsonb,target_metadata='{}'::jsonb,
                  observations=(observations-'gcOwner'-'gcLeaseEpoch')||jsonb_build_object('gcResult','retired')
                WHERE id=:id AND gc_done_at IS NULL AND observations->>'gcOwner'=:owner
                  AND (observations->>'gcLeaseEpoch')::numeric>=extract(epoch from clock_timestamp())
            """),
                {"id": row["id"], "owner": owner},
            )
        else:
            await s.execute(
                text("""
                UPDATE workbench.asset_write_ops SET gc_after=clock_timestamp()+interval '10 minutes',
                  observations=(observations-'gcOwner'-'gcLeaseEpoch')||jsonb_build_object('gcResult','deferred')
                WHERE id=:id AND gc_done_at IS NULL AND observations->>'gcOwner'=:owner
            """),
                {"id": row["id"], "owner": owner},
            )


async def retire_one_asset_set(db, storage):
    """Single bounded GC task. True means a candidate was processed, not necessarily retired."""
    claimed = await _claim(db)
    if claimed is None:
        return False
    row, owner = claimed
    completed = False
    try:
        if row["bucket"] != storage.bucket:
            return True
        if row["state"] == "failed":
            # A terminal failed write cannot be published. Only inspect its exact
            # operation-owned prefix, never list the asset root or public library.
            prefix = row["staging_map"].get("prefix")
            expected = rf"robotic_workshop/3d_workbench/{re.escape(row['official_team_id'])}/[0-9]{{4}}/[0-9]{{2}}/[0-9]{{2}}/assets/{row['asset_id']}/ops/{row['id']}"
            if not isinstance(prefix, str) or not re.fullmatch(expected, prefix):
                return True
            keys = await storage.list_prefix(row["bucket"], prefix + "/")
            if len(keys) > 128 or any(
                not isinstance(k, str)
                or not k.startswith(prefix + "/")
                or not _SAFE.fullmatch(k)
                or any(x in ("", ".", "..") for x in k.split("/"))
                for k in keys
            ):
                return True
            for key in keys:
                if not await _renew_and_check(db, row, owner, key):
                    return True
                await storage.delete(row["bucket"], key)
            # Require second inventory after deleting, since no immutable descriptor
            # exists for uncommitted bytes. Failed candidates already aged ≥1h.
            if await storage.list_prefix(row["bucket"], prefix + "/"):
                return True
            completed = True
            return True
        descriptors = _prior(row)
        for key, desc in descriptors.items():
            if not await _renew_and_check(db, row, owner, key):
                return True
            try:
                # Never delete a mismatched object, even within our own retired prefix.
                await storage.verify(
                    row["bucket"], key, desc["sha256"], desc["bytes"], desc["contentType"]
                )
            except FileNotFoundError:
                continue
            if not await _renew_and_check(db, row, owner, key):
                return True
            await storage.delete(row["bucket"], key)
            try:
                await storage.verify(
                    row["bucket"], key, desc["sha256"], desc["bytes"], desc["contentType"]
                )
            except FileNotFoundError:
                continue
            # Delete completion cannot be proven; keep receipt for retry.
            return True
        completed = True
        return True
    except (ValueError, OSError, TimeoutError, AttributeError):
        return True
    finally:
        await _finish(db, row, owner, completed)


async def expire_one_asset_write(db):
    """Fence a stale uncommitted replacement, then allow later writes to proceed.

    No deletion here: the candidate prefix is retired after another hour. The
    authoritative pointer must still be the prior manifest; if not, quarantine
    until explicit operator reconciliation.
    """
    async with db.transaction() as s:
        row = (
            await s.execute(
                text("""
            SELECT id,asset_id FROM workbench.asset_write_ops
            WHERE state IN ('prepared','writing','needs_reconcile')
             AND (lease_until IS NULL OR lease_until<clock_timestamp())
             AND updated_at<clock_timestamp()-interval '1 hour'
            ORDER BY updated_at,id LIMIT 1
        """)
            )
        ).one_or_none()
        if row is None:
            return False
        asset = (
            (
                await s.execute(
                    text(
                        "SELECT revision,file_manifest FROM workbench.assets WHERE id=:id FOR UPDATE"
                    ),
                    {"id": row.asset_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        op = (
            (
                await s.execute(
                    text("""
            SELECT * FROM workbench.asset_write_ops WHERE id=:id
             AND state IN ('prepared','writing','needs_reconcile')
             AND (lease_until IS NULL OR lease_until<clock_timestamp())
             AND updated_at<clock_timestamp()-interval '1 hour' FOR UPDATE
        """),
                    {"id": row.id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if not op or not asset:
            return False
        if (
            asset["revision"] != op["previous_revision"]
            or asset["file_manifest"] != op["previous_manifest"]
        ):
            # An anomalous DB state must not be "repaired" by deleting storage.
            await s.execute(
                text("""UPDATE workbench.asset_write_ops SET
                observations=observations||jsonb_build_object('gcResult','quarantine-pointer-mismatch'),
                updated_at=clock_timestamp() WHERE id=:id"""),
                {"id": row.id},
            )
            return True
        await s.execute(
            text("""UPDATE workbench.asset_write_ops SET state='failed',
            error_code='STALE_WRITE_EXPIRED',error_message='Uncommitted model save expired.',
            lease_owner=NULL,lease_until=NULL,fence=fence+1,finished_at=clock_timestamp(),
            updated_at=clock_timestamp(),gc_after=clock_timestamp()+interval '1 hour',
            observations=observations||jsonb_build_object('gcResult','candidate-retired')
            WHERE id=:id"""),
            {"id": row.id},
        )
        return True


async def _claim_creation_gc(db):
    from .creation import RETIRE_GRACE, TABLE

    for kind, table in TABLE.items():
        async with db.transaction() as s:
            row = (
                (
                    await s.execute(
                        text(f"""
              SELECT * FROM workbench.{table}
              WHERE creation_cleanup_after<=clock_timestamp() AND retired_creations<>'[]'::jsonb
              ORDER BY creation_cleanup_after,id LIMIT 1 FOR UPDATE SKIP LOCKED
            """)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                continue
            now = await s.scalar(text("SELECT clock_timestamp()"))
            record = next(
                (
                    r
                    for r in row["retired_creations"]
                    if datetime.fromisoformat(r["retiredAt"]) + RETIRE_GRACE <= now
                ),
                None,
            )
            if record is None:
                await s.execute(
                    text(
                        f"UPDATE workbench.{table} SET creation_cleanup_after=:next WHERE id=:id"
                    ),
                    {"next": retirement_due(row["retired_creations"]), "id": row["id"]},
                )
                continue
            # Delayed re-selection is a bounded claim; duplicate sweeps after timeout
            # are safe because a retired prefix can never become active again.
            await s.execute(
                text(f"""
                UPDATE workbench.{table} SET creation_cleanup_after=clock_timestamp()+interval '15 minutes'
                WHERE id=:id
            """),
                {"id": row["id"]},
            )
            return kind, row, record
    return None


def _valid_creation_prefix(row, record):
    prefix = record.get("prefix")
    if not isinstance(prefix, str) or not _SAFE.fullmatch(prefix):
        return False
    try:
        root = base_root(row["model_key"], row["id"])
    except ValueError:
        return False
    match = re.fullmatch(re.escape(root) + r"/create/([1-9][0-9]*)", prefix)
    if (
        not match
        or int(match.group(1)) > row["creation_fence"]
        or prefix == row["creation_prefix"]
    ):
        return False
    if "/" + str(row["id"]) + "/create/" not in prefix:
        return False
    if row["file_manifest"] is not None and row["model_key"].startswith(prefix + "/"):
        return False
    return True


async def _creation_scope_matches(s, kind, row):
    try:
        root = base_root(row["model_key"], row["id"])
    except ValueError:
        return False
    if kind == "team":
        team = await s.scalar(
            text("SELECT official_team_id FROM workbench.team_workspaces WHERE id=:id"),
            {"id": row["workspace_id"]},
        )
        return bool(team and root.startswith(f"robotic_workshop/3d_workbench/{team}/"))
    rows = (
        (
            await s.execute(
                text(
                    "SELECT id,config_group,config_key FROM workbench.common_configs WHERE id=ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": [row["vendor_id"], row["category_id"]]},
            )
        )
        .mappings()
        .all()
    )
    slugs = {r["config_group"]: r["config_key"] for r in rows}
    return (
        "vendor" in slugs
        and "category" in slugs
        and root
        == f"robotic_workshop/robot_library/{slugs['vendor']}/{slugs['category']}/{row['id']}"
    )


async def _creation_gc_check(db, kind, row, record, key=None):
    from .creation import TABLE

    table = TABLE[kind]
    async with db.transaction() as s:
        current = (
            (
                await s.execute(
                    text(f"SELECT * FROM workbench.{table} WHERE id=:id FOR UPDATE"),
                    {"id": row["id"]},
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            current is None
            or current["bucket"] != row["bucket"]
            or record not in current["retired_creations"]
            or not _valid_creation_prefix(current, record)
            or not await _creation_scope_matches(s, kind, current)
        ):
            return False
        if key is None:
            return True
        # A NULL-manifest failed row can retain old planned keys but has never
        # published them. Exclude only that exact row's unverified pointer, never
        # any live/soft-deleted found asset nor another staging reservation.
        return not await _reachable(
            s,
            row["bucket"],
            key,
            ignore_team=row["id"] if kind == "team" else None,
            ignore_stock=row["id"] if kind == "stock" else None,
        )


async def _finish_creation_gc(db, kind, row, record, done):
    from .creation import TABLE

    table = TABLE[kind]
    async with db.transaction() as s:
        current = (
            (
                await s.execute(
                    text(f"SELECT * FROM workbench.{table} WHERE id=:id FOR UPDATE"),
                    {"id": row["id"]},
                )
            )
            .mappings()
            .one_or_none()
        )
        if current is None or record not in current["retired_creations"]:
            return
        records = list(current["retired_creations"])
        if (
            done
            and _valid_creation_prefix(current, record)
            and await _creation_scope_matches(s, kind, current)
        ):
            records.remove(record)
            schedule = retirement_due(records)
        else:
            schedule = await s.scalar(text("SELECT clock_timestamp()+interval '10 minutes'"))
        await s.execute(
            text(f"""
            UPDATE workbench.{table} SET retired_creations=CAST(:retired AS jsonb),
              creation_cleanup_after=:schedule WHERE id=:id
        """),
            {"retired": jsonstr(records), "schedule": schedule, "id": row["id"]},
        )


async def retire_one_creation(db, storage):
    picked = await _claim_creation_gc(db)
    if picked is None:
        return False
    kind, row, record = picked
    done = False
    try:
        prefix = record.get("prefix")
        if row["bucket"] != storage.bucket or not _valid_creation_prefix(row, record):
            return True
        if not await _creation_gc_check(db, kind, row, record):
            return True
        keys = await storage.list_creation_prefix(row["bucket"], prefix + "/")
        if len(keys) > 128 or any(
            not isinstance(k, str)
            or not k.startswith(prefix + "/")
            or not _SAFE.fullmatch(k)
            or any(x in ("", ".", "..") for x in k.split("/"))
            for k in keys
        ):
            return True
        for key in keys:
            if not await _creation_gc_check(db, kind, row, record, key):
                return True
            await storage.delete(row["bucket"], key)
        if await storage.list_creation_prefix(row["bucket"], prefix + "/"):
            return True
        done = await _creation_gc_check(db, kind, row, record)
        return True
    except (ValueError, OSError, TimeoutError, AttributeError):
        return True
    finally:
        await _finish_creation_gc(db, kind, row, record, done)


async def collect_expired_cut_intents(db, *, limit=64):
    """Bounded ephemeral receipt cleanup; never deletes model objects."""
    if not 1 <= limit <= 256:
        raise ValueError("Invalid intent cleanup batch.")
    async with db.transaction() as session:
        records = await session.execute(
            text("""
                WITH expired AS (
                  SELECT id FROM workbench.surface_cut_intents
                  WHERE expires_at<=clock_timestamp()
                  ORDER BY expires_at,id LIMIT :limit FOR UPDATE SKIP LOCKED
                )
                DELETE FROM workbench.surface_cut_intents i
                USING expired WHERE i.id=expired.id RETURNING i.id
            """),
            {"limit": limit},
        )
        return len(records.all())


async def collect_expired_prompt_conversations(db, *, limit=64):
    """Delete bounded, expired dialog receipts; final Jobs remain durable."""
    if not 1 <= limit <= 256:
        raise ValueError("Invalid conversation cleanup batch.")
    async with db.transaction() as session:
        records = await session.execute(
            text("""
                WITH expired AS (
                  SELECT id FROM workbench.prompt_check_conversations
                  WHERE expires_at<=clock_timestamp()
                  ORDER BY expires_at,id LIMIT :limit FOR UPDATE SKIP LOCKED
                )
                DELETE FROM workbench.prompt_check_conversations c
                USING expired WHERE c.id=expired.id RETURNING c.id
            """),
            {"limit": limit},
        )
        return len(records.all())


async def collect_asset_garbage(db, storage, *, limit=1):
    """Best-effort bounded maintenance, one image-worker callback at a time."""
    if not 1 <= limit <= 8:
        raise ValueError("Invalid garbage collection batch.")
    processed = await collect_expired_cut_intents(db)
    processed += await collect_expired_prompt_conversations(db)
    for _ in range(limit):
        expired = await expire_one_asset_write(db)
        retired = await retire_one_asset_set(db, storage)
        creation_expired = await expire_one_creation(db)
        creation_retired = await retire_one_creation(db, storage)
        if not expired and not retired and not creation_expired and not creation_retired:
            break
        processed += int(expired) + int(retired) + int(creation_expired) + int(creation_retired)
    return processed
