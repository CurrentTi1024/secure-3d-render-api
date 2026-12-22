"""Actual loopback PG + MinIO + VTK integration for composed V2.3 HTTP routes.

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

from workshop_api.db import V23Database
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.v23_app import create_v23_app, identity_dependency
from workshop_api.v23_bootstrap import SyncClientResource
from workshop_api.v23_generation import GenerationV23Service
from workshop_api.v23_generation_routes import generation_v23_router
from workshop_api.v23_platform.editor import create_editor_router
from workshop_api.v23_platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.v23_platform.metadata import create_metadata_router
from workshop_api.v23_storage import S3Limits, V23ObjectStore, sdk_client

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
                    "INSERT INTO workshop.team_workspaces"
                    "(id,official_team_id,team_name,member_nt,roster_revision)"
                    "VALUES(%s,'TEAM1','one',ARRAY['one'],1),"
                    "(%s,'TEAM2','two',ARRAY['two'],1)",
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
                    return OfficialClaims("one", False, ("TEAM1",), "TEAM1")
                if token == "two-test-token":
                    return OfficialClaims("two", False, ("TEAM2",), "TEAM2")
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
                    result = client.post("/api/v1/" + path, json=body, headers=auth)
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
                    "/api/v1/asset/import",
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
                        "/api/v1/asset/preview",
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
                    "/api/v1/asset/detail",
                    headers=two,
                    json={"assetId": asset, "source": "workspace"},
                )
                assert wrong.status_code == 200 and wrong.json()["code"] in (403, 404)
                opened = post("editor/open", {"assetId": asset})
                scene = opened["scene"]
                assert len(scene["instances"]) == 1
                frame = post("editor/frame", {"frameSeq": 1, "scene": scene, "view": "front"})
                assert frame["frameSeq"] == 1 and frame["imageBase64"].startswith("iVBOR")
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
                    "/api/v1/asset/preview",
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
                    "/api/v1/job/text-create",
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
