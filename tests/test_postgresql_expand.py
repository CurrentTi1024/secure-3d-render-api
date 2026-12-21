"""Opt-in tests against an isolated real PostgreSQL test server; never production."""
import asyncio
import os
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
from sqlalchemy.exc import TimeoutError as PoolTimeout

from workshop_api.db import PHASE1_REVISION, AsyncDatabase, DatabaseProfile, connection_options

ROOT = Path(__file__).resolve().parents[1]
POSTGRES = os.getenv("WORKSHOP_PHASE1_TEST_DSN")
PROJECT = "2027/demo/unmapped-team"
BODY = (
    '{"revision":7,"assets":[],"nodes":[],"undo":[],"redo":[],'
    '"jobs":{"legacy":{"name":"Legacy job","kind":"text","status":"failed"}}}'
)


@pytest.fixture
def db_urls():
    if not POSTGRES:
        pytest.skip("WORKSHOP_PHASE1_TEST_DSN must point to a disposable loopback PostgreSQL server.")
    url = make_url(POSTGRES)
    if url.host not in {"127.0.0.1", "::1"}:
        pytest.fail("Refusing to create disposable test databases on a non-loopback host.")
    admin_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    name = f"test_expand_{uuid.uuid4().hex}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield (
                url.set(drivername="postgresql", database=name).render_as_string(hide_password=False),
                url.set(drivername="postgresql+asyncpg", database=name).render_as_string(hide_password=False),
            )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def alembic(url, *args, check=True):
    env = {**os.environ, "WORKSHOP_MIGRATION_DATABASE_URL": url,
           "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1"}
    env.pop("WORKSHOP_DATABASE_CA_FILE", None)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=45,
    )
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


def test_fresh_and_repeated_migrations_serialize(db_urls):
    dsn, url = db_urls
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(alembic, url, "upgrade", "head") for _ in range(2)]
        for task in tasks:
            task.result()
    assert "No new upgrade operations" in alembic(url, "check").stdout
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (PHASE1_REVISION,)
        assert conn.execute("""
            SELECT worker_concurrency, worker_global_concurrency, admission_limit, admission_window_seconds
              FROM job_runtime_config WHERE config_id = 'generation'
        """).fetchone() == (2, 4, 2, 60)
        assert conn.execute("SELECT count(*) FROM projects").fetchone() == (0,)
    assert alembic(url, "downgrade", "base", check=False).returncode != 0


def test_exact_existing_schema_and_old_entrypoint_remain_compatible(db_urls, tmp_path):
    dsn, url = db_urls
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        conn.execute("INSERT INTO projects (id,body) VALUES (%s,%s)", (PROJECT, BODY))
    alembic(url, "upgrade", "head")
    alembic(url, "check")
    result = subprocess.run(
        [sys.executable, "-c", f"""
import json
from workshop_api.store import project
with project({PROJECT!r}) as state:
    assert state == json.loads({BODY!r})
with project({PROJECT!r}, 7) as state:
    state["nodes"].append({{"id": "synthetic-node"}})
with project({PROJECT!r}) as state:
    assert state["revision"] == 8 and state["nodes"][0]["id"] == "synthetic-node"
        """],
        cwd=ROOT, env={**os.environ, "LOCAL_DEMO": "1", "DATABASE_URL": dsn,
                       "DATA_ROOT": str(tmp_path), "PYTHONPATH": str(ROOT / "src")},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM team_workspaces").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM generation_jobs").fetchone() == (0,)


@pytest.mark.parametrize("bad_schema", [
    "CREATE TABLE projects (id TEXT PRIMARY KEY, body JSONB NOT NULL)",
    "CREATE SCHEMA legacy; CREATE TABLE legacy.projects (id TEXT PRIMARY KEY, body TEXT NOT NULL)",
    "CREATE VIEW projects AS SELECT 'a'::text AS id, 'b'::text AS body",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, body TEXT NOT NULL, extra TEXT)",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, body TEXT NOT NULL); ALTER TABLE projects ENABLE ROW LEVEL SECURITY",
    "CREATE TABLE projects (id TEXT PRIMARY KEY, body TEXT NOT NULL); CREATE INDEX on projects(body)",
])
def test_incompatible_legacy_rejected_without_expand(db_urls, bad_schema):
    dsn, url = db_urls
    with psycopg.connect(dsn) as conn:
        conn.execute(bad_schema)
    result = alembic(url, "upgrade", "head", check=False)
    assert result.returncode != 0
    assert "Legacy public.projects is incompatible" in result.stderr
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT to_regclass('generation_jobs')").fetchone() == (None,)
        remaining = "legacy.projects" if bad_schema.startswith("CREATE SCHEMA") else "projects"
        assert conn.execute("SELECT to_regclass(%s)::text", (remaining,)).fetchone() == (remaining,)


def test_async_runtime_role_is_bounded_and_recovers(db_urls):
    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    role = f"runtime_{uuid.uuid4().hex}"
    pword = uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(pword),
        ))
        conn.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("GRANT SELECT ON alembic_version TO {}").format(sql.Identifier(role)))
    runtime_url = make_url(url).set(username=role, password=pword).render_as_string(hide_password=False)

    async def verify():
        db = AsyncDatabase(runtime_url, DatabaseProfile(1, 0, pool_timeout=0.12),
                           allow_local_plaintext=True)
        try:
            await db.check_schema()
            async with db.transaction() as one:
                assert await one.scalar(text("SELECT current_user")) == role
                assert await one.scalar(text("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")) is False
                assert await one.scalar(text("SHOW statement_timeout")) == "15s"
                with pytest.raises(PoolTimeout):
                    async with db.transaction() as two:
                        await two.execute(text("SELECT 1"))
            async with db.transaction() as three:
                pid = await three.scalar(text("SELECT pg_backend_pid()"))
            with psycopg.connect(dsn, autocommit=True) as admin:
                assert admin.execute("SELECT pg_terminate_backend(%s)", (pid,)).fetchone() == (True,)
            async with db.transaction() as recovered:
                assert await recovered.scalar(text("SELECT 1")) == 1
            await db.check_schema()
        finally:
            await db.dispose()

    try:
        asyncio.run(verify())
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def test_tls_is_required_except_explicit_loopback():
    profile = DatabaseProfile(1, 0)
    dsn = "postgresql://the_test_user:sample@pg.invalid/test_db"
    url, options = connection_options(dsn, profile)
    assert url.drivername == "postgresql+asyncpg"
    assert options["ssl"].check_hostname is True
    with pytest.raises(ValueError, match="local tests"):
        connection_options(dsn, profile, allow_local_plaintext=True)
    with pytest.raises(ValueError, match="without DSN query"):
        connection_options(dsn + "?sslmode=disable", profile)


def test_normalized_constraints_in_real_postgresql(db_urls):
    from psycopg.types.json import Jsonb

    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    workspace, other, job, execution, client_req, provider_req = (uuid.uuid4() for _ in range(6))
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO team_workspaces VALUES (%s,'synthetic-event','team-1',now()),"
            "(%s,'another-event','team-1',now())", (workspace, other),
        )
        conn.execute("""
            INSERT INTO generation_jobs VALUES
            (%s,%s,'editor',%s,'fingerprint','text','{}','queued',1,now(),now())
        """, (job, workspace, client_req))

        def append_attempt(id_, scope, attempt, provider):
            conn.execute("""
                INSERT INTO job_execution_logs
                  (id,job_id,workspace_id,attempt_no,execution_state,provider_request_id,due_at)
                VALUES (%s,%s,%s,%s,'waiting_admission',%s,now())
            """, (id_, job, scope, attempt, provider))

        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            append_attempt(execution, other, 1, provider_req)
        append_attempt(execution, workspace, 1, provider_req)
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            append_attempt(uuid.uuid4(), workspace, 2, uuid.uuid4())

        def pending_result(scope, views):
            conn.execute("""
                INSERT INTO assets
                  (id,workspace_id,created_by,source,kind,state,execution_id,name,bucket,model_key,
                   format,size_bytes,checksum,preview_keys,preview_status,created_at,updated_at)
                VALUES (%s,%s,'editor','ai','single','pending_review',%s,'model','test','file.glb',
                        'glb',1024,'synthetic-checksum',%s,'ready',now(),now())
            """, (uuid.uuid4(), scope, execution, Jsonb(views)))

        views = {key: f"{key}.png" for key in ("front", "back", "left", "right", "top", "bottom")}
        for invalid in ({}, {**views, "top": None}, {**views, "extra": "iso.png"}):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                pending_result(workspace, invalid)
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            pending_result(other, views)
        pending_result(workspace, views)
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute("UPDATE assets SET deleted_at = now()")
        for invalid in ([1, 1], [-1, 1, 1], [True, 1, 1], {"x": 1}, [[1], 1, 1]):
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute("UPDATE assets SET scale_xyz = %s", (Jsonb(invalid),))
        conn.execute("UPDATE assets SET state = 'saved', deleted_at = now()")
        conn.execute("UPDATE job_runtime_config SET admission_limit = 0")
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute("UPDATE job_runtime_config SET heartbeat_seconds = lease_seconds")
        conn.commit()  # Deferred FK succeeds only once the matching execution exists.
