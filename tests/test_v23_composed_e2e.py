"""Actual loopback PG + MinIO + VTK integration for composed V2.3 HTTP routes.

Official identity and generation provider are deliberately NOT real integrations.
This test creates unique disposable DB/bucket and refuses non-loopback destinations.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url

from workshop_api.app import create_v23_app, identity_dependency
from workshop_api.bootstrap import SyncClientResource
from workshop_api.db import V23Database
from workshop_api.generation_routes import generation_v23_router
from workshop_api.generation_service import GenerationV23Service
from workshop_api.object_store import S3Limits, V23ObjectStore, sdk_client
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.render_client_v1 import PostRenderClient

ROOT = Path(__file__).resolve().parents[1]
NEEDED = (
    "WORKSHOP_V23_TEST_DSN",
    "WORKSHOP_V23_TEST_S3_ENDPOINT",
    "WORKSHOP_V23_TEST_S3_USER",
    "WORKSHOP_V23_TEST_S3_PASSWORD",
    "WORKSHOP_V23_TEST_RENDER_URL",
    "WORKSHOP_V23_TEST_RENDER_TOKEN",
)


@pytest.mark.skipif(
    not all(os.getenv(k) for k in NEEDED),
    reason="Explicit disposable PG, S3, Render test environment required.",
)
def test_composed_import_calibrate_assembly_and_scope():
    trimesh = pytest.importorskip("trimesh")
    url = make_url(os.environ["WORKSHOP_V23_TEST_DSN"])
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert url.host in ("127.0.0.1", "::1")
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    dbname = "test_v23_composed_" + uuid4().hex
    bucket = "workshop-v23-test-" + uuid4().hex
    admin_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    dsn = url.set(drivername="postgresql", database=dbname).render_as_string(
        hide_password=False
    )
    s3config = dict(
        endpoint=endpoint,
        access_key=os.environ["WORKSHOP_V23_TEST_S3_USER"],
        secret_key=os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        region="us-east-1",
        allow_loopback_http=True,
    )
    s3admin = sdk_client(**s3config, limits=S3Limits())
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
        created_bucket = False
        try:
            result = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=ROOT,
                env={
                    **os.environ,
                    "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
                    "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            w1, w2 = uuid4(), uuid4()
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "INSERT INTO workbench.team_workspaces"
                    "(update_nt,id,official_team_id,team_name,members)"
                    "VALUES('fixture',%s,'TEAM1','one',jsonb_build_array(jsonb_build_object('nt','one','username',NULL))),"
                    "('fixture',%s,'TEAM2','two',jsonb_build_array(jsonb_build_object('nt','two','username',NULL)))",
                    (w1, w2),
                )
            s3admin.create_bucket(Bucket=bucket)
            created_bucket = True
            db = V23Database(dsn, allow_local_plaintext=True)
            store = V23ObjectStore.configure(**s3config, bucket=bucket)
            retry_fault = None
            if os.getenv("WORKSHOP_V23_REQUIRE_RENDER_RETRY_TEST") == "1":
                from render_retry_faults import RetryWireFault

                retry_fault = RetryWireFault()
            render_http = httpx.Client(timeout=45, trust_env=False, transport=retry_fault)
            renderer = PostRenderClient(
                render_http,
                origin=render_url,
                token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                canonical=True,
            )

            async def verifier(token):
                if token == "one-test-token":
                    return OfficialClaims('one', "fixture:" + 'one')
                if token == "two-test-token":
                    return OfficialClaims('two', "fixture:" + 'two')
                return None

            identity = OfficialIdentityAdapter(db, verifier)
            # No actual text provider: do not accept new work when worker is unavailable.
            generation = GenerationV23Service(db, store, text_enabled=False)
            app = create_v23_app(
                db,
                origin="http://127.0.0.1",
                identity=identity,
                routers=[
                    generation_v23_router(generation, identity_dependency(identity)),
                    create_metadata_router(db, identity, store),
                    create_editor_router(db, identity, store, renderer),
                ],
                resources=(store, SyncClientResource(render_http)),
            )
            with TestClient(app) as client:
                one = {"Authorization": "Bearer one-test-token"}
                two = {"Authorization": "Bearer two-test-token"}

                def post(path, body, auth=one):
                    result = client.post("/api/workbench/v1/" + path, json=body, headers=auth)
                    assert result.status_code == 200, (
                        path,
                        result.status_code,
                        result.text[:200],
                    )
                    data = result.json()
                    assert data["code"] == 0, (path, data)
                    return data["data"]

                assert post("access/context", {})["activeWorkspaceId"] == str(w1)
                raw = trimesh.creation.box(extents=[0.2, 0.1, 0.08]).export(file_type="glb")
                upload = {
                    "requestId": str(uuid4()),
                    "name": "Box",
                    "kind": "single",
                    "mediaSha256": hashlib.sha256(raw).hexdigest(),
                }
                result = client.post(
                    "/api/workbench/v1/asset/import",
                    headers=one,
                    data=upload,
                    files={"file": ("box.glb", raw, "model/gltf-binary")},
                )
                assert result.status_code == 200, result.text
                data = result.json()
                assert data["code"] == 0, data
                asset = data["data"]["id"]
                revision = data["data"]["revision"]
                summary = post("asset/detail", {"assetId": asset, "source": "workspace"})
                assert summary["name"] == "SINGLE-Box"
                for view in ("front", "back", "left", "right", "top", "bottom"):
                    png = client.post(
                        "/api/workbench/v1/asset/preview",
                        headers=one,
                        json={
                            "assetId": asset,
                            "source": "workspace",
                            "expectedRevision": revision,
                            "view": view,
                        },
                    )
                    assert png.status_code == 200 and png.content.startswith(b"\x89PNG"), (
                        png.text[:200] if not png.content.startswith(b"\x89PNG") else ""
                    )
                wrong = client.post(
                    "/api/workbench/v1/asset/detail",
                    headers=two,
                    json={"assetId": asset, "source": "workspace"},
                )
                assert wrong.status_code == 200 and wrong.json()["code"] in (403, 404)
                opened = post("editor/open", {"assetId": asset})
                scene = opened["scene"]
                assert len(scene["instances"]) == 1
                frame = post("editor/frame", {"frameSeq": 1, "scene": scene, "view": "front"})
                assert frame["frameSeq"] == 1 and frame["imageBase64"].startswith("iVBOR")

                if retry_fault is not None:
                    # Actual ASGI -> API client -> HTTP loopback Render, with only a
                    # synthetic box mutated in transport after manifest construction.
                    def send_fault(mode, seq, *, short=False):
                        retry_fault.arm(mode, raw)
                        prior_timeout = render_http.timeout
                        if short:
                            render_http.timeout = httpx.Timeout(1.0)
                        started = monotonic()
                        try:
                            result = client.post(
                                "/api/workbench/v1/editor/frame", headers=one,
                                json={"frameSeq": seq, "scene": scene, "view": "front"},
                            )
                        finally:
                            elapsed = monotonic() - started
                            render_http.timeout = prior_timeout
                            records = retry_fault.stop()
                        assert "X-Render-Reject-Reason" not in result.headers
                        assert "asset-integrity" not in result.text
                        assert hashlib.sha256(raw).hexdigest() not in result.text
                        assert "glTF" not in result.text
                        return result, records, elapsed

                    def evidence(records, elapsed):
                        return {
                            "httpStatuses": [r["status"] for r in records],
                            "markerPresent": [r["marker"] == "asset-integrity" for r in records],
                            "bodyMutated": [r["mutated"] for r in records],
                            "requestCount": len(records),
                            "elapsedSeconds": round(elapsed, 4),
                            "retryDelaySeconds": (
                                round(records[1]["start"] - records[0]["start"], 4)
                                if len(records) == 2 else None
                            ),
                            "readTimeoutSeconds": [r["timeout"]["read"] for r in records],
                        }

                    recovered, records, elapsed = send_fault("once", 2)
                    assert recovered.status_code == 200 and recovered.json()["code"] == 0
                    assert recovered.json()["data"]["imageBase64"].startswith("iVBOR")
                    assert [(r["status"], r["marker"], r["mutated"]) for r in records] == [
                        (503, "asset-integrity", True), (200, None, False),
                    ]
                    assert records[0]["retry_after"] == "1"
                    assert records[0]["boundary"] != records[1]["boundary"]
                    assert records[1]["start"] - records[0]["start"] >= .95
                    assert records[1]["timeout"]["read"] < records[0]["timeout"]["read"]
                    assert records[1]["timeout"]["write"] < records[0]["timeout"]["write"]
                    assert elapsed < 45  # Small local fixture, not general SLA.

                    measurements = {"recovered": evidence(records, elapsed)}
                    failed, records, elapsed = send_fault("persistent", 3)
                    assert failed.status_code == 503 and failed.json()["code"] == 503
                    assert failed.headers.get("Retry-After") == "1"
                    assert [(r["status"], r["marker"]) for r in records] == [
                        (503, "asset-integrity"), (503, "asset-integrity"),
                    ]

                    measurements["persistent"] = evidence(records, elapsed)
                    busy, records, elapsed = send_fault("busy", 4)
                    assert busy.status_code == 503 and busy.json()["code"] == 503
                    assert len(records) == 1 and records[0]["marker"] is None

                    measurements["syntheticGenericBusy"] = evidence(records, elapsed)
                    short, records, elapsed = send_fault("persistent", 5, short=True)
                    assert short.status_code == 503 and short.json()["code"] == 503
                    assert len(records) == 1 and records[0]["marker"] == "asset-integrity"
                    assert elapsed < 5  # No extra 1-second retry admitted with 1s read/write budget.

                    measurements["shortBudget"] = evidence(records, elapsed)
                    # The public frame path cannot persist the corrupted bytes.
                    with psycopg.connect(dsn) as conn:
                        saved_revision, key, digest = conn.execute(
                            "SELECT revision,model_key,file_manifest->'model'->>'sha256' "
                            "FROM workbench.assets WHERE id=%s", (asset,),
                        ).fetchone()
                    assert saved_revision == revision
                    assert digest == hashlib.sha256(raw).hexdigest()
                    saved = s3admin.get_object(Bucket=bucket, Key=key)
                    try:
                        assert saved["Body"].read() == raw
                    finally:
                        saved["Body"].close()
                    measurements["storedBytesAndRevisionUnchanged"] = True
                    measurements["publicPrivateMarkerAbsent"] = True
                    report = os.getenv("WORKSHOP_V23_RENDER_RETRY_EVIDENCE_FILE")
                    if report:
                        Path(report).write_text(json.dumps(measurements, indent=2), encoding="utf-8")

                scene["instances"][0]["dimensionsMm"] = [200, 100, 80]
                save = post(
                    "editor/save",
                    {
                        "kind": "single",
                        "id": asset,
                        "expectedRevision": revision,
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )
                assert save["id"] == asset and save["revision"] > revision
                refreshed = post("editor/open", {"assetId": asset})
                scene = refreshed["scene"]
                second = {**scene["instances"][0], "id": uuid4().hex, "positionMm": [300, 0, 0]}
                scene["instances"].append(second)
                assembly = post(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "name": "Two boxes",
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )
                reopened = post("editor/open", {"assetId": assembly["id"]})
                assert len(reopened["scene"]["instances"]) == 2
                assert all(
                    "pin" in item and item["pin"] for item in reopened["scene"]["instances"]
                )
                protected = client.post(
                    "/api/workbench/v1/asset/preview",
                    headers=one,
                    json={
                        "assetId": assembly["id"],
                        "source": "workspace",
                        "expectedRevision": assembly["revision"],
                        "view": "front",
                    },
                )
                assert protected.status_code == 200 and protected.content.startswith(b"\x89PNG")
                tasks = post("job/list", {"page": 1, "pageSize": 9})
                assert tasks["total"] == 0
                unavailable = client.post(
                    "/api/workbench/v1/job/text-create",
                    headers=one,
                    json={
                        "requestId": str(uuid4()),
                        "name": "tool",
                        "prompt": "fixture",
                    },
                )
                assert unavailable.status_code == 503
        finally:
            if created_bucket:
                # Prefix and bucket exclusively generated by this test.
                for item in s3admin.list_objects_v2(Bucket=bucket).get("Contents", []):
                    s3admin.delete_object(Bucket=bucket, Key=item["Key"])
                s3admin.delete_bucket(Bucket=bucket)
            s3admin.close()
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(dbname))
            )
