"""Persisted foreign Admin actor audit for real disposable PG/MinIO/Render cut."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url

from workshop_api.db import V23Database
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.v23_app import create_v23_app
from workshop_api.v23_bootstrap import SyncClientResource
from workshop_api.v23_platform.editor import create_editor_router
from workshop_api.v23_platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.v23_platform.metadata import VIEWS, create_metadata_router
from workshop_api.v23_platform.surface_cut import create_surface_cut_router
from workshop_api.v23_storage import S3Limits, V23ObjectStore, sdk_client

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = (
    "WORKSHOP_V23_TEST_DSN",
    "WORKSHOP_V23_TEST_S3_ENDPOINT",
    "WORKSHOP_V23_TEST_S3_USER",
    "WORKSHOP_V23_TEST_S3_PASSWORD",
    "WORKSHOP_V23_TEST_RENDER_URL",
    "WORKSHOP_V23_TEST_RENDER_TOKEN",
)


@pytest.mark.skipif(
    os.getenv("WORKSHOP_GLBCUT_E2E") != "1" or not all(os.getenv(k) for k in REQUIRED),
    reason="Requires explicitly disposable real PG/MinIO/Render with GLB surface cut enabled.",
)
def test_real_delegated_cut_persists_actor_and_target_workspace():
    trimesh = pytest.importorskip("trimesh")
    source = trimesh.creation.box(extents=[.2, .1, .08]).export(file_type="glb")
    source_sha = hashlib.sha256(source).hexdigest()
    url = make_url(os.environ["WORKSHOP_V23_TEST_DSN"])
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert url.host in {"127.0.0.1", "::1"}
    assert urlsplit(endpoint).hostname in {"127.0.0.1", "::1"}
    assert urlsplit(render_url).hostname in {"127.0.0.1", "::1"}
    dbname = "test_cut_admin_audit_" + uuid4().hex
    bucket = "workshop-cut-audit-" + uuid4().hex
    admin_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    dsn = url.set(drivername="postgresql", database=dbname).render_as_string(hide_password=False)
    workspace = uuid4()
    team, owner_actor, admin_actor = "CUT_AUDIT_TEAM", "fixture_owner", "fixture_admin"
    owner_token, admin_token = uuid4().hex, uuid4().hex
    config = {
        "endpoint": endpoint,
        "access_key": os.environ["WORKSHOP_V23_TEST_S3_USER"],
        "secret_key": os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        "region": "us-east-1",
        "allow_loopback_http": True,
    }
    s3 = sdk_client(**config, limits=S3Limits())
    created_bucket = created_db = False

    def verified_bytes(manifest):
        response = s3.get_object(Bucket=bucket, Key=manifest["key"])
        try:
            raw = response["Body"].read()
        finally:
            response["Body"].close()
        assert hashlib.sha256(raw).hexdigest() == manifest["sha256"]
        return raw

    with psycopg.connect(admin_dsn, autocommit=True) as pg:
        try:
            pg.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
            created_db = True
            migration_env = {
                **os.environ,
                "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
                "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            migration_env.pop("WORKSHOP_DATABASE_CA_FILE", None)
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                           cwd=ROOT, env=migration_env, timeout=60, check=True)
            with psycopg.connect(dsn) as db_conn:
                db_conn.execute(
                    "INSERT INTO workshop.team_workspaces(id,official_team_id,team_name,member_nt,roster_revision) "
                    "VALUES(%s,%s,'Synthetic audit team',ARRAY[%s],1)",
                    (workspace, team, owner_actor),
                )
            s3.create_bucket(Bucket=bucket)
            created_bucket = True
            db = V23Database(dsn, allow_local_plaintext=True)
            store = V23ObjectStore.configure(**config, bucket=bucket)
            render_http = httpx.Client(timeout=45, trust_env=False)
            renderer = PostRenderClient(
                render_http, origin=render_url, token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                canonical=True,
            )

            async def verifier(token):
                if token == owner_token:
                    return OfficialClaims(owner_actor, False, (team,), team)
                if token == admin_token:
                    return OfficialClaims(admin_actor, True, ())
                return None

            identity = OfficialIdentityAdapter(db, verifier)
            app = create_v23_app(
                db, origin="http://127.0.0.1", identity=identity,
                routers=[
                    create_metadata_router(db, identity, store, surface_cut_enabled=True),
                    create_editor_router(db, identity, store, renderer),
                    create_surface_cut_router(db, identity, store, renderer, enabled=True),
                ],
                resources=(store, SyncClientResource(render_http)),
            )
            admin_headers = {"Authorization": "Bearer " + admin_token,
                             "X-Workspace-Id": str(workspace)}
            owner_headers = {"Authorization": "Bearer " + owner_token}

            with TestClient(app) as client:
                def post(path, body, headers=admin_headers):
                    res = client.post("/api/v1/" + path, json=body, headers=headers)
                    assert res.status_code == 200 and res.json()["code"] == 0
                    assert "X-Render-Reject-Reason" not in res.headers
                    return res.json()["data"]

                context = post("access/context", {})
                assert context["actorNt"] == admin_actor
                assert context["activeWorkspaceId"] == str(workspace)
                assert context["permissions"] == dict(canRead=True, canEdit=True,
                                                     canSubmitRegistration=False)
                no_target = post("access/context", {}, {"Authorization": "Bearer " + admin_token})
                assert no_target["activeWorkspaceId"] is None and not no_target["permissions"]["canEdit"]
                upload = client.post(
                    "/api/v1/asset/import", headers=owner_headers,
                    data={"requestId": str(uuid4()), "name": "Admin audit box", "kind": "single",
                          "mediaSha256": source_sha},
                    files={"file": ("fixture.glb", source, "model/gltf-binary")},
                )
                assert upload.status_code == 200 and upload.json()["code"] == 0
                asset, revision = upload.json()["data"]["id"], upload.json()["data"]["revision"]
                target = {"assetId": asset, "expectedRevision": revision}
                bounds = post("editor/surface-cut-capability", target)
                assert bounds["enabled"]
                lo, hi = bounds["boundsMinM"], bounds["boundsMaxM"]
                minimum = [(lo[0]+hi[0])/2-(hi[0]-lo[0])/8,
                           (lo[1]+hi[1])/2-(hi[1]-lo[1])/8, hi[2]-(hi[2]-lo[2])/8]
                maximum = [(lo[0]+hi[0])/2+(hi[0]-lo[0])/8,
                           (lo[1]+hi[1])/2+(hi[1]-lo[1])/8, hi[2]+.005]
                preview = post("editor/surface-cut-preview", {
                    **target, "cutterMinM": minimum, "cutterMaxM": maximum, "view": "iso",
                })
                with psycopg.connect(dsn) as conn:
                    intent = conn.execute(
                        "SELECT actor_nt,workspace_id,asset_id,source_revision,source_sha "
                        "FROM workshop.surface_cut_intents WHERE id=%s", (preview["previewId"],),
                    ).fetchone()
                    assert intent == (admin_actor, workspace, UUID(asset), revision, source_sha)
                    old = conn.execute("SELECT file_manifest FROM workshop.assets WHERE id=%s",
                                       (asset,)).fetchone()[0]
                assert verified_bytes(old["model"]) == source
                request = {**target, "previewId": preview["previewId"], "requestId": str(uuid4())}
                receipt = post("editor/surface-cut-apply", request)
                assert receipt == {"id": asset, "revision": revision+1}
                assert post("editor/surface-cut-apply", request) == receipt
                with psycopg.connect(dsn) as conn:
                    ledger = conn.execute(
                        "SELECT w.requested_by,w.state,w.previous_revision,a.workspace_id,a.revision,a.file_manifest "
                        "FROM workshop.asset_write_ops w JOIN workshop.assets a ON a.id=w.asset_id "
                        "WHERE w.asset_id=%s AND w.request_id=%s",
                        (asset, request["requestId"]),
                    ).fetchone()
                    assert ledger is not None
                    assert ledger[:5] == (admin_actor, "done", revision, workspace, revision+1)
                    assert conn.execute("SELECT count(*) FROM workshop.surface_cut_intents WHERE asset_id=%s",
                                        (asset,)).fetchone() == (0,)
                new = ledger[5]
                assert new["model"]["sha256"] != source_sha
                assert verified_bytes(new["model"]).startswith(b"glTF")
                assert verified_bytes(old["model"]) == source
                for view in VIEWS:
                    assert verified_bytes(new[view]).startswith(b"\x89PNG\r\n\x1a\n")
                record = {
                    "actualDelegatedAdminActor": True,
                    "actualTargetWorkspace": True,
                    "intentActorAndSourceMatched": True,
                    "revisionBefore": revision,
                    "revisionAfter": revision+1,
                    "committedLedger": True,
                    "sameRequestReplay": True,
                    "sourceBytesRetained": True,
                    "savedSixPngVerified": len(VIEWS),
                    "foreignRegistrationDenied": True,
                }
                report = os.getenv("WORKSHOP_GLBCUT_ADMIN_AUDIT_EVIDENCE")
                if report:
                    Path(report).write_text(json.dumps(record, indent=2), encoding="utf-8")
        finally:
            if created_bucket:
                for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                    for item in page.get("Contents", []):
                        s3.delete_object(Bucket=bucket, Key=item["Key"])
                s3.delete_bucket(Bucket=bucket)
            s3.close()
            if created_db:
                pg.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(dbname)))
