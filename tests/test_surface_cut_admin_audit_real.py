"""Persisted foreign Admin actor audit for real disposable PG/MinIO/Render cut."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from psycopg import sql
from sqlalchemy.engine import make_url
from surface_cut_fixture_helpers import create_generated_box

from workshop_api.app import create_v23_app, identity_dependency
from workshop_api.bootstrap import SyncClientResource
from workshop_api.db import V23Database
from workshop_api.generation_routes import generation_v23_router
from workshop_api.generation_service import GenerationV23Service
from workshop_api.object_store import S3Limits, V23ObjectStore, sdk_client
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.garbage import collect_expired_cut_intents
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.platform.surface_cut import create_surface_cut_router
from workshop_api.preview_views import PREVIEW_VIEWS as VIEWS
from workshop_api.render_client_v1 import PostRenderClient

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
                db_conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(%s,1,'fixture')",(admin_actor,))
                db_conn.execute(
                    "INSERT INTO workbench.team_workspaces(update_nt,id,official_team_id,team_name,members) "
                    "VALUES('fixture',%s,%s,'Synthetic audit team',jsonb_build_array(jsonb_build_object('nt',%s::text,'username',NULL)))",
                    (workspace, team, owner_actor),
                )
            s3.create_bucket(Bucket=bucket)
            created_bucket = True
            db = V23Database(dsn, allow_local_plaintext=True)
            store = V23ObjectStore.configure(**config, bucket=bucket)
            render_http = httpx.Client(timeout=45, trust_env=False)
            renderer = PostRenderClient(
                render_http, origin=render_url, token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                canonical=True, strict=True, hard_deadline=True,
            )


            async def verifier(token):
                if token == owner_token:
                    return OfficialClaims(owner_actor, "fixture:" + owner_actor)
                if token == admin_token:
                    return OfficialClaims(admin_actor, "fixture:" + admin_actor)
                return None

            identity = OfficialIdentityAdapter(db, verifier)
            generation = GenerationV23Service(db, store, text_enabled=True)

            app = create_v23_app(
                db, origin="http://127.0.0.1", identity=identity,
                routers=[
                    generation_v23_router(generation, identity_dependency(identity)),
                    create_metadata_router(db, identity, store, surface_cut_enabled=True),
                    create_editor_router(db, identity, store, renderer, seven_views=True),
                    create_surface_cut_router(db, identity, store, renderer, enabled=True),
                ],
                resources=(store, SyncClientResource(render_http)),
            )
            admin_headers = {"Authorization": "Bearer " + admin_token,
                             "X-Workspace-Id": str(workspace)}
            owner_headers = {"Authorization": "Bearer " + owner_token}

            with TestClient(app) as client:
                def post(path, body, headers=admin_headers, *, code=0):
                    res = client.post("/api/workbench/v1/" + path, json=body, headers=headers)
                    assert res.status_code == (code if code >= 500 else 200), (path, res.text[:250])
                    assert res.json()["code"] == code, (path, res.text[:250])
                    assert "X-Render-Reject-Reason" not in res.headers
                    assert res.headers["cache-control"] == "private, no-store"
                    return res.json()["data"]

                context = post("access/context", {})
                assert context["actorNt"] == admin_actor
                assert context["activeWorkspaceId"] == str(workspace)
                assert context["permissions"] == dict(canRead=True, canEdit=True,
                                                     canSubmitRegistration=False)
                no_target = post("access/context", {}, {"Authorization": "Bearer " + admin_token})
                assert no_target["activeWorkspaceId"] is not None and not no_target["permissions"]["canEdit"]
                upload = client.post(
                    "/api/workbench/v1/asset/import", headers=owner_headers,
                    data={"requestId": str(uuid4()), "name": "Admin audit box", "kind": "single",
                          "mediaSha256": source_sha},
                    files={"file": ("fixture.glb", source, "model/gltf-binary")},
                )
                assert upload.status_code == 200 and upload.json()["code"] == 0
                asset, revision = upload.json()["data"]["id"], upload.json()["data"]["revision"]
                target = {"assetId": asset, "expectedRevision": revision}
                # User upload has the very same GLB bytes but no authoritative
                # image/video generation lineage, so no editing capability.
                assert post("editor/surface-cut-capability", target) == {"enabled": False}

                asset = client.portal.call(
                    create_generated_box, app, db, generation, store, renderer, source, owner_headers)
                text_asset = client.portal.call(
                    lambda: create_generated_box(app, db, generation, store, renderer, source,
                        owner_headers, source_type="text", name="Synthetic text box")
                )
                assert post("editor/surface-cut-capability",
                            {"assetId": text_asset, "expectedRevision": 0}) == {"enabled": False}
                revision = 0
                opened = post("editor/open", {"assetId": asset}, owner_headers)
                scene = opened["scene"]
                scene["instances"][0]["dimensionsMm"] = [240, 150, 96]
                calibrated = post("editor/save", {"kind": "single", "id": asset,
                    "expectedRevision": revision, "requestId": str(uuid4()), "scene": scene}, owner_headers)
                revision = calibrated["revision"]
                with psycopg.connect(dsn) as conn:
                    scale, dimensions, original = conn.execute(
                        "SELECT scale_xyz,dimensions,file_manifest FROM workbench.assets WHERE id=%s",
                        (asset,)).fetchone()
                    assert scale == [1, 1, 1] and dimensions["calibrated"] is True
                    assert dimensions["baseDimensionsMm"] == pytest.approx([240,150,96], abs=.1)
                    assert dimensions["dimensionsMm"] == pytest.approx([240,150,96], abs=.1)
                source = verified_bytes(original["model"])
                source_sha = hashlib.sha256(source).hexdigest()
                target = {"assetId": asset, "expectedRevision": revision}
                bounds = post("editor/surface-cut-capability", target)
                assert bounds["enabled"]
                actual_extents = [(b-a)*1000 for a,b in zip(bounds["boundsMinM"],bounds["boundsMaxM"])]
                assert actual_extents == pytest.approx([240,150,96], abs=.1)
                # Save a real two-instance assembly before cutting; its immutable
                # dependency pins must not change when the original asset is replaced.
                opened = post("editor/open", {"assetId": asset}, owner_headers)
                scene = opened["scene"]
                scene["instances"].append({**scene["instances"][0], "id": uuid4().hex,
                                           "positionMm": [300, 0, 0]})
                assembly = post("editor/save", {"kind": "assembly", "name": "Pinned boxes",
                                "requestId": str(uuid4()), "scene": scene}, owner_headers)
                with psycopg.connect(dsn) as conn:
                    pins = conn.execute("SELECT assembly_dependencies FROM workbench.assets WHERE id=%s",
                                        (assembly["id"],)).fetchone()[0]
                assert pins and all(verified_bytes(pin) == source for pin in pins)
                assert post("editor/surface-cut-capability",
                    {"assetId": assembly["id"], "expectedRevision": assembly["revision"]}) == {"enabled": False}
                lo, hi = bounds["boundsMinM"], bounds["boundsMaxM"]
                minimum = [(lo[0]+hi[0])/2-(hi[0]-lo[0])/8,
                           (lo[1]+hi[1])/2-(hi[1]-lo[1])/8, hi[2]-(hi[2]-lo[2])/8]
                maximum = [(lo[0]+hi[0])/2+(hi[0]-lo[0])/8,
                           (lo[1]+hi[1])/2+(hi[1]-lo[1])/8, hi[2]+.005]
                cut = {**target, "cutterMinM": minimum, "cutterMaxM": maximum, "view": "iso"}
                def preview(): return post("editor/surface-cut-preview", cut)
                def apply_body(p): return {**target, "previewId": p["previewId"],
                                            "requestId": str(uuid4())}

                # Superseded / actor-scoped / cancelled preview IDs do not authorize writes.
                first = preview()
                second = preview()
                post("editor/surface-cut-apply", apply_body(first), code=409)
                post("editor/surface-cut-apply", apply_body(second), owner_headers, code=409)
                post("editor/surface-cut-cancel", {**target, "previewId": second["previewId"]})
                post("editor/surface-cut-cancel", {**target, "previewId": second["previewId"]})
                post("editor/surface-cut-apply", apply_body(second), code=409)

                # Expiry uses PG clock and bounded maintenance deletes the receipt only.
                expired = preview()
                with psycopg.connect(dsn) as conn:
                    conn.execute("""UPDATE workbench.surface_cut_intents
                      SET created_at=clock_timestamp()-interval '10 minutes',
                          expires_at=clock_timestamp()-interval '6 minutes' WHERE id=%s""",
                          (expired["previewId"],))
                post("editor/surface-cut-apply", apply_body(expired), code=409)
                assert client.portal.call(collect_expired_cut_intents, db) == 1

                # Re-observed Admin grant after revoke is not the old authorization.
                revoked = preview()
                with psycopg.connect(dsn) as conn:
                    old_grant = conn.execute(
                        "SELECT admin_role_create_time FROM workbench.surface_cut_intents WHERE id=%s",
                        (revoked["previewId"],),
                    ).fetchone()[0]
                    assert old_grant is not None
                with psycopg.connect(dsn) as conn:
                    conn.execute("DELETE FROM workbench.user_roles WHERE nt=%s",(admin_actor,))
                # Access context is a successful eligibility report, even for a valid
                # token with no eligible workspace. It must not grant access.
                denied = post("access/context", {})
                assert denied["isAdmin"] is False and denied["libraryAdmin"] is False
                assert denied["activeWorkspaceId"] is None and denied["workspaces"] == []
                assert denied["permissions"] == dict(canRead=False, canEdit=False,
                                                     canSubmitRegistration=False)
                assert denied["features"]["surfaceCut"] is False
                post("editor/surface-cut-preview", cut, code=403)
                post("editor/surface-cut-apply", apply_body(revoked), code=403)
                with psycopg.connect(dsn) as conn:
                    assert conn.execute(
                        "SELECT NOT EXISTS(SELECT 1 FROM workbench.user_roles WHERE create_time=%s)",
                        (old_grant,),
                    ).fetchone() == (True,)
                    assert conn.execute(
                        "SELECT revision FROM workbench.assets WHERE id=%s", (asset,),
                    ).fetchone() == (revision,)
                with psycopg.connect(dsn) as conn:
                    conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(%s,1,'fixture')",(admin_actor,))
                assert post("access/context", {})["libraryAdmin"] is True
                with psycopg.connect(dsn) as conn:
                    new_grant = conn.execute(
                        "SELECT create_time FROM workbench.user_roles WHERE nt=%s AND role=1",
                        (admin_actor,),
                    ).fetchone()[0]
                    assert new_grant != old_grant
                post("editor/surface-cut-apply", apply_body(revoked), code=409)

                rejected = preview()
                failed = apply_body(rejected)
                original_surface = renderer.surface_cut
                def fail_derive(action, raw, **options):
                    if action == "surface-cut-derive":
                        raise HTTPException(503, "Synthetic pre-commit interruption.")
                    return original_surface(action, raw, **options)
                renderer.surface_cut = fail_derive
                try:
                    post("editor/surface-cut-apply", failed, code=503)
                finally:
                    renderer.surface_cut = original_surface
                with psycopg.connect(dsn) as conn:
                    assert conn.execute("SELECT revision FROM workbench.assets WHERE id=%s", (asset,)).fetchone() == (revision,)
                    assert conn.execute("SELECT state FROM workbench.asset_write_ops WHERE asset_id=%s AND request_id=%s",
                                        (asset, failed["requestId"])).fetchone() == ("failed",)
                post("editor/surface-cut-apply", failed, code=409)

                front = post("editor/surface-cut-preview", {**cut, "view": "front"})
                with psycopg.connect(dsn) as conn:
                    front_digest = conn.execute("SELECT derived_sha FROM workbench.surface_cut_intents WHERE id=%s",
                                                (front["previewId"],)).fetchone()[0]
                preview = preview()
                assert set(preview) == {"previewId","assetId","revision","sourceFaces","resultFaces","view",
                                       "previewPng","sourcePreviewPng","expiresAt","anchorCompensationM"}
                with Image.open(io.BytesIO(base64.b64decode(preview["sourcePreviewPng"], validate=True))) as before:
                    with Image.open(io.BytesIO(base64.b64decode(preview["previewPng"], validate=True))) as after:
                        assert before.size == after.size == (1000,700)
                        assert ImageChops.difference(before.convert("RGB"), after.convert("RGB")).getbbox() is not None
                with psycopg.connect(dsn) as conn:
                    assert conn.execute("SELECT derived_sha FROM workbench.surface_cut_intents WHERE id=%s",
                                        (preview["previewId"],)).fetchone()[0] == front_digest
                post("editor/surface-cut-apply", apply_body(front), code=409)
                with psycopg.connect(dsn) as conn:
                    intent = conn.execute(
                        "SELECT actor_nt,workspace_id,asset_id,source_revision,source_sha,admin_role_create_time "
                        "FROM workbench.surface_cut_intents WHERE id=%s", (preview["previewId"],),
                    ).fetchone()
                    assert intent[:5] == (admin_actor, workspace, UUID(asset), revision, source_sha)
                    assert intent[5] is not None
                    old = conn.execute("SELECT file_manifest FROM workbench.assets WHERE id=%s",
                                       (asset,)).fetchone()[0]
                assert verified_bytes(old["model"]) == source
                request = {**target, "previewId": preview["previewId"], "requestId": str(uuid4())}
                def concurrent_apply():
                    response = client.post("/api/workbench/v1/editor/surface-cut-apply", headers=admin_headers, json=request)
                    assert response.status_code == 200, response.text[:250]
                    return response.json()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    a, b = list(pool.map(lambda _: concurrent_apply(), range(2)))
                assert {a["code"], b["code"]} <= {0,409} and 0 in (a["code"],b["code"])
                receipt = (a if a["code"] == 0 else b)["data"]
                assert receipt == {"id": asset, "revision": revision+1}
                assert post("editor/surface-cut-apply", request) == receipt
                post("editor/surface-cut-capability", target, code=409)
                with psycopg.connect(dsn) as conn:
                    ledger = conn.execute(
                        "SELECT w.requested_by,w.state,w.previous_revision,a.workspace_id,a.revision,a.file_manifest "
                        "FROM workbench.asset_write_ops w JOIN workbench.assets a ON a.id=w.asset_id "
                        "WHERE w.asset_id=%s AND w.request_id=%s",
                        (asset, request["requestId"]),
                    ).fetchone()
                    assert ledger is not None
                    assert ledger[:5] == (admin_actor, "done", revision, workspace, revision+1)
                    assert conn.execute("SELECT count(*) FROM workbench.surface_cut_intents WHERE asset_id=%s",
                                        (asset,)).fetchone() == (0,)
                    assert conn.execute("SELECT assembly_dependencies FROM workbench.assets WHERE id=%s",
                                        (assembly["id"],)).fetchone()[0] == pins
                assert all(verified_bytes(pin) == source for pin in pins)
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
                    "sameRequestReplay": True, "concurrentApplyOnce": True,
                    "previewSupersededAndCancelled": True, "expiredCleanup": True,
                    "regrantStalePreviewRejected": True, "failedWriteFenced": True,
                    "immutableAssemblyPins": True,
                    "sourceBytesRetained": True,
                    "savedSevenPngVerified": len(VIEWS),
                    "imageJobSourceVerified": True, "uploadRejected": True, "textRejected": True,
                    "calibratedBakedGeometryVerified": True,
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
