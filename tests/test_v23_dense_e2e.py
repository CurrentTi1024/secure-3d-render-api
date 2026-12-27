"""Actual loopback PG + MinIO + VTK dense static source and assembly integration.

Official identity and generation provider are deliberately NOT real integrations.
This test creates unique disposable DB/bucket and refuses non-loopback destinations.
"""

import hashlib
import os
import subprocess
import sys
from pathlib import Path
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
def test_dense_import_calibrate_save_reopen_scope():
    trimesh = pytest.importorskip("trimesh")
    url = make_url(os.environ["WORKSHOP_V23_TEST_DSN"])
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert url.host in ("127.0.0.1", "::1")
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    dbname = "test_v23_dense_" + uuid4().hex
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
            render_http = httpx.Client(timeout=45, trust_env=False)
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
                import numpy as np

                def surface(n):
                    y, x = np.mgrid[0 : n + 1, 0 : n + 1]
                    x, y = x / n, y / n
                    vertices = np.column_stack(
                        [x.ravel(), y.ravel(), (0.12 * np.sin(x * 13) * np.cos(y * 11)).ravel()]
                    )
                    a = (np.arange(n)[:, None] * (n + 1) + np.arange(n)).ravel()
                    b = a + 1
                    c = a + n + 1
                    d = c + 1
                    faces = np.concatenate(
                        [np.column_stack([a, b, c]), np.column_stack([b, d, c])]
                    )
                    return trimesh.Trimesh(
                        vertices=vertices, faces=faces, process=False
                    ).export(file_type="glb")

                def upload(name, raw):
                    result = client.post(
                        "/api/workbench/v1/asset/import",
                        headers=one,
                        data={
                            "requestId": str(uuid4()),
                            "name": name,
                            "kind": "single",
                            "mediaSha256": hashlib.sha256(raw).hexdigest(),
                        },
                        files={"file": (name + ".glb", raw, "model/gltf-binary")},
                    )
                    assert result.status_code == 200 and result.json()["code"] == 0, (
                        result.text[:500]
                    )
                    return result.json()["data"]

                dense_raw = surface(800)
                regular_raw = surface(707)
                assert len(dense_raw) < 32 * 1024**2 and len(regular_raw) < 32 * 1024**2
                first = upload("Dense1280000", dense_raw)
                second = upload("Regular999698", regular_raw)
                denied = client.post(
                    "/api/workbench/v1/asset/detail", headers=two, json={"assetId": first["id"]}
                )
                assert denied.status_code == 200 and denied.json()["code"] in (403, 404)
                dense = post("asset/detail", {"assetId": first["id"]})
                assert dense["approximate"] is True and dense["originalTriangles"] == 1_280_000
                assert 0 < dense["renderedTriangles"] <= 1_000_000
                dense_source_sha = hashlib.sha256(dense_raw).hexdigest()
                original_dims = dense["dimensionsMm"]
                opened = post("editor/open", {"assetId": first["id"]})
                scene = opened["scene"]
                calibrated_dims = [v * 1.1 for v in original_dims]
                scene["instances"][0]["dimensionsMm"] = calibrated_dims
                calibrated = post(
                    "editor/save",
                    {
                        "kind": "single",
                        "id": first["id"],
                        "expectedRevision": first["revision"],
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )
                assert calibrated["revision"] == first["revision"] + 1
                refreshed = post("editor/open", {"assetId": first["id"]})
                assert all(
                    abs(a - b) <= max(0.01, abs(b) * 0.001)
                    for a, b in zip(refreshed["asset"]["dimensionsMm"], calibrated_dims)
                )
                with psycopg.connect(dsn) as conn:
                    row = conn.execute(
                        "SELECT file_manifest,scale_xyz FROM workbench.assets WHERE id=%s",
                        (first["id"],),
                    ).fetchone()
                assert row[0]["model"]["sha256"] == dense_source_sha and all(
                    abs(x - 1.1) < 1e-3 for x in row[1]
                )
                scene = refreshed["scene"]
                regular = post("editor/open", {"assetId": second["id"]})
                other = regular["scene"]["instances"][0]
                other["positionMm"] = [1500, 0, 0]
                scene["instances"].append(other)
                frame = post(
                    "editor/frame",
                    {
                        "frameSeq": 1,
                        "scene": scene,
                        "view": "orbit",
                        "azimuth": 45,
                        "elevation": 30,
                    },
                )
                assert frame["approximate"] is True and frame["originalTriangles"] == 2_279_698
                assert 0 < frame["renderedTriangles"] <= 1_000_000 and frame[
                    "imageBase64"
                ].startswith("iVBOR")
                # A dense display image cannot be used for geometric picking or measurement.
                for points in ([[0.5, 0.5]], [[0.45, 0.5], [0.55, 0.5]]):
                    precise = client.post(
                        "/api/workbench/v1/editor/frame",
                        headers=one,
                        json={
                            "frameSeq": 2,
                            "scene": scene,
                            "view": frame["view"],
                            "azimuth": frame["azimuth"],
                            "elevation": frame["elevation"],
                            "spanMm": frame["spanMm"],
                            "centerMm": frame["centerMm"],
                            "points": points,
                        },
                    )
                    assert precise.status_code == 200 and precise.json()["code"] == 422, (
                        precise.text[:300]
                    )
                    assert "exact" in precise.json()["message"].lower()
                assembly = post(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "name": "DenseAssembly",
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )
                detail = post("asset/detail", {"assetId": assembly["id"]})
                assert (
                    detail["approximate"] is True and detail["originalTriangles"] == 2_279_698
                )
                with psycopg.connect(dsn) as conn:
                    manifest, dependencies, extras = conn.execute(
                        "SELECT file_manifest,assembly_dependencies,extra_files FROM workbench.assets WHERE id=%s",
                        (assembly["id"],),
                    ).fetchone()
                assert (
                    manifest["model"]["contentType"] == "application/json"
                    and len(manifest) == 7
                )
                assert {d["sha256"] for d in dependencies} == {
                    dense_source_sha,
                    hashlib.sha256(regular_raw).hexdigest(),
                }
                assert not any(x.get("role") == "merged_glb" for x in extras)
                for view in ("front", "back", "left", "right", "top", "bottom"):
                    png = client.post(
                        "/api/workbench/v1/asset/preview",
                        headers=one,
                        json={
                            "assetId": assembly["id"],
                            "expectedRevision": assembly["revision"],
                            "view": view,
                        },
                    )
                    assert png.status_code == 200 and png.content.startswith(b"\x89PNG")
                # Existing assemblies continue working after both source IDs are soft-deleted.
                for asset in (calibrated, second):
                    post(
                        "asset/delete",
                        {
                            "assetId": asset["id"],
                            "expectedRevision": asset["revision"],
                            "requestId": str(uuid4()),
                        },
                    )
                reopened = post("editor/open", {"assetId": assembly["id"]})
                assert all(x.get("pin") for x in reopened["scene"]["instances"])
                frame2 = post(
                    "editor/frame", {"frameSeq": 3, "scene": reopened["scene"], "view": "front"}
                )
                assert frame2["approximate"] and frame2["originalTriangles"] == 2_279_698
                # An exact point on an isolated source <=1M is accepted; a miss
                # returns hit=null rather than a false proxy-space pick.
                subset = {"schemaVersion": 1, "instances": [reopened["scene"]["instances"][1]]}
                subset_frame = post(
                    "editor/frame", {"frameSeq": 4, "scene": subset, "view": "front"}
                )
                assert not subset_frame["approximate"]
                pick = post(
                    "editor/frame",
                    {
                        "frameSeq": 5,
                        "scene": subset,
                        "view": subset_frame["view"],
                        "spanMm": subset_frame["spanMm"],
                        "centerMm": subset_frame["centerMm"],
                        "points": [[0.5, 0.5]],
                    },
                )
                assert "hit" in pick and "approximate" not in pick
                reopened["scene"]["instances"][1]["positionMm"] = [1700, 0, 0]
                replaced = post(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "id": assembly["id"],
                        "expectedRevision": assembly["revision"],
                        "requestId": str(uuid4()),
                        "scene": reopened["scene"],
                    },
                )
                assert (
                    replaced["id"] == assembly["id"]
                    and replaced["revision"] == assembly["revision"] + 1
                )
                assert post("asset/detail", {"assetId": assembly["id"]})["approximate"] is True
                assert post("job/list", {"page": 1, "pageSize": 9})["total"] == 0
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
