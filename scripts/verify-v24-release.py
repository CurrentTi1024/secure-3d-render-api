"""Run all current V2.4 integration and compatibility gates against explicitly disposable loopback services.

No real database or bucket accepted. Test fixtures create isolated DBs/buckets.
The script fails if any required acceptance test silently skips.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree import ElementTree

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
NEEDED = (
    "WORKSHOP_V23_TEST_DSN",
    "WORKSHOP_V23_TEST_S3_ENDPOINT",
    "WORKSHOP_V23_TEST_S3_USER",
    "WORKSHOP_V23_TEST_S3_PASSWORD",
    "WORKSHOP_V23_TEST_RENDER_URL",
    "WORKSHOP_V23_TEST_RENDER_TOKEN",
)
TESTS = (
    "tests/test_v23_schema_pg.py",
    "tests/test_v23_boundary_storage.py",
    "tests/test_v23_admin_policy.py",
    "tests/test_v23_generation_pg.py",
    "tests/test_generation_selection_multipart.py",
    "tests/test_v23_worker_real_io.py",
    "tests/test_v23_platform.py",
    "tests/test_v23_composed_e2e.py",
    "tests/test_v23_native_archives_e2e.py",
    "tests/test_v23_dense_e2e.py",
    "tests/test_v23_display_contract.py",
    "tests/test_render_request_integrity.py",
    "tests/test_render_integrity_retry.py",
)


V24_TESTS = (
    "tests/test_v24_callback_core_unit.py",
    "tests/test_v24_worker_real_io.py",
    "tests/test_v24_text_callback_source.py",
    "tests/test_v24_text_real_io.py",
    "tests/test_v24_prompt_check.py",
    "tests/test_internal_auth.py",
    "tests/test_official_roster_import.py",
    "tests/test_v24_iso_contract.py",
    "tests/test_v24_iso_schema_pg.py",
    "tests/test_v24_editor_input.py",
    "tests/test_v24_render_strict_transport.py",
    "tests/test_v24_render_stage3_e2e.py",
    "tests/test_v24_metadata_contract.py",
    "tests/test_v24_upload_boundary.py",
    "tests/test_v24_api_hardening.py",
    "tests/test_v24_platform_stage4_e2e.py",
    "tests/test_v24_role_watermark_pg.py",
    "tests/test_workbench_local_roles_pg.py",
    "tests/test_workbench_team_admin_pg.py",
    "tests/test_workbench_roster_members_pg.py",
    "tests/test_workbench_health_probes.py",
    "tests/test_workbench_worker_health.py",
    "tests/test_workspace_eligibility_pg.py",
    "tests/test_surface_cut_contract.py",
    "tests/test_surface_prism_v2_real.py",
)


def run(env):
    # A V2.4 release never silently skips seven-view, actual ingress or retry fences.
    env.update(
        WORKSHOP_V24_TEST_SEVEN_VIEWS="1",
        WORKSHOP_RENDER_V24_STRICT="1",
        WORKSHOP_V23_REQUIRE_RENDER_INTEGRITY_TEST="1",
        WORKSHOP_V23_REQUIRE_RENDER_RETRY_TEST="1",
        WORKSHOP_GLBCUT_E2E="1",
    )

    if (
        env.get("WORKSHOP_V23_REQUIRE_RENDER_RETRY_TEST") == "1"
        and env.get("WORKSHOP_V23_REQUIRE_RENDER_INTEGRITY_TEST") != "1"
    ):
        raise RuntimeError("Retry fault injection requires the real integrity test gate.")
    missing = [name for name in NEEDED if not env.get(name)]
    if missing:
        raise RuntimeError("Missing test configuration: " + ", ".join(missing))
    url = make_url(env["WORKSHOP_V23_TEST_DSN"])
    if url.host not in ("127.0.0.1", "::1"):
        raise RuntimeError("The test database must be disposable loopback PostgreSQL.")
    for name in ("WORKSHOP_V23_TEST_S3_ENDPOINT", "WORKSHOP_V23_TEST_RENDER_URL"):
        if urlsplit(env[name]).hostname not in ("127.0.0.1", "::1"):
            raise RuntimeError("Only disposable loopback test services are accepted.")
    admin_url = url.set(drivername="postgresql")
    with psycopg.connect(
        admin_url.render_as_string(hide_password=False), autocommit=True
    ) as admin:
        names = []
        try:
            for var in ("WORKSHOP_V23_GENERATION_TEST_DSN", "WORKSHOP_PLATFORM_TEST_DSN"):
                name = "test_v23_release_" + uuid4().hex
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                names.append(name)
                dsn = admin_url.set(database=name).render_as_string(hide_password=False)
                env[var] = dsn
                migration_env = {
                    **env,
                    "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
                    "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
                }
                migration_env.pop("WORKSHOP_DATABASE_CA_FILE", None)
                subprocess.run(
                    [sys.executable, "-m", "alembic", "upgrade", "head"],
                    cwd=ROOT,
                    env=migration_env,
                    timeout=60,
                    check=True,
                )
            env.update(
                WORKSHOP_V23_REAL_IO_DSN=env["WORKSHOP_V23_TEST_DSN"],
                WORKSHOP_V23_REAL_IO_S3=env["WORKSHOP_V23_TEST_S3_ENDPOINT"],
                WORKSHOP_V23_REAL_IO_ACCESS_KEY=env["WORKSHOP_V23_TEST_S3_USER"],
                WORKSHOP_V23_REAL_IO_SECRET_KEY=env["WORKSHOP_V23_TEST_S3_PASSWORD"],
                WORKSHOP_PLATFORM_TEST_S3=env["WORKSHOP_V23_TEST_S3_ENDPOINT"],
                WORKSHOP_PLATFORM_TEST_S3_KEY=env["WORKSHOP_V23_TEST_S3_USER"],
                WORKSHOP_PLATFORM_TEST_S3_SECRET=env["WORKSHOP_V23_TEST_S3_PASSWORD"],
                PYTHONDONTWRITEBYTECODE="1",
                PYTHONIOENCODING="utf-8",
                PYTHONUTF8="1",
            )
            tests = (
                TESTS
                + V24_TESTS
                + ("tests/test_surface_cut_admin_audit_real.py",)
                + (
                    ("tests/test_render_ingress_real.py",)
                    if env.get("WORKSHOP_V23_REQUIRE_RENDER_INTEGRITY_TEST") == "1"
                    else ()
                )
            )
            # Machine-readable counts are authoritative. A missing/empty report,
            # skip, or failed test is a failed gate rather than a green workflow.
            with TemporaryDirectory(prefix="workshop-release-report-") as tmp:
                report = Path(tmp) / "pytest.xml"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-q",
                        "-rs",
                        "-p",
                        "no:cacheprovider",
                        f"--junitxml={report}",
                        *tests,
                    ],
                    cwd=ROOT,
                    env=env,
                    timeout=900,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                for stream in (result.stdout, result.stderr):
                    print(
                        stream.encode(
                            sys.stdout.encoding or "utf-8", errors="backslashreplace"
                        ).decode(sys.stdout.encoding or "utf-8")
                    )
                if result.returncode or not report.is_file():
                    raise RuntimeError("Release verification failed or produced no report.")
                cases = ElementTree.parse(report).findall(".//testcase")
                if (
                    not cases
                    or any(
                        case.find(tag) is not None
                        for case in cases
                        for tag in ("failure", "error", "skipped")
                    )
                    or re.search(r"\b[1-9][0-9]* skipped\b", result.stdout)
                ):
                    raise RuntimeError("Release verification failed or skipped required tests.")
                print(f"Release gate: {len(cases)} cases; zero failures, errors or skips.")
        finally:
            # Never remove the configured root database or a database created by someone else.
            for name in names:
                admin.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
                )


if __name__ == "__main__":
    run(dict(os.environ))
