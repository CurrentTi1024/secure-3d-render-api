"""Fenced durable initial creation reservations in the existing two asset tables.

No object is written before the request identity and exact candidate prefix are
committed. Each retry owns a new monotonically numbered private candidate set.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import text

from .identity import recheck_admin, recheck_workspace
from .metadata import (
    assert_library_name_available,
    assert_name_available,
    failure,
    jsonstr,
    lock_library_names,
    lock_names,
)

LEASE = timedelta(minutes=15)
RETRY_HORIZON = timedelta(hours=24)
RETIRE_GRACE = timedelta(hours=1)
MAX_RETIRED = 16

TABLE = {"team": "assets", "stock": "robot_library_assets"}
STATE = {"team": "state", "stock": "creation_state"}
READY = {"team": "saved", "stock": "ready"}
FAILED = {"team": "discarded", "stock": "failed"}


@dataclass(frozen=True)
class Creation:
    kind: str
    id: UUID
    owner: UUID
    fence: int
    prefix: str
    bucket: str


def keys(prefix, fmt, view_names=("front", "back", "left", "right", "top", "bottom")):
    suffix = "assembly.json" if fmt == "assembly_json" else "model." + fmt
    return prefix + "/" + suffix, {
        name: prefix + "/previews/" + name + ".png" for name in view_names
    }


def base_root(model_key: str, asset_id: UUID) -> str:
    """Parse the exact asset root from the right; team/vendor names may be create/ops."""
    expected = str(asset_id)
    parts = model_key.split("/")
    if len(parts) < 4 or any(not x or x in (".", "..") for x in parts):
        raise ValueError("Invalid asset storage path.")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", parts[-1]):
        raise ValueError("Invalid asset filename.")
    candidates = ["/".join(parts[:-1])]
    if len(parts) >= 5 and parts[-4] == expected:
        suffix, token = parts[-3:-1]
        valid = suffix == "create" and re.fullmatch(r"[1-9][0-9]{0,17}", token)
        if suffix == "ops":
            try:
                valid = str(UUID(token)) == token
            except ValueError:
                valid = False
        if valid:
            candidates.insert(0, "/".join(parts[:-3]))
    team = rf"robotic_workshop/3d_workbench/[A-Za-z0-9_-]{{1,128}}/[0-9]{{4}}/[0-9]{{2}}/[0-9]{{2}}/assets/{re.escape(expected)}"
    stock = rf"robotic_workshop/robot_library/[a-z0-9][a-z0-9_-]{{0,127}}/[a-z0-9][a-z0-9_-]{{0,127}}/{re.escape(expected)}"
    for root in candidates:
        if re.fullmatch(team, root) or re.fullmatch(stock, root):
            return root
    raise ValueError("Stored asset path is outside its expected identity root.")


def retirement_due(records):
    if not records:
        return None
    return min(datetime.fromisoformat(x["retiredAt"]) + RETIRE_GRACE for x in records)


def append_retired(records, prefix, now):
    result = list(records)
    if prefix and not any(x["prefix"] == prefix for x in result):
        if len(result) >= MAX_RETIRED:
            failure(503, "Previous upload cleanup must finish before retrying.")
        result.append({"prefix": prefix, "retiredAt": now.astimezone(timezone.utc).isoformat()})
    return result


async def _stock_options(s, vendor_id, category_id):
    rows = (
        (
            await s.execute(
                text("""
        SELECT id,config_group,config_key FROM workbench.common_configs
        WHERE id=ANY(CAST(:ids AS uuid[])) AND deleted_at IS NULL
        ORDER BY id FOR SHARE
    """),
                {"ids": [vendor_id, category_id]},
            )
        )
        .mappings()
        .all()
    )
    options = {r["config_group"]: (r["id"], r["config_key"]) for r in rows}
    if (
        options.get("vendor", (None,))[0] != vendor_id
        or options.get("category", (None,))[0] != category_id
    ):
        failure(422, "Select an active vendor and category.")
    if not all(
        re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", options[g][1])
        for g in ("vendor", "category")
    ):
        failure(422, "Vendor or category storage identifier is invalid.")
    return options


async def claim_creation(
    db,
    p,
    *,
    kind,
    ident,
    request_id,
    fingerprint,
    bucket,
    name,
    fmt,
    asset_kind=None,
    source=None,
    vendor_id=None,
    category_id=None,
    reference_url=None,
    view_names=("front", "back", "left", "right", "top", "bottom"),
    require_editable_replay=False,
):
    """Return (Creation, None) or (None, immutable prior creation receipt)."""
    table, state = TABLE[kind], STATE[kind]
    owner = uuid4()
    async with db.transaction() as s:
        if kind == "team":
            workspace = await recheck_workspace(s, p)
            await lock_names(s, workspace)
        else:
            await recheck_admin(s, p, write=True)
            await lock_library_names(s)
        # Same deterministic row ID across attempts; lock even before INSERT.
        await s.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtextextended('workshop-creation:' || CAST(CAST(:id AS uuid) AS text),0))"
            ),
            {"id": ident},
        )
        now = await s.scalar(text("SELECT clock_timestamp()"))
        row = (
            (
                await s.execute(
                    text(f"SELECT * FROM workbench.{table} WHERE id=:id FOR UPDATE"),
                    {"id": ident},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is not None:
            if (
                row["created_by"] != p.nt
                or row["creation_request_id"] != request_id
                or row["creation_fingerprint"] != fingerprint
                or (kind == "team" and row["workspace_id"] != workspace)
                or (
                    kind == "stock" and row[state] != READY[kind]
                    and (row["vendor_id"] != vendor_id or row["category_id"] != category_id)
                )
            ):
                failure(409, "This request ID is already used for another operation.")
            if row[state] == READY[kind]:
                if kind == "stock" and row["deleted_at"] is not None:
                    failure(404, "Model not found.")
                if require_editable_replay and kind == "team":
                    if row["deleted_at"]:
                        failure(404, "Model not found.")
                    if not row["editable"] or row["published_ref"] or row["kind"] != asset_kind:
                        failure(403, "This model cannot be edited.")
                receipt = {"id": str(ident), "revision": 0}
                if kind == "stock":
                    receipt.update(status="unlisted", ready=True)
                return None, receipt
            if row[state] not in ("staging", FAILED[kind]):
                failure(409, "This creation cannot be resumed.")
            if row["creation_expires_at"] is None or row["creation_expires_at"] <= now:
                failure(410, "The upload reservation expired. Start a new upload.")
            if row["creation_owner"] is not None and row["creation_lease_until"] > now:
                failure(409, "This upload is already in progress.")
            retired = append_retired(row["retired_creations"], row["creation_prefix"], now)
            # Preserve one slot for retiring the newly acquired candidate on failure.
            if len(retired) >= MAX_RETIRED:
                failure(503, "Previous upload cleanup must finish before retrying.")
            if row["bucket"] != bucket or row["format"] != fmt:
                failure(409, "The upload format or storage has changed.")
            try:
                root = base_root(row["model_key"], row["id"])
            except ValueError:
                failure(409, "Stored upload path is inconsistent.")
            fence = row["creation_fence"] + 1
            expires = row["creation_expires_at"]
            if kind == "stock":
                options = await _stock_options(s, vendor_id, category_id)
                await assert_library_name_available(s, vendor_id, category_id, name, skip=ident)
                expected = f"robotic_workshop/robot_library/{options['vendor'][1]}/{options['category'][1]}/{ident}"
                if root != expected:
                    failure(409, "Stored upload path is inconsistent.")
            else:
                if not root.startswith(f"robotic_workshop/3d_workbench/{p.team_id}/"):
                    failure(409, "Stored upload path is inconsistent.")
                await assert_name_available(s, workspace, name, skip=ident)
            prefix = root + "/create/" + str(fence)
            model, previews = keys(prefix, fmt, view_names)
            await s.execute(
                text(f"""
                UPDATE workbench.{table} SET {state}='staging',
                  creation_owner=:owner,creation_fence=:fence,creation_lease_until=:lease,
                  creation_prefix=:prefix,retired_creations=CAST(:retired AS jsonb),
                  creation_cleanup_after=:cleanup,creation_error_code=NULL,creation_error_message=NULL,
                  model_key=:model,preview_keys=CAST(:views AS jsonb),updated_at=clock_timestamp()
                WHERE id=:id
            """),
                {
                    "owner": owner,
                    "fence": fence,
                    "lease": min(now + LEASE, expires),
                    "prefix": prefix,
                    "retired": jsonstr(retired),
                    "cleanup": retirement_due(retired),
                    "model": model,
                    "views": jsonstr(previews),
                    "id": ident,
                },
            )
        else:
            if kind == "team":
                await assert_name_available(s, workspace, name)
                date = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y/%m/%d")
                root = f"robotic_workshop/3d_workbench/{p.team_id}/{date}/assets/{ident}"
            else:
                options = await _stock_options(s, vendor_id, category_id)
                await assert_library_name_available(s, vendor_id, category_id, name)
                root = f"robotic_workshop/robot_library/{options['vendor'][1]}/{options['category'][1]}/{ident}"
            fence = 1
            expires = now + RETRY_HORIZON
            prefix = root + "/create/1"
            model, previews = keys(prefix, fmt, view_names)
            params = {
                "id": ident,
                "actor": p.nt,
                "name": name,
                "rid": request_id,
                "fp": fingerprint,
                "fmt": fmt,
                "bucket": bucket,
                "model": model,
                "views": jsonstr(previews),
                "owner": owner,
                "lease": now + LEASE,
                "expires": expires,
                "prefix": prefix,
            }
            if kind == "team":
                await s.execute(
                    text("""
                    INSERT INTO workbench.assets(id,workspace_id,created_by,name,creation_request_id,
                       creation_fingerprint,source,kind,format,state,bucket,model_key,preview_keys,
                       creation_owner,creation_fence,creation_lease_until,creation_expires_at,creation_prefix)
                    VALUES(:id,:workspace,:actor,:name,:rid,:fp,:source,:kind,:fmt,'staging',:bucket,
                        :model,CAST(:views AS jsonb),:owner,1,:lease,:expires,:prefix)
                """),
                    {**params, "workspace": workspace, "source": source, "kind": asset_kind},
                )
            else:
                await s.execute(
                    text("""
                    INSERT INTO workbench.robot_library_assets(id,vendor_id,category_id,name,format,bucket,
                       model_key,preview_keys,reference_url,created_by,updated_by,creation_request_id,
                       creation_fingerprint,creation_state,creation_owner,creation_fence,
                       creation_lease_until,creation_expires_at,creation_prefix)
                    VALUES(:id,:vendor,:category,:name,:fmt,:bucket,:model,CAST(:views AS jsonb),:ref,
                       :actor,:actor,:rid,:fp,'staging',:owner,1,:lease,:expires,:prefix)
                """),
                    {
                        **params,
                        "vendor": vendor_id,
                        "category": category_id,
                        "ref": reference_url,
                    },
                )
    return Creation(kind, ident, owner, fence, prefix, bucket), None


async def heartbeat_creation(db, claim: Creation):
    table, state = TABLE[claim.kind], STATE[claim.kind]
    async with db.transaction() as s:
        found = await s.scalar(
            text(f"""
            UPDATE workbench.{table}
            SET creation_lease_until=LEAST(clock_timestamp()+interval '15 minutes',creation_expires_at),
                updated_at=clock_timestamp()
            WHERE id=:id AND {state}='staging' AND creation_owner=:owner AND creation_fence=:fence
              AND creation_prefix=:prefix AND creation_lease_until>clock_timestamp()
              AND creation_expires_at>clock_timestamp() RETURNING id
        """),
            {
                "id": claim.id,
                "owner": claim.owner,
                "fence": claim.fence,
                "prefix": claim.prefix,
            },
        )
        if found is None:
            failure(409, "Upload ownership has expired.")


async def assert_creation(s, claim: Creation):
    table, state = TABLE[claim.kind], STATE[claim.kind]
    row = (
        (
            await s.execute(
                text(f"""
        SELECT * FROM workbench.{table}
        WHERE id=:id AND {state}='staging' AND creation_owner=:owner AND creation_fence=:fence
          AND creation_prefix=:prefix AND creation_lease_until>clock_timestamp()
          AND creation_expires_at>clock_timestamp() FOR UPDATE
    """),
                {
                    "id": claim.id,
                    "owner": claim.owner,
                    "fence": claim.fence,
                    "prefix": claim.prefix,
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        failure(409, "Upload ownership has expired.")
    return row


async def fail_creation(db, claim: Creation):
    # If commit succeeded but its acknowledgement was lost, row is ready, owner
    # is cleared and this handler deliberately has no effect.
    table, state = TABLE[claim.kind], STATE[claim.kind]
    async with db.transaction() as s:
        row = (
            (
                await s.execute(
                    text(f"""
            SELECT * FROM workbench.{table} WHERE id=:id AND {state}='staging'
            AND creation_owner=:owner AND creation_fence=:fence AND creation_prefix=:prefix FOR UPDATE
        """),
                    {
                        "id": claim.id,
                        "owner": claim.owner,
                        "fence": claim.fence,
                        "prefix": claim.prefix,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return
        await fail_locked(s, claim.kind, row)


async def fail_locked(s, kind, row):
    table, state = TABLE[kind], STATE[kind]
    now = await s.scalar(text("SELECT clock_timestamp()"))
    retired = append_retired(row["retired_creations"], row["creation_prefix"], now)
    await s.execute(
        text(f"""
        UPDATE workbench.{table} SET {state}=:failed,creation_owner=NULL,creation_lease_until=NULL,
           creation_prefix=NULL,creation_error_code='CREATION_INCOMPLETE',
           creation_error_message='Uncommitted model creation did not finish.',
           retired_creations=CAST(:retired AS jsonb),creation_cleanup_after=:cleanup,
           updated_at=clock_timestamp() WHERE id=:id
    """),
        {
            "failed": FAILED[kind],
            "retired": jsonstr(retired),
            "cleanup": retirement_due(retired),
            "id": row["id"],
        },
    )


async def expire_one_creation(db):
    # No candidate cleanup before owner has been durably invalidated. A retry
    # may safely acquire a new fence while this sweeper works.
    for kind in ("team", "stock"):
        table, state = TABLE[kind], STATE[kind]
        async with db.transaction() as s:
            source_filter = "AND source<>'ai'" if kind == "team" else ""
            row = (
                (
                    await s.execute(
                        text(f"""
                SELECT * FROM workbench.{table} WHERE {state}='staging' {source_filter}
                AND creation_owner IS NOT NULL AND creation_lease_until<=clock_timestamp()
                AND jsonb_array_length(retired_creations)<{MAX_RETIRED}
                ORDER BY creation_lease_until,id LIMIT 1 FOR UPDATE SKIP LOCKED
            """)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row:
                await fail_locked(s, kind, row)
                return True
    return False
