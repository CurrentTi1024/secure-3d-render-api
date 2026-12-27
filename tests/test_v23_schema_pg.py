"""Real PostgreSQL migration/connection/constraint tests (disposable loopback only)."""

import asyncio
import hashlib
import json
import os
import runpy
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import make_url

from workshop_api.db import (
    PHASE1_REVISION,
    V23_API_PROFILE,
    V23_REVISION,
    V23_SCHEMA_TABLES,
    V23_WORKER_PROFILE,
    V23Database,
)
from workshop_api.preflight import CHECKS, PHASE_ONE_TABLES

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def dsn():
    configured = os.getenv("WORKSHOP_V23_TEST_DSN")
    if not configured:
        pytest.skip("Set WORKSHOP_V23_TEST_DSN to an isolated loopback test server.")
    url = make_url(configured)
    if url.host not in {"127.0.0.1", "::1"}:
        pytest.fail("Refusing to create disposable databases on a non-loopback host.")
    name = f"test_v23_schema_{uuid.uuid4().hex}"
    admin_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield url.set(
                drivername="postgresql",
                database=name,
            ).render_as_string(hide_password=False)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def alembic(dsn, *args, ok=True):
    env = {
        **os.environ,
        "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
        "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    env.pop("WORKSHOP_DATABASE_CA_FILE", None)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if ok:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


def test_fresh_migrate_and_concurrent_admission_to_migration(dsn):
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(alembic, dsn, "upgrade", "head") for _ in range(2)]
        for future in futures:
            future.result()
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            V23_REVISION,
        )
        tables = conn.execute(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='workshop'"
        ).fetchall()
        assert {row[0] for row in tables} == V23_SCHEMA_TABLES
        legacy = conn.execute(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='public'"
        ).fetchall()
        assert {row[0] for row in legacy} == {"alembic_version", "projects", *PHASE_ONE_TABLES}
        assert conn.execute(
            "SELECT scope,max_active,worker_max_active,max_starts,window_seconds "
            "FROM workshop.job_runtime_config ORDER BY scope"
        ).fetchall() == [
            ("global", 4, 2, 2, 60),
            ("image_video", 2, 2, 2, 60),
            ("text", 2, 2, 2, 60),
        ]


def test_legacy_projects_preserved_and_pristine_downgrade(dsn):
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE TABLE public.projects(id TEXT PRIMARY KEY,body TEXT NOT NULL)")
        conn.execute("INSERT INTO projects VALUES (%s,%s)", ("legacy", '{"retained":true}'))
    alembic(dsn, "upgrade", "head")
    alembic(dsn, "downgrade", PHASE1_REVISION)
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT * FROM public.projects").fetchall() == [
            ("legacy", '{"retained":true}'),
        ]
        assert conn.execute("SELECT to_regnamespace('workshop')").fetchone() == (None,)
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            PHASE1_REVISION,
        )
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM public.projects").fetchone() == (1,)


def test_incomplete_historical_stamp_refuses_without_destructive_migration(dsn):
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE TABLE public.alembic_version(version_num VARCHAR(32) PRIMARY KEY)")
        conn.execute("INSERT INTO public.alembic_version VALUES ('0002_workshop_expand')")
        conn.execute("CREATE TABLE public.generation_jobs(sentinel text)")
        conn.execute("INSERT INTO public.generation_jobs VALUES ('do not delete')")
    result = alembic(dsn, "upgrade", "head", ok=False)
    assert result.returncode != 0
    assert "Historical phase-one schema incomplete" in (result.stdout + result.stderr)
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT sentinel FROM public.generation_jobs").fetchone() == (
            "do not delete",
        )
        assert conn.execute("SELECT to_regnamespace('workshop')").fetchone() == (None,)


def test_unstamped_retired_tables_fail_closed(dsn):
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE TABLE public.assets(sentinel text)")
        conn.execute("INSERT INTO public.assets VALUES ('do not delete')")
    result = alembic(dsn, "upgrade", "head", ok=False)
    assert result.returncode != 0
    assert "assets" in (result.stdout + result.stderr)
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT sentinel FROM public.assets").fetchone() == (
            "do not delete",
        )
        assert conn.execute("SELECT to_regnamespace('workshop')").fetchone() == (None,)


def test_downgrade_refuses_nonempty_business_tables(dsn):
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO workshop.team_workspaces(official_team_id,team_name,roster_revision) "
            "VALUES ('TEAM-1','Team',0)"
        )
    result = alembic(dsn, "downgrade", PHASE1_REVISION, ok=False)
    assert result.returncode != 0
    assert "destructive downgrade refused" in (result.stdout + result.stderr)
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT official_team_id FROM workshop.team_workspaces"
        ).fetchone() == ("TEAM-1",)
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            V23_REVISION,
        )


def test_downgrade_refuses_changed_runtime_config(dsn):
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE workshop.job_runtime_config SET max_active=3,revision=1 "
            "WHERE scope='global'"
        )
    result = alembic(dsn, "downgrade", PHASE1_REVISION, ok=False)
    assert result.returncode != 0
    assert "runtime configuration changed" in (result.stdout + result.stderr)
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT max_active FROM workshop.job_runtime_config WHERE scope='global'"
        ).fetchone() == (3,)


def test_real_manifest_constraint_helpers(dsn):
    alembic(dsn, "upgrade", "head")
    model = "team/T1/model.glb"
    views = {
        role: f"team/T1/{role}.png"
        for role in (
            "front",
            "back",
            "left",
            "right",
            "top",
            "bottom",
        )
    }
    manifest = {
        role: {
            "key": key,
            "sha256": "a" * 64,
            "bytes": 12,
            "etag": '"etag"',
            "contentType": "model/gltf-binary" if role == "model" else "image/png",
        }
        for role, key in {"model": model, **views}.items()
    }

    with psycopg.connect(dsn) as conn:

        def valid(blob):
            return conn.execute(
                "SELECT workshop.valid_manifest(%s::jsonb,%s,%s::jsonb,'glb')",
                (json.dumps(blob), model, json.dumps(views)),
            ).fetchone()[0]

        assert valid(manifest) is True
        for bad in [
            {},
            {k: v for k, v in manifest.items() if k != "left"},
            {**manifest, "model": {**manifest["model"], "bytes": 0.5}},
            {**manifest, "model": {**manifest["model"], "contentType": "image/png"}},
            {**manifest, "front": {**manifest["front"], "key": model}},
            {**manifest, "front": {**manifest["front"], "sha256": None}},
        ]:
            assert valid(bad) is False
        assert conn.execute("SELECT workshop.safe_key('../escape')").fetchone() == (False,)
        assert conn.execute(
            "SELECT workshop.safe_key('team/assets/A/model.glb')"
        ).fetchone() == (True,)

        def extras(extra, deps=()):
            return conn.execute(
                "SELECT workshop.valid_extra_files(%s::jsonb,%s::jsonb,%s,%s::jsonb)",
                (json.dumps(extra), json.dumps(deps), model, json.dumps(views)),
            ).fetchone()[0]

        valid_extra = {**manifest["model"], "key": "team/T1/mesh.glb"}
        assert extras([valid_extra]) is True
        assert extras([manifest["model"]]) is False
        assert extras([valid_extra], [valid_extra]) is False
        assert extras([{**valid_extra, "bytes": 33_554_433}]) is False


def test_table_constraints_and_readiness(dsn):
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        base = (
            "INSERT INTO workshop.team_workspaces"
            "(official_team_id,team_name,roster_revision) VALUES (%s,'Team',0)"
        )
        conn.execute(base, ("T1",))
        for statement, args in [
            (base, ("T1",)),
            ("UPDATE workshop.job_runtime_config SET max_active=-1 WHERE scope='global'", ()),
            (
                "UPDATE workshop.job_runtime_config SET heartbeat_seconds=200 "
                "WHERE scope='global'",
                (),
            ),
            (
                "INSERT INTO workshop.common_configs"
                "(config_group,config_key,value_json,created_by,updated_by) "
                "VALUES ('vendor','acme','{}','admin','admin')",
                (),
            ),
        ]:
            with pytest.raises((psycopg.errors.UniqueViolation, psycopg.errors.CheckViolation)):
                with conn.transaction():
                    conn.execute(statement, args)

    # Verify production per-process budget and real async checkout/release.
    assert V23_API_PROFILE.pool_size + V23_API_PROFILE.max_overflow == 6
    assert V23_WORKER_PROFILE.pool_size + V23_WORKER_PROFILE.max_overflow == 3

    async def validate():
        db = V23Database(dsn, allow_local_plaintext=True)
        try:
            await db.check_schema()
            async with db.transaction() as session:
                assert await session.scalar(text("SHOW statement_timeout")) == "15s"
                assert await session.scalar(text("SHOW lock_timeout")) == "2s"
                assert (
                    await session.scalar(text("SELECT count(*) FROM workshop.team_workspaces"))
                    == 1
                )
            async with db.transaction() as session:
                await session.execute(
                    text("DELETE FROM workshop.job_runtime_config WHERE scope='text'")
                )
            with pytest.raises(RuntimeError, match="runtime configuration"):
                await db.check_schema()
        finally:
            await db.dispose()

    asyncio.run(validate())


def _creation_keys(asset, fence):
    prefix = f"robotic_workshop/team/assets/{asset}/create/{fence}"
    model = prefix + "/model.glb"
    views = {
        key: prefix + "/previews/" + key + ".png"
        for key in (
            "front",
            "back",
            "left",
            "right",
            "top",
            "bottom",
        )
    }
    manifest = {
        role: {
            "key": key,
            "bytes": 64,
            "sha256": "a" * 64,
            "contentType": "model/gltf-binary" if role == "model" else "image/png",
            "etag": '"stored-etag"',
        }
        for role, key in {"model": model, **views}.items()
    }
    return prefix, model, views, manifest


def _team(conn):
    return conn.execute(
        "INSERT INTO workshop.team_workspaces(official_team_id,team_name,roster_revision) "
        "VALUES ('Tcreate','Team',0) RETURNING id"
    ).fetchone()[0]


def _config(conn, group):
    return conn.execute(
        "INSERT INTO workshop.common_configs(config_group,config_key,value_json,created_by,updated_by)"
        " VALUES (%s,'stock','{\"displayName\":\"Stock\"}','admin','admin') RETURNING id",
        (group,),
    ).fetchone()[0]


def test_initial_asset_reservation_fencing_and_retired_cleanup(dsn):
    alembic(dsn, "upgrade", "head")
    asset, actor, request, owner1, owner2 = (
        uuid.uuid4(),
        "member",
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
    )
    prefix1, model1, views1, _ = _creation_keys(asset, 1)
    prefix2, model2, views2, manifest2 = _creation_keys(asset, 2)
    fp = "a" * 64
    expired = [{"prefix": prefix1, "retiredAt": "2026-12-23T00:00:00Z"}]
    with psycopg.connect(dsn) as conn:
        workspace = _team(conn)
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(
                "INSERT INTO workshop.assets(id,workspace_id,created_by,name,creation_request_id,"
                "creation_fingerprint,source,kind,format,state,bucket,model_key,preview_keys)"
                " VALUES (%s,%s,%s,'SINGLE-Upload',%s,%s,'upload','single','glb','staging','bucket',%s,%s::jsonb)",
                (asset, workspace, actor, request, fp, model1, json.dumps(views1)),
            )
        conn.execute(
            "INSERT INTO workshop.assets(id,workspace_id,created_by,name,creation_request_id,"
            "creation_fingerprint,source,kind,format,state,bucket,model_key,preview_keys,"
            "creation_owner,creation_fence,creation_lease_until,creation_expires_at,creation_prefix)"
            " VALUES (%s,%s,%s,'SINGLE-Upload',%s,%s,'upload','single','glb','staging','bucket',%s,%s::jsonb,"
            "%s,1,clock_timestamp()+interval '15 minutes',clock_timestamp()+interval '24 hours',%s)",
            (asset, workspace, actor, request, fp, model1, json.dumps(views1), owner1, prefix1),
        )
        # Inconsistent active prefix / model key and lease past retry horizon rejected.
        for query, params in [
            ("UPDATE workshop.assets SET creation_prefix=%s WHERE id=%s", (prefix2, asset)),
            (
                "UPDATE workshop.assets SET creation_lease_until=creation_expires_at+interval '1 second' WHERE id=%s",
                (asset,),
            ),
            ("UPDATE workshop.assets SET state='saved' WHERE id=%s", (asset,)),
        ]:
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(query, params)
        # Retire active creation, acquire new owner and immutable new keys atomically.
        conn.execute(
            "UPDATE workshop.assets SET state='discarded',creation_owner=NULL,creation_lease_until=NULL,"
            "creation_prefix=NULL,creation_error_code='INTERRUPTED',creation_error_message='Upload expired.',"
            "retired_creations=%s::jsonb,creation_cleanup_after=clock_timestamp()+interval '1 hour' WHERE id=%s",
            (json.dumps(expired), asset),
        )
        conn.execute(
            "UPDATE workshop.assets SET state='staging',creation_fence=2,creation_owner=%s,"
            "creation_lease_until=clock_timestamp()+interval '15 minutes',creation_prefix=%s,"
            "creation_error_code=NULL,creation_error_message=NULL,model_key=%s,preview_keys=%s::jsonb WHERE id=%s",
            (owner2, prefix2, model2, json.dumps(views2), asset),
        )
        assert (
            conn.execute(
                "UPDATE workshop.assets SET state='saved',creation_owner=NULL,creation_lease_until=NULL,"
                "creation_prefix=NULL,file_manifest=%s::jsonb WHERE id=%s AND creation_owner=%s AND creation_fence=1",
                (json.dumps(manifest2), asset, owner1),
            ).rowcount
            == 0
        )
        assert (
            conn.execute(
                "UPDATE workshop.assets SET state='saved',creation_owner=NULL,creation_lease_until=NULL,"
                "creation_prefix=NULL,file_manifest=%s::jsonb WHERE id=%s AND creation_owner=%s AND creation_fence=2",
                (json.dumps(manifest2), asset, owner2),
            ).rowcount
            == 1
        )
        assert conn.execute(
            "SELECT state,creation_fence,retired_creations,model_key FROM workshop.assets WHERE id=%s",
            (asset,),
        ).fetchone() == ("saved", 2, expired, model2)
        conn.execute(
            "UPDATE workshop.assets SET retired_creations='[]',creation_cleanup_after=NULL WHERE id=%s",
            (asset,),
        )
        assert conn.execute(
            "SELECT file_manifest FROM workshop.assets WHERE id=%s",
            (asset,),
        ).fetchone() == (manifest2,)


def test_stock_creation_cannot_publish_partial_or_expired(dsn):
    alembic(dsn, "upgrade", "head")
    ident, owner, request = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    prefix, model, views, manifest = _creation_keys(ident, 1)
    with psycopg.connect(dsn) as conn:
        vendor, category = _config(conn, "vendor"), _config(conn, "category")
        conn.execute(
            "INSERT INTO workshop.robot_library_assets(id,vendor_id,category_id,name,format,bucket,"
            "model_key,preview_keys,creation_state,created_by,updated_by,creation_request_id,creation_fingerprint,"
            "creation_owner,creation_fence,creation_prefix,creation_lease_until,creation_expires_at)"
            " VALUES (%s,%s,%s,'Stock','glb','bucket',%s,%s::jsonb,'staging','admin','admin',%s,%s,%s,1,%s,"
            "clock_timestamp()+interval '15 minutes',clock_timestamp()+interval '24 hours')",
            (
                ident,
                vendor,
                category,
                model,
                json.dumps(views),
                request,
                "b" * 64,
                owner,
                prefix,
            ),
        )
        for query, params in [
            (
                "UPDATE workshop.robot_library_assets SET visible=true,visibility_changed_by='admin',"
                "visibility_changed_at=clock_timestamp() WHERE id=%s",
                (ident,),
            ),
            (
                "UPDATE workshop.robot_library_assets SET creation_state='ready',creation_owner=NULL,"
                "creation_prefix=NULL,creation_lease_until=NULL WHERE id=%s",
                (ident,),
            ),
            (
                "UPDATE workshop.robot_library_assets SET file_manifest=%s::jsonb WHERE id=%s",
                (json.dumps(manifest), ident),
            ),
            (
                "UPDATE workshop.robot_library_assets SET creation_state='failed',creation_owner=NULL,"
                "creation_prefix=NULL,creation_lease_until=NULL WHERE id=%s",
                (ident,),
            ),
        ]:
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(query, params)
        conn.execute(
            "UPDATE workshop.robot_library_assets SET creation_state='ready',creation_owner=NULL,"
            "creation_lease_until=NULL,creation_prefix=NULL,file_manifest=%s::jsonb WHERE id=%s",
            (json.dumps(manifest), ident),
        )
        conn.execute(
            "UPDATE workshop.robot_library_assets SET visible=true,visibility_changed_by='admin',"
            "visibility_changed_at=clock_timestamp() WHERE id=%s",
            (ident,),
        )
        assert conn.execute(
            "SELECT visible,creation_state FROM workshop.robot_library_assets WHERE id=%s",
            (ident,),
        ).fetchone() == (True, "ready")


def test_retired_creation_prefix_validation(dsn):
    alembic(dsn, "upgrade", "head")
    asset, foreign = uuid.uuid4(), uuid.uuid4()
    prefix1, _, _, _ = _creation_keys(asset, 1)
    prefix2, model2, views2, _ = _creation_keys(asset, 2)
    foreignprefix, _, _, _ = _creation_keys(foreign, 1)
    old = {"prefix": prefix1, "retiredAt": "2026-12-23T00:00:00+00:00"}
    with psycopg.connect(dsn) as conn:

        def valid(records):
            return conn.execute(
                "SELECT workshop.valid_retired_creations(%s::jsonb,%s,2,%s)",
                (json.dumps(records), asset, prefix2),
            ).fetchone()[0]

        assert valid([]) is True
        assert valid([old]) is True
        for records in [
            [old, old],
            [{**old, "prefix": prefix2}],
            [{**old, "prefix": foreignprefix}],
            [{**old, "prefix": "../a"}],
            [{**old, "retiredAt": None}],
            [old] * 17,
            [{**old, "prefix": prefix1.replace("/1", "/3")}],
        ]:
            assert valid(records) is False
        assert conn.execute(
            "SELECT workshop.valid_creation_path(%s,%s,2,%s,%s::jsonb)",
            (prefix2, asset, model2, json.dumps(views2)),
        ).fetchone() == (True,)
        assert conn.execute(
            "SELECT workshop.valid_creation_path(%s,%s,2,%s,%s::jsonb)",
            (prefix1, asset, model2, json.dumps(views2)),
        ).fetchone() == (False,)


def test_authoritative_roster_sync_monotonic_and_role_audit(dsn):
    from workshop_api.roster_sync import (
        RosterSnapshot,
        audit_official_admin_observation,
        sync_verified_roster,
    )

    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        try:
            first = RosterSnapshot("UNIQUE_TEAM", "One", 1, ("Alice", "Bob"))
            created = await sync_verified_roster(db, first)
            assert created.status == "created"
            replay = await sync_verified_roster(
                db, RosterSnapshot("UNIQUE_TEAM", "One", 1, ("Bob", "Alice"))
            )
            assert replay.status == "replayed" and replay.workspace_id == created.workspace_id
            with pytest.raises(ValueError):
                await sync_verified_roster(
                    db,
                    RosterSnapshot("UNIQUE_TEAM", "Changed but same revision", 1, ("Alice",)),
                )
            await asyncio.gather(
                sync_verified_roster(db, RosterSnapshot("UNIQUE_TEAM", "Two", 2, ("Alice",))),
                sync_verified_roster(db, RosterSnapshot("UNIQUE_TEAM", "Three", 3, ("Carol",))),
            )
            stale = await sync_verified_roster(db, first)
            assert stale.status == "stale" and stale.revision == 3
            async with db.transaction() as c:
                row = (
                    await c.execute(
                        text("""
                    SELECT team_name,member_nt,roster_revision,is_active
                    FROM workshop.team_workspaces WHERE id=:id
                """),
                        {"id": created.workspace_id},
                    )
                ).one()
                assert tuple(row) == ("Three", ["Carol"], 3, True)
                await audit_official_admin_observation(c, "Alice", True, observed_at=await c.scalar(text("SELECT clock_timestamp()")))
            async with db.transaction() as c:
                await audit_official_admin_observation(c, "Alice", True, observed_at=await c.scalar(text("SELECT clock_timestamp()")))
                count = await c.scalar(
                    text("""
                    SELECT count(*) FROM workshop.workspace_role_grants WHERE nt='Alice'
                """)
                )
                assert count == 1
                await audit_official_admin_observation(c, "Alice", False, observed_at=await c.scalar(text("SELECT clock_timestamp()")))
            async with db.transaction() as c:
                await audit_official_admin_observation(c, "Alice", True, observed_at=await c.scalar(text("SELECT clock_timestamp()")))
                result = (
                    await c.execute(
                        text("""
                    SELECT count(*) n,count(*) FILTER (WHERE revoked_at IS NULL) active
                    FROM workshop.workspace_role_grants WHERE nt='Alice'
                """)
                    )
                ).one()
                assert tuple(result) == (2, 1)
            await sync_verified_roster(
                db, RosterSnapshot("UNIQUE_TEAM", "Three", 4, (), is_active=False)
            )
            async with db.transaction() as c:
                assert (
                    await c.scalar(
                        text("""
                    SELECT NOT is_active FROM workshop.team_workspaces WHERE id=:id
                """),
                        {"id": created.workspace_id},
                    )
                    is True
                )
            with pytest.raises(ValueError):
                RosterSnapshot("robot_library", "Reserved", 1, ("Alice",))
            with pytest.raises(ValueError):
                RosterSnapshot("TEAM", "One", 1, ("Alice", "Alice"))
        finally:
            await db.dispose()

    asyncio.run(scenario())


def _phase_one_snapshot(conn):
    result = {}
    for table in ("projects", *PHASE_ONE_TABLES):
        result[table] = conn.execute(
            sql.SQL("SELECT row_to_json(t)::text FROM public.{} t ORDER BY 1").format(
                sql.Identifier(table)
            )
        ).fetchall()
    return result


def test_historical_phase_one_empty_forward_upgrade(dsn):
    alembic(dsn, "upgrade", PHASE1_REVISION)
    with psycopg.connect(dsn) as conn:
        before = _phase_one_snapshot(conn)
        assert len(before["job_runtime_config"]) == 1
        assert all(not rows for table, rows in before.items() if table != "job_runtime_config")
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert _phase_one_snapshot(conn) == before

    async def scenario():
        from workshop_api.preflight import assert_legacy_cutover, legacy_inventory

        db = V23Database(dsn, allow_local_plaintext=True)
        try:
            await db.check_schema()
            inventory = await legacy_inventory(db)
            assert inventory["legacyPhaseOnePresent"] is True
            assert inventory["legacyPhaseOneRuntimeBootstrapOnly"] is True
            assert inventory["legacyProjectCount"] == 0
            await assert_legacy_cutover(db)  # No evidence needed for untouched seed only.
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_historical_phase_one_populated_forward_preserves_every_row(dsn):
    alembic(dsn, "upgrade", PHASE1_REVISION)
    wid, jid, eid, aid, oid, vendor, category, stock = (uuid.uuid4() for _ in range(8))
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO public.projects VALUES ('legacy','{\"kept\":true}')")
        conn.execute(
            "INSERT INTO public.team_workspaces(id,event_id,official_team_id,created_at)"
            " VALUES(%s,'prior-event','prior-team',clock_timestamp())",
            (wid,),
        )
        conn.execute(
            "INSERT INTO public.generation_jobs(id,workspace_id,created_by,client_request_id,"
            "request_fingerprint,source_type,input_payload,phase,current_attempt_no,created_at,updated_at)"
            " VALUES(%s,%s,'prior-actor',%s,'unchanged','text','{}','queued',1,clock_timestamp(),clock_timestamp())",
            (jid, wid, uuid.uuid4()),
        )
        conn.execute(
            "INSERT INTO public.job_execution_logs(id,job_id,workspace_id,attempt_no,execution_state,"
            "provider_request_id,fence,step_retry_count) VALUES(%s,%s,%s,1,'waiting_admission',%s,0,0)",
            (eid, jid, wid, uuid.uuid4()),
        )
        conn.execute(
            "INSERT INTO public.assets(id,workspace_id,created_by,source,kind,state,name,bucket,model_key,"
            "format,preview_status,created_at,updated_at)"
            " VALUES(%s,%s,'prior-actor','upload','single','saved','prior-name','bucket','legacy/key.glb',"
            "'glb','absent',clock_timestamp(),clock_timestamp())",
            (aid, wid),
        )
        conn.execute(
            "INSERT INTO public.asset_write_ops(id,asset_id,requested_by,state,expected_checksum,created_at)"
            " VALUES(%s,%s,'prior-actor','prepared','prior-checksum',clock_timestamp())",
            (oid, aid),
        )
        for ident, group in ((vendor, "vendor"), (category, "category")):
            conn.execute(
                "INSERT INTO public.common_configs(id,config_group,config_key,value_json,created_at,updated_at,updated_by)"
                " VALUES(%s,%s,'prior','{}',clock_timestamp(),clock_timestamp(),'prior-admin')",
                (ident, group),
            )
        conn.execute(
            "INSERT INTO public.robot_library_assets(id,vendor_config_id,category_config_id,model_name,status,"
            "uploaded_by,bucket,model_key,format,size_bytes,checksum,preview_keys,created_at,updated_at)"
            " VALUES(%s,%s,%s,'prior-model','draft','prior-admin','bucket','legacy/stock.glb','glb',1,"
            "'prior-sha','{}',clock_timestamp(),clock_timestamp())",
            (stock, vendor, category),
        )
        conn.execute(
            "UPDATE public.job_runtime_config SET admission_limit=7,updated_by='prior-admin'"
        )
        before = _phase_one_snapshot(conn)
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert _phase_one_snapshot(conn) == before
        for table in V23_SCHEMA_TABLES - {"job_runtime_config"}:
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM workshop.{}").format(sql.Identifier(table))
            ).fetchone() == (1 if table == "common_configs" else 0,)  # Only the policy seed.
        assert conn.execute("""SELECT config_group,config_key,value_json FROM workshop.common_configs""").fetchone() == (
            "workshop_policy", "read_only", {"readOnly": False}
        )
    # A pristine new schema may be rolled back, but historical data remains.
    alembic(dsn, "downgrade", PHASE1_REVISION)
    with psycopg.connect(dsn) as conn:
        assert _phase_one_snapshot(conn) == before
    result = alembic(dsn, "downgrade", "base", ok=False)
    assert result.returncode != 0
    with psycopg.connect(dsn) as conn:
        assert _phase_one_snapshot(conn) == before


def test_legacy_preflight_blocks_nonempty_cutover_without_verified_report(dsn, tmp_path):
    from workshop_api.preflight import assert_legacy_cutover, legacy_inventory

    alembic(dsn, "upgrade", "head")
    report_path = tmp_path / "synthetic-reconciliation.json"

    def write_report(report):
        raw = json.dumps(report, sort_keys=True).encode()
        report_path.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        try:
            await assert_legacy_cutover(db)
            assert (await legacy_inventory(db))["legacyProjectCount"] == 0
            async with db.transaction() as c:
                # Previous phase-one source alone must block, regardless of projects count.
                await c.execute(
                    text(
                        "INSERT INTO public.team_workspaces(id,event_id,official_team_id,created_at)"
                        " VALUES(gen_random_uuid(),'source-event','source-team',clock_timestamp())"
                    )
                )
            inventory = await legacy_inventory(db)
            assert inventory["legacyProjectCount"] == 0
            assert inventory["legacyPhaseOneCounts"]["team_workspaces"] == 1
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db)
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db, "a" * 64)
            # Synthetic explicit test-only attestation; not a claim of actual migration.
            report = {
                "schemaVersion": 1,
                "decision": "approved",
                "reviewedBy": "test-reviewer",
                "reviewedAt": "2026-12-23T02:30:00Z",
                "inventory": inventory,
                "checks": {check: True for check in CHECKS},
            }
            digest = write_report(report)
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db, "0" * 64, report_path=report_path)
            defective = {
                **report,
                "checks": {**report["checks"], "legacyWritersStopped": False},
            }
            defective_digest = write_report(defective)
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db, defective_digest, report_path=report_path)
            digest = write_report(report)
            await assert_legacy_cutover(db, digest, report_path=report_path, strict_target=True)
            async with db.transaction() as c:
                await c.execute(
                    text(
                        "INSERT INTO workshop.team_workspaces(official_team_id,team_name,roster_revision)"
                        " VALUES('NEWTEAM','New team',0)"
                    )
                )
            # Normal post-cutover additions do not fail runtime readiness;
            # first-cutover CLI exact baseline check still rejects drift.
            await assert_legacy_cutover(db, digest, report_path=report_path)
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(
                    db, digest, report_path=report_path, strict_target=True
                )
            current = await legacy_inventory(db)
            digest = write_report({**report, "inventory": current})
            async with db.transaction() as c:
                await c.execute(
                    text(
                        "DELETE FROM workshop.team_workspaces WHERE official_team_id='NEWTEAM'"
                    )
                )
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db, digest, report_path=report_path)
            digest = write_report(report)
            async with db.transaction() as c:
                await c.execute(
                    text("INSERT INTO public.projects(id,body) VALUES ('legacy-test','{}')")
                )
            # Source/target proof must not be reused if any source count changes.
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db, digest, report_path=report_path)
            # Losing the entire source must not make an approved report optional.
            async with db.transaction() as c:
                await c.execute(text("DELETE FROM public.projects"))
                await c.execute(text("DELETE FROM public.team_workspaces"))
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db, digest, report_path=report_path)
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_legacy_preflight_modified_runtime_seed_is_not_empty(dsn):
    from workshop_api.preflight import assert_legacy_cutover, legacy_inventory

    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE public.job_runtime_config SET admission_limit=3")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        try:
            count = await legacy_inventory(db)
            assert count["legacyProjectCount"] == 0
            assert count["legacyPhaseOneRuntimeBootstrapOnly"] is False
            with pytest.raises(RuntimeError):
                await assert_legacy_cutover(db)
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_forward_guard_upgrade_from_original_rc_only_stamp(dsn):
    # Reproduce the original V2.3 candidate's actual state: 0001 plus the core
    # workshop DDL, without historical public Phase-one tables or the new guard.
    alembic(dsn, "upgrade", "0001_legacy_projects")
    frozen = runpy.run_path(str(ROOT / "migrations" / "versions" / "0002_workshop_v23.py"))[
        "STATEMENTS"
    ]
    with psycopg.connect(dsn) as conn:
        for statement in frozen:
            conn.execute(statement)
        conn.execute("UPDATE public.alembic_version SET version_num='0002_workshop_v23'")
        conn.execute("INSERT INTO public.projects VALUES ('prior-rc','{}')")
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            V23_REVISION,
        )
        assert conn.execute("SELECT to_regclass('public.team_workspaces')").fetchone() == (
            None,
        )
        assert conn.execute(
            "SELECT body FROM public.projects WHERE id='prior-rc'"
        ).fetchone() == ("{}",)
        counts = conn.execute("SELECT workshop.legacy_source_counts()").fetchone()[0]
        assert counts["legacyPhaseOnePresent"] is False
        assert counts["legacyProjectCount"] == 1
        assert not any(counts["legacyPhaseOneCounts"].values())


def test_legacy_inventory_least_privilege_guard_only(dsn):
    from workshop_api.preflight import assert_legacy_cutover, legacy_inventory

    alembic(dsn, "upgrade", "head")
    role = f"test_bridge_reader_{uuid.uuid4().hex}"
    password = uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role),
                sql.Literal(password),
            )
        )
        try:
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA workshop,public TO {}").format(
                    sql.Identifier(role)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA workshop TO {}").format(
                    sql.Identifier(role)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON public.alembic_version TO {}").format(
                    sql.Identifier(role)
                )
            )
            assert conn.execute(
                "SELECT has_function_privilege(%s,'workshop.legacy_source_counts()','EXECUTE'),"
                "has_table_privilege(%s,'public.projects','SELECT'),"
                "has_table_privilege(%s,'public.team_workspaces','SELECT')",
                (role, role, role),
            ).fetchone() == (False, False, False)
            guard = conn.execute(
                "SELECT prosecdef,proconfig FROM pg_proc WHERE oid='workshop.legacy_source_counts()'::regprocedure"
            ).fetchone()
            assert guard == (True, ["search_path=pg_catalog"])

            runtime = (
                make_url(dsn)
                .set(username=role, password=password)
                .render_as_string(hide_password=False)
            )

            async def check_denied():
                db = V23Database(runtime, allow_local_plaintext=True)
                try:
                    with pytest.raises(RuntimeError, match="EXECUTE grant"):
                        await db.check_schema()
                finally:
                    await db.dispose()

            asyncio.run(check_denied())

            conn.execute(
                sql.SQL(
                    "GRANT EXECUTE ON FUNCTION workshop.legacy_source_counts() TO {}"
                ).format(sql.Identifier(role))
            )
            assert conn.execute(
                "SELECT has_function_privilege(%s,'workshop.legacy_source_counts()','EXECUTE'),"
                "has_table_privilege(%s,'public.projects','SELECT'),"
                "has_table_privilege(%s,'public.team_workspaces','SELECT')",
                (role, role, role),
            ).fetchone() == (True, False, False)

            async def check_granted():
                db = V23Database(runtime, allow_local_plaintext=True)
                try:
                    await db.check_schema()
                    assert (await legacy_inventory(db))["legacyProjectCount"] == 0
                    await assert_legacy_cutover(db)
                    async with db.transaction() as c:
                        from sqlalchemy.exc import DBAPIError

                        # This denial must roll back the transaction; isolate it.
                        with pytest.raises(DBAPIError):
                            async with c.begin_nested():
                                await c.execute(text("SELECT * FROM public.projects"))
                finally:
                    await db.dispose()

            asyncio.run(check_granted())
            conn.execute("INSERT INTO public.projects VALUES ('legacy-sensitive','{}')")

            async def check_nonempty():
                db = V23Database(runtime, allow_local_plaintext=True)
                try:
                    await db.check_schema()
                    counts = await legacy_inventory(db)
                    assert counts["legacyProjectCount"] == 1
                    assert "legacy-sensitive" not in json.dumps(counts)
                    with pytest.raises(RuntimeError):
                        await assert_legacy_cutover(db)
                finally:
                    await db.dispose()

            asyncio.run(check_nonempty())
        finally:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_surface_cut_intent_upgrade_from_v24_and_rollback_preserves_business_rows(dsn):
    prior = "0007_v24_role_watermark"
    alembic(dsn, "upgrade", prior)
    workspace = uuid.uuid4()
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """INSERT INTO workshop.team_workspaces
          (id,official_team_id,team_name,member_nt,roster_revision) VALUES(%s,'CUT_MIG','old row',ARRAY['member'],1)
        """,
            (workspace,),
        )
        assert conn.execute(
            "SELECT to_regclass('workshop.surface_cut_intents')"
        ).fetchone() == (None,)
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            V23_REVISION,
        )
        assert conn.execute(
            "SELECT id FROM workshop.team_workspaces WHERE id=%s", (workspace,)
        ).fetchone() == (workspace,)
        assert conn.execute("SELECT count(*) FROM workshop.surface_cut_intents").fetchone() == (
            0,
        )
    alembic(dsn, "downgrade", prior)
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT to_regclass('workshop.surface_cut_intents')"
        ).fetchone() == (None,)
        assert conn.execute(
            "SELECT id FROM workshop.team_workspaces WHERE id=%s", (workspace,)
        ).fetchone() == (workspace,)
        assert conn.execute("SELECT version_num FROM public.alembic_version").fetchone() == (
            prior,
        )
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT id FROM workshop.team_workspaces WHERE id=%s", (workspace,)
        ).fetchone() == (workspace,)


def test_surface_cut_downgrade_refuses_active_cut_owned_write(dsn):
    from test_v24_iso_schema_pg import _descriptors

    from workshop_api.preview_views import ORTHOGONAL_VIEWS

    alembic(dsn, "upgrade", "head")
    model, keys, manifest = _descriptors(ORTHOGONAL_VIEWS)
    asset, operation = uuid.uuid4(), uuid.uuid4()
    with psycopg.connect(dsn) as conn:
        workspace = conn.execute(
            "INSERT INTO workshop.team_workspaces(official_team_id,team_name,roster_revision) "
            "VALUES ('CUT-ACTIVE','CUT-ACTIVE',0) RETURNING id"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO workshop.assets(id,workspace_id,created_by,name,source,kind,format,state,"
            "bucket,model_key,preview_keys,file_manifest) "
            "VALUES(%s,%s,'test','SINGLE-CUT','upload','single','glb','saved','bucket',%s,%s::jsonb,%s::jsonb)",
            (asset, workspace, model, json.dumps(keys), json.dumps(manifest)),
        )
        conn.execute(
            "INSERT INTO workshop.asset_write_ops(id,asset_id,request_id,requested_by,request_fingerprint,"
            "state,previous_revision,previous_manifest,target_manifest,staging_map) "
            "VALUES(%s,%s,%s,'test',%s,'writing',0,%s::jsonb,'{}',%s::jsonb)",
            (operation, asset, uuid.uuid4(), "a"*64, json.dumps(manifest),
             json.dumps({"operation":"surface-cut"})),
        )
    result = alembic(dsn, "downgrade", "0007_v24_role_watermark", ok=False)
    assert result.returncode != 0
    assert "Cannot downgrade while surface cut writes remain active" in result.stderr
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE workshop.asset_write_ops SET state='failed',finished_at=clock_timestamp(),"
                     "error_code='TEST',error_message='fixture drain' WHERE id=%s",(operation,))
    alembic(dsn, "downgrade", "0007_v24_role_watermark")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT state FROM workshop.asset_write_ops WHERE id=%s",(operation,)).fetchone() == ("failed",)
        assert conn.execute("SELECT id FROM workshop.assets WHERE id=%s",(asset,)).fetchone() == (asset,)


def test_current_constraint_smoke_sql(dsn):
    alembic(dsn, "upgrade", "head")
    statement = (ROOT / "tests/fixtures/postgresql-constraints.sql").read_text(
        encoding="utf-8"
    )
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(statement)


def test_process_pool_configuration_defaults_and_overrides(monkeypatch):
    from workshop_api.db import configured_database_profile

    monkeypatch.delenv("WORKSHOP_PG_POOL_SIZE", raising=False)
    monkeypatch.delenv("WORKSHOP_PG_MAX_OVERFLOW", raising=False)
    assert configured_database_profile() == V23_API_PROFILE
    assert configured_database_profile(worker=True) == V23_WORKER_PROFILE
    monkeypatch.setenv("WORKSHOP_PG_POOL_SIZE", "1")
    monkeypatch.setenv("WORKSHOP_PG_MAX_OVERFLOW", "0")
    for worker in (False, True):
        profile = configured_database_profile(worker=worker)
        assert (profile.pool_size, profile.max_overflow) == (1, 0)
        assert profile.statement_timeout_ms == 15000


@pytest.mark.parametrize(
    "name,value",
    [
        ("WORKSHOP_PG_POOL_SIZE", "0"),
        ("WORKSHOP_PG_POOL_SIZE", "101"),
        ("WORKSHOP_PG_POOL_SIZE", "-1"),
        ("WORKSHOP_PG_POOL_SIZE", "01"),
        ("WORKSHOP_PG_MAX_OVERFLOW", "-1"),
        ("WORKSHOP_PG_MAX_OVERFLOW", "101"),
        ("WORKSHOP_PG_MAX_OVERFLOW", "abc"),
        ("WORKSHOP_PG_MAX_OVERFLOW", "1.5"),
        ("WORKSHOP_PG_MAX_OVERFLOW", ""),
    ],
)
def test_process_pool_configuration_fails_closed(monkeypatch, name, value):
    from workshop_api.db import configured_database_profile

    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        configured_database_profile()


def test_real_configured_pool_saturation_and_release(dsn, monkeypatch):
    from dataclasses import replace

    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from workshop_api.db import configured_database_profile

    monkeypatch.setenv("WORKSHOP_PG_POOL_SIZE", "1")
    monkeypatch.setenv("WORKSHOP_PG_MAX_OVERFLOW", "1")

    async def scenario():
        # Short timeout is test-only, production pool wait remains unchanged.
        profile = replace(configured_database_profile(), pool_timeout=0.2)
        db = V23Database(dsn, profile, allow_local_plaintext=True)
        release = asyncio.Event()
        ready = [asyncio.Event(), asyncio.Event()]
        backend_pids = []

        async def hold(index):
            async with db.transaction() as s:
                backend_pids.append(await s.scalar(text("SELECT pg_backend_pid()")))
                ready[index].set()
                await release.wait()

        tasks = [asyncio.create_task(hold(i)) for i in range(2)]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready)), 5)
            assert len(set(backend_pids)) == 2
            assert db.engine.pool.checkedout() == 2
            with pytest.raises(PoolTimeout):
                async with db.transaction() as s:
                    await s.scalar(text("SELECT 1"))
            assert db.engine.pool.checkedout() == 2
            release.set()
            await asyncio.gather(*tasks)
            assert db.engine.pool.checkedout() == 0
            assert db.engine.pool.checkedin() == 1
            async with db.transaction() as s:
                assert await s.scalar(text("SELECT 1")) == 1
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await db.dispose()

    asyncio.run(scenario())
