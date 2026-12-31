"""Fenced initial asset creation using file_ops and immutable candidates."""

import re
from datetime import timedelta, timezone
from uuid import UUID

from sqlalchemy import text

from . import file_ops
from .identity import recheck_admin, recheck_workspace
from .metadata import (
    assert_library_name_available,
    assert_name_available,
    failure,
    lock_library_names,
    lock_names,
)

TABLE = {"team": "assets", "stock": "robot_library_assets"}
STATE = {"team": "state", "stock": "status"}
READY = {"team": "saved", "stock": "unlisted"}
FAILED = {"team": "discarded", "stock": "failed"}
TARGET = {"team": "asset", "stock": "library_asset"}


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
        if suffix in ("ops", "candidate"):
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


async def _stock_options(s, vendor_id, category_id):
    rows = (
        (
            await s.execute(
                text("""
        SELECT id,config_group,config_key FROM workbench.common_configs
        WHERE id=ANY(CAST(:ids AS uuid[])) AND is_active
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
    asset_type="robot",
    view_names=(),
    require_editable_replay=False,
):
    table = TABLE[kind]
    async with db.transaction() as s:
        if kind == "team":
            workspace = await recheck_workspace(s, p)
            await lock_names(s, workspace)
        else:
            await recheck_admin(s, p, write=True)
            await lock_library_names(s)
        await s.execute(
            text("""
            SELECT pg_advisory_xact_lock(hashtextextended('workbench-creation:' ||
            CAST(CAST(:id AS uuid) AS text),0))
        """),
            {"id": ident},
        )
        row = (
            (
                await s.execute(
                    text(f"""
            SELECT * FROM workbench.{table} WHERE id=:id FOR UPDATE
        """),
                    {"id": ident},
                )
            )
            .mappings()
            .one_or_none()
        )
        op = await file_ops.existing_op(
            s,
            target_type=TARGET[kind],
            target_id=ident,
            actor=p.nt,
            request_id=request_id,
            fingerprint=fingerprint,
        )
        if row:
            if row["created_by"].lower() != p.nt.lower():
                failure(409, "This request ID is already in use.")
            if kind == "team" and not await s.scalar(
                text("""
                SELECT EXISTS(SELECT 1 FROM workbench.team_assets WHERE team_id=:team AND asset_id=:id)
            """),
                dict(team=workspace, id=ident),
            ):
                failure(409, "This request ID is already in use.")
            if op and op["state"] == "committed":
                if row["is_deleted"]:
                    failure(404, "Model not found.")
                if require_editable_replay and (
                    row["is_competition_registered"] or row["kind"] != asset_kind
                ):
                    failure(403, "This model cannot be edited.")
                receipt = {"id": str(ident), "revision": row["revision"]}
                if kind == "stock":
                    receipt.update(status=row["status"], ready=True)
                return None, receipt
            if op and op["state"] == "writing":
                failure(409, "This upload is already in progress.")
            failure(409, "This upload failed; start a new upload.")
        if op:
            failure(409, "This request ID is already in use.")
        params = dict(id=ident, actor=p.nt, name=name, fmt=fmt, bucket=bucket)
        if kind == "team":
            await assert_name_available(s, workspace, name)
            now = await s.scalar(text("SELECT clock_timestamp()"))
            date = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y/%m/%d")
            root = f"robotic_workshop/3d_workbench/{p.team_id}/{date}/assets/{ident}"
            await s.execute(
                text("""
                INSERT INTO workbench.assets(id,name,source,kind,format,state,bucket,created_by,updated_by)
                VALUES(:id,:name,:source,:kind,:fmt,'staging',:bucket,:actor,:actor)
            """),
                {**params, "source": source, "kind": asset_kind},
            )
            await s.execute(
                text("""
                INSERT INTO workbench.team_assets(team_id,asset_id,updated_by)
                VALUES(:team,:id,:actor)
            """),
                {**params, "team": workspace},
            )
        else:
            options = await _stock_options(s, vendor_id, category_id)
            await assert_library_name_available(s, vendor_id, category_id, name)
            root = f"robotic_workshop/robot_library/{options['vendor'][1]}/{options['category'][1]}/{ident}"
            await s.execute(
                text("""
                INSERT INTO workbench.robot_library_assets(id,vendor_id,category_id,name,format,
                bucket,reference_url,created_by,updated_by,status,asset_type)
                VALUES(:id,:vendor,:category,:name,:fmt,:bucket,:ref,:actor,:actor,'staging',:asset_type)
            """),
                {**params, "vendor": vendor_id, "category": category_id, "ref": reference_url,
                 "asset_type": asset_type},
            )
        claim = await file_ops.reserve(
            s,
            target_type=TARGET[kind],
            target_id=ident,
            actor=p.nt,
            request_id=request_id,
            fingerprint=fingerprint,
            expected_revision=None,
            bucket=bucket,
            root=root,
        )
    return claim, None


async def heartbeat_creation(db, claim, key=None):
    await file_ops.register_key(db, claim, key)


async def assert_creation(s, claim):
    table = "assets" if claim.target_type == "asset" else "robot_library_assets"
    state = "state" if claim.target_type == "asset" else "status"
    row = (
        (
            await s.execute(
                text(f"""
        SELECT * FROM workbench.{table} WHERE id=:id AND {state}='staging'
        AND NOT is_deleted FOR UPDATE
    """),
                dict(id=claim.target_id),
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        failure(409, "Upload ownership has expired.")
    await file_ops.assert_writing(s, claim)
    return row


async def fail_creation(db, claim):
    # Target and operation are fenced together; never discard a published target.
    table = "assets" if claim.target_type == "asset" else "robot_library_assets"
    state = "state" if claim.target_type == "asset" else "status"
    failed = "discarded" if claim.target_type == "asset" else "failed"
    async with db.transaction() as s:
        await s.execute(
            text(f"SELECT id FROM workbench.{table} WHERE id=:id FOR UPDATE"),
            dict(id=claim.target_id),
        )
        changed = await s.scalar(
            text("""
            UPDATE workbench.file_ops SET state='failed',error_code='CREATION_INCOMPLETE',
            error_message='Model creation did not complete.',updated_at=clock_timestamp()
            WHERE id=:id AND state='writing' AND candidate_prefix=:prefix RETURNING id
        """),
            dict(id=claim.id, prefix=claim.prefix),
        )
        if changed:
            await s.execute(
                text(f"""
                UPDATE workbench.{table} SET {state}=:failed,updated_at=clock_timestamp()
                WHERE id=:id AND {state}='staging'
            """),
                dict(id=claim.target_id, failed=failed),
            )
