"""Shared synthetic Workbench HTTP and isolated PostgreSQL fixtures."""

import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import HTTPException
from psycopg import sql
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]


class DB:
    async def check_schema(self):
        pass

    async def dispose(self):
        pass


class Identity:
    def __init__(self):
        self.calls = 0

    async def resolve(self, request):
        self.calls += 1
        if request.headers.get("authorization") != "Bearer valid-test-token":
            raise HTTPException(401, "Invalid token.")
        return SimpleNamespace(
            nt="tester", team_id="test-workspace", can_read=True, can_edit=True
        )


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
