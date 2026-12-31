"""Real PostgreSQL migration/connection/constraint tests (disposable loopback only)."""

import asyncio
import json
import runpy
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.db import (
    WORKBENCH_REVISION,
    WorkbenchDatabase,
)


def test_fresh_migrate_exact_135_and_readiness(dsn):
    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in [pool.submit(alembic, dsn, "upgrade", "head") for _ in range(2)]:
            future.result()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("""SELECT count(DISTINCT table_name),count(*) FROM information_schema.columns
            WHERE table_schema='workbench'""").fetchone() == (10, 135)
        assert conn.execute("SELECT to_regnamespace('workbench_archive_0013') IS NULL").fetchone() == (True,)
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            WORKBENCH_REVISION,
        )
        assert conn.execute("SELECT config_value FROM workbench.common_configs WHERE config_key='multi_image_enabled'").fetchone() is None
        assert conn.execute("SELECT count(*) FROM workbench.common_configs WHERE config_group='job_policy'").fetchone() == (0,)

    async def exercise():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        try:
            await db.check_schema()
            await db.probe_ready({"image_video": "callback_v24", "text": "callback_v24"})
            with pytest.raises(RuntimeError):
                await db.probe_ready({"image_video": "receipt_v23"})
        finally:
            await db.dispose()

    asyncio.run(exercise())
    assert alembic(dsn, "downgrade", "0013_workbench_team_members", ok=False).returncode != 0


def test_current_disposable_compose_bootstrap_seeds_roster_and_admin(dsn, monkeypatch):
    """Prevent the fresh one-click fixture from drifting behind a PG migration."""
    alembic(dsn, "upgrade", "head")
    prepare = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tests/compose/prepare.py"))
    monkeypatch.setenv("IMAGE_CAD_PROTOCOL", "callback_v24")
    monkeypatch.setenv("TEXT_CAD_PROTOCOL", "callback_v24")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        try:
            await prepare["seed_database"](db, fixture=False)
            with psycopg.connect(dsn) as conn:
                assert conn.execute("SELECT count(*) FROM workbench.team_workspaces").fetchone() == (0,)
                assert conn.execute("SELECT count(*) FROM workbench.user_roles").fetchone() == (0,)
                conn.execute("UPDATE workbench.job_runtime_config SET max_active=19 WHERE scope='global'")
            await prepare["seed_database"](db, fixture=True)
            await prepare["seed_database"](db, fixture=True)  # startup replay is safe
            with psycopg.connect(dsn) as conn:
                assert conn.execute("""SELECT count(*) FROM workbench.team_workspaces
                    WHERE team_id='local-fixture-team' AND members @> '[{"nt":"local-fixture-member"}]'::jsonb
                    """).fetchone() == (1,)
                assert conn.execute("""SELECT role,priority FROM workbench.user_roles
                    WHERE nt='local-fixture-admin'""").fetchone() == ("admin", 1)
                assert conn.execute("""SELECT max_active FROM workbench.job_runtime_config
                    WHERE scope='global'""").fetchone() == (19,)
            # Once business data exists, replay cannot reset runtime limits or
            # recreate a deliberately removed synthetic administrator.
            with psycopg.connect(dsn) as conn:
                job_id = uuid.uuid4()
                conn.execute("""INSERT INTO workbench.generation_jobs
                  (id,team_id,request_id,request_fingerprint,source_type,name,input_payload,
                   input_state,created_by,updated_by)
                  VALUES(%s,'local-fixture-team',%s,%s,'text','SINGLE-retained',
                   '{"prompt":"retained"}'::jsonb,'ready','local-fixture-member','local-fixture-member')
                """, (job_id, uuid.uuid4(), "f"*64))
                conn.execute("DELETE FROM workbench.user_roles WHERE nt='local-fixture-admin'")
            await prepare["seed_database"](db, fixture=True)
            with psycopg.connect(dsn) as conn:
                assert conn.execute("SELECT name FROM workbench.generation_jobs WHERE id=%s", (job_id,)).fetchone() == ("SINGLE-retained",)
                assert conn.execute("SELECT count(*) FROM workbench.user_roles").fetchone() == (0,)
                assert conn.execute("SELECT max_active FROM workbench.job_runtime_config WHERE scope='global'").fetchone() == (19,)
            monkeypatch.setenv("IMAGE_CAD_PROTOCOL", "receipt_v23")
            with pytest.raises(RuntimeError, match="protocol"):
                await prepare["seed_database"](db, fixture=True)
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_populated_0013_backfill_retains_deleted_asset_and_owner(dsn, monkeypatch):
    alembic(dsn, "upgrade", "0013_workbench_team_members")
    team, asset = uuid.uuid4(), uuid.uuid4()
    views = {v: f"fixture/{v}.png" for v in ("front", "back", "left", "right", "top", "bottom")}
    manifest = {
        v: {
            "key": k,
            "bytes": 42,
            "sha256": "a" * 64,
            "contentType": "image/png",
            "etag": "fake",
        }
        for v, k in views.items()
    }
    manifest["model"] = {
        "key": "fixture/model.glb",
        "bytes": 100,
        "sha256": "b" * 64,
        "contentType": "model/gltf-binary",
        "etag": "fake",
    }
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES ('Root',0,'seed'),('Normal',1,'seed')")
        conn.execute(
            """INSERT INTO workbench.team_workspaces
            (id,official_team_id,team_name,members,update_nt) VALUES (%s,'T001','Synthetic',
            '[{"nt":"USER01","username":"User"}]','seed')""",
            (team,),
        )
        conn.execute(
            """INSERT INTO workbench.assets(id,workspace_id,created_by,name,source,kind,format,
            state,bucket,model_key,preview_keys,file_manifest,deleted_by,deleted_at)
            VALUES(%s,%s,'user01','SINGLE-model','upload','single','glb','saved','fixture-bucket',
                   'fixture/model.glb',%s::jsonb,%s::jsonb,'user01',now())""",
            (asset, team, json.dumps(views), json.dumps(manifest)),
        )
    assert alembic(dsn, "upgrade", "head", ok=False).returncode != 0
    monkeypatch.setenv("WORKBENCH_SCHEMA_BACKUP_CONFIRMED", "1")
    monkeypatch.setenv("WORKBENCH_SCHEMA_DRAIN_CONFIRMED", "1")
    monkeypatch.setenv("WORKBENCH_SCHEMA_BACKUP_REF", "synthetic-populated-fixture")
    # External dependencies must prevent the staging DROP rather than be
    # removed via CASCADE. PostgreSQL rolls back all preceding DDL.
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE VIEW public.retained_roles AS SELECT nt FROM workbench.user_roles")
    assert alembic(dsn, "upgrade", "head", ok=False).returncode != 0
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT to_regnamespace('workbench_archive_0013') IS NULL").fetchone() == (True,)
        assert conn.execute("SELECT count(*) FROM public.retained_roles").fetchone() == (2,)
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == ("0013_workbench_team_members",)
        conn.execute("DROP VIEW public.retained_roles")
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            """SELECT a.state,a.is_deleted,a.file_manifest,ta.team_id,t.members
            FROM workbench.assets a JOIN workbench.team_assets ta ON ta.asset_id=a.id
            JOIN workbench.team_workspaces t ON t.team_id=ta.team_id WHERE a.id=%s""",
            (asset,),
        ).fetchone()
        assert row[0:2] == ("saved", True) and row[3] == "T001"
        assert row[2]["model"] == manifest["model"] and row[2]["views"] == {
            v: manifest[v] for v in views
        }
        assert row[4][0]["nt"] == "user01"
        assert conn.execute("SELECT nt,role,priority FROM workbench.user_roles ORDER BY nt").fetchall() == [
            ("normal", "admin", 1), ("root", "admin", 0),
        ]
        assert conn.execute("SELECT to_regnamespace('workbench_archive_0013') IS NULL").fetchone() == (True,)
        for role, priority in (("viewer", 0), ("admin", 2), ("admin", -1)):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute("INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES (%s,%s,%s,'test')",
                             (f"invalid-{role}-{priority}",role,priority))


def test_library_asset_type_backfills_and_enforces_static_glb(dsn):
    alembic(dsn, "upgrade", "0025_job_delete")
    vendor, category, legacy = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn) as conn:
        for ident, group in ((vendor, "vendor"), (category, "category")):
            conn.execute("""INSERT INTO workbench.common_configs
                (id,config_group,config_key,config_value,updated_by)
                VALUES(%s,%s,'fab-test','"Test"'::jsonb,'fixture')""", (ident, group))
        conn.execute("""INSERT INTO workbench.robot_library_assets
            (id,vendor_id,category_id,name,format,bucket,created_by,updated_by,status)
            VALUES(%s,%s,%s,'Legacy robot','urdf','fixture','fixture','fixture','staging')""",
            (legacy,vendor,category))
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT asset_type FROM workbench.robot_library_assets WHERE id=%s",(legacy,)).fetchone() == ("robot",)
    for fmt, typ in (("urdf","fab_static"),("zip","fab_static"),("glb","unknown")):
        with pytest.raises(psycopg.errors.CheckViolation):
            with psycopg.connect(dsn) as conn:
                conn.execute("""INSERT INTO workbench.robot_library_assets
                    (id,vendor_id,category_id,name,format,bucket,created_by,updated_by,status,asset_type)
                    VALUES(%s,%s,%s,'Invalid',%s,'fixture','fixture','fixture','staging',%s)""",
                    (uuid.uuid4(),vendor,category,fmt,typ))
    with psycopg.connect(dsn) as conn:
        conn.execute("""INSERT INTO workbench.robot_library_assets
            (id,vendor_id,category_id,name,format,bucket,created_by,updated_by,status,asset_type)
            VALUES(%s,%s,%s,'Environment','glb','fixture','fixture','fixture','staging','fab_static')""",
            (uuid.uuid4(),vendor,category))
        assert conn.execute("SELECT count(*) FROM workbench.robot_library_assets WHERE asset_type='fab_static'").fetchone() == (1,)
