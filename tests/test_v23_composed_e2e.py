"""Actual loopback PG + MinIO + VTK integration for composed V2.3 HTTP routes.

Official identity and generation provider are deliberately NOT real integrations.
This test creates unique disposable DB/bucket and refuses non-loopback destinations.
"""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from psycopg import sql
from sqlalchemy.engine import make_url

from workshop_api.db import V23Database
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.v23_app import create_v23_app, identity_dependency
from workshop_api.v23_bootstrap import SyncClientResource
from workshop_api.v23_generation import GenerationV23Service
from workshop_api.v23_generation_routes import generation_v23_router
from workshop_api.v23_platform.editor import create_editor_router
from workshop_api.v23_platform.garbage import collect_expired_cut_intents
from workshop_api.v23_platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.v23_platform.metadata import create_metadata_router
from workshop_api.v23_platform.surface_cut import create_surface_cut_router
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
                    "VALUES(%s,'TEAM1','one',ARRAY['one','peer'],1),"
                    "(%s,'TEAM2','two',ARRAY['two'],1)",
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
                    return OfficialClaims("one", False, ("TEAM1",), "TEAM1")
                if token == "peer-test-token":
                    return OfficialClaims("peer", False, ("TEAM1",), "TEAM1")
                if token == "two-test-token":
                    return OfficialClaims("two", False, ("TEAM2",), "TEAM2")
                return None

            identity = OfficialIdentityAdapter(db, verifier)
            # No actual text provider: do not accept new work when worker is unavailable.
            generation = GenerationV23Service(db, store, text_enabled=False)
            cut_enabled = os.getenv("WORKSHOP_GLBCUT_E2E") == "1"
            app = create_v23_app(
                db,
                origin="http://127.0.0.1",
                identity=identity,
                routers=[
                    generation_v23_router(generation, identity_dependency(identity)),
                    create_metadata_router(
                        db, identity, store, surface_cut_enabled=cut_enabled
                    ),
                    create_editor_router(db, identity, store, renderer),
                    create_surface_cut_router(
                        db, identity, store, renderer, enabled=cut_enabled
                    ),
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
                                "/api/v1/editor/frame", headers=one,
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
                            "FROM workshop.assets WHERE id=%s", (asset,),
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
                if cut_enabled:
                    cut_real_io(
                        client,
                        dsn,
                        bucket,
                        s3admin,
                        asset,
                        save["revision"],
                        assembly,
                        db,
                        renderer,
                    )
                else:
                    assert post("access/context", {})["features"]["surfaceCut"] is False
                    assert post(
                        "editor/surface-cut-capability",
                        {"assetId": asset, "expectedRevision": save["revision"]},
                    ) == {"enabled": False}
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


def cut_real_io(client, dsn, bucket, s3admin, asset, revision, assembly, db, renderer):
    """Opt-in feature branch contract against the actual Render HTTP worker."""

    def post(action, body, actor="one", code=0):
        res = client.post(
            "/api/v1/" + action,
            json=body,
            headers={"Authorization": "Bearer " + actor + "-test-token"},
        )
        assert res.status_code == 200, (action, res.status_code, res.text[:300])
        envelope = res.json()
        assert envelope["code"] == code, (action, envelope["code"], envelope["message"])
        assert res.headers["cache-control"] == "private, no-store"
        return envelope["data"]

    target = {"assetId": asset, "expectedRevision": revision}
    assert post("access/context", {})["features"]["surfaceCut"] is True
    info = post("editor/surface-cut-capability", target)
    assert info["enabled"], info
    lo, hi = info["boundsMinM"], info["boundsMaxM"]
    # Authored bounding box is authoritative; open a central window on +Z without changing outer extents.
    box_min = [
        (lo[0] + hi[0]) / 2 - (hi[0] - lo[0]) / 8,
        (lo[1] + hi[1]) / 2 - (hi[1] - lo[1]) / 8,
        hi[2] - (hi[2] - lo[2]) / 8,
    ]
    box_max = [
        (lo[0] + hi[0]) / 2 + (hi[0] - lo[0]) / 8,
        (lo[1] + hi[1]) / 2 + (hi[1] - lo[1]) / 8,
        hi[2] + 0.005,
    ]
    cut = {**target, "cutterMinM": box_min, "cutterMaxM": box_max, "view": "front"}
    post("editor/surface-cut-capability", target, "two", 404)
    assert post(
        "editor/surface-cut-capability",
        {"assetId": assembly["id"], "expectedRevision": assembly["revision"]},
    ) == {"enabled": False}
    post("editor/surface-cut-preview", {**cut, "cutterMinM": [True, 0, 0]}, code=422)
    post(
        "editor/surface-cut-preview",
        {**cut, "cutterMinM": [1, 1, 1], "cutterMaxM": [2, 2, 2]},
        code=422,
    )
    first = post("editor/surface-cut-preview", cut)
    assert set(first) == {
        "previewId",
        "assetId",
        "revision",
        "sourceFaces",
        "resultFaces",
        "view",
        "previewPng",
        "sourcePreviewPng",
        "expiresAt",
        "anchorCompensationM",
    }
    assert first["previewPng"].startswith("iVBOR")
    cancel = {**target, "previewId": first["previewId"]}
    post("editor/surface-cut-cancel", cancel, "peer")
    attempt = {**cancel, "requestId": str(uuid4())}
    post("editor/surface-cut-apply", attempt, "peer", 409)
    post("editor/surface-cut-apply", attempt, "two", 404)
    post("editor/surface-cut-cancel", cancel)
    post("editor/surface-cut-cancel", cancel)
    post("editor/surface-cut-apply", attempt, code=409)
    expired = post("editor/surface-cut-preview", cut)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """UPDATE workshop.surface_cut_intents SET
            created_at=clock_timestamp()-interval '10 minutes',
            expires_at=clock_timestamp()-interval '6 minutes' WHERE id=%s""",
            (expired["previewId"],),
        )
    post(
        "editor/surface-cut-apply",
        {**target, "previewId": expired["previewId"], "requestId": str(uuid4())},
        code=409,
    )
    assert client.portal.call(collect_expired_cut_intents, db) == 1
    rejected = post("editor/surface-cut-preview", cut)
    failed = {**target, "previewId": rejected["previewId"], "requestId": str(uuid4())}
    original_method = renderer.surface_cut

    def failed_derive(action, raw, **opts):
        if action == "surface-cut-derive":
            raise HTTPException(503, "Synthetic pre-commit timeout.")
        return original_method(action, raw, **opts)

    renderer.surface_cut = failed_derive
    try:
        res = client.post(
            "/api/v1/editor/surface-cut-apply",
            json=failed,
            headers={"Authorization": "Bearer one-test-token"},
        )
        assert res.status_code == 503
    finally:
        renderer.surface_cut = original_method
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT revision FROM workshop.assets WHERE id=%s", (asset,)
        ).fetchone() == (revision,)
        assert conn.execute(
            "SELECT state FROM workshop.asset_write_ops WHERE asset_id=%s AND request_id=%s",
            (asset, failed["requestId"]),
        ).fetchone() == ("failed",)
    post("editor/surface-cut-apply", failed, code=409)
    superseded = post("editor/surface-cut-preview", cut)
    with psycopg.connect(dsn) as conn:
        front_digest = conn.execute(
            "SELECT derived_sha FROM workshop.surface_cut_intents WHERE id=%s",
            (superseded["previewId"],),
        ).fetchone()[0]
    final = post("editor/surface-cut-preview", {**cut, "view": "iso"})
    assert final["view"] == "iso" and final["previewPng"] != superseded["previewPng"]
    with Image.open(
        io.BytesIO(base64.b64decode(final["sourcePreviewPng"], validate=True))
    ) as before:
        with Image.open(
            io.BytesIO(base64.b64decode(final["previewPng"], validate=True))
        ) as after:
            diff = ImageChops.difference(before.convert("RGB"), after.convert("RGB"))
            assert before.size == after.size == (1000, 700) and diff.getbbox() is not None
    with psycopg.connect(dsn) as conn:
        assert (
            conn.execute(
                "SELECT derived_sha FROM workshop.surface_cut_intents WHERE id=%s",
                (final["previewId"],),
            ).fetchone()[0]
            == front_digest
        )
    post(
        "editor/surface-cut-apply",
        {**target, "previewId": superseded["previewId"], "requestId": str(uuid4())},
        code=409,
    )
    request = {**target, "previewId": final["previewId"], "requestId": str(uuid4())}
    with psycopg.connect(dsn) as conn:
        old = conn.execute(
            "SELECT model_key,file_manifest FROM workshop.assets WHERE id=%s", (asset,)
        ).fetchone()
        old_sha = old[1]["model"]["sha256"]

    def concurrent_apply():
        response = client.post(
            "/api/v1/editor/surface-cut-apply",
            json=request,
            headers={"Authorization": "Bearer one-test-token"},
        )
        assert response.status_code == 200
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_apply = pool.submit(concurrent_apply)
        second_apply = pool.submit(concurrent_apply)
        receipts = [first_apply.result(), second_apply.result()]
    assert any(r["code"] == 0 for r in receipts) and all(
        r["code"] in (0, 409) for r in receipts
    ), receipts
    applied = next(r["data"] for r in receipts if r["code"] == 0)
    assert applied == {"id": asset, "revision": revision + 1}
    assert post("editor/surface-cut-apply", request) == applied
    post("editor/surface-cut-apply", {**request, "previewId": str(uuid4())}, code=409)
    post("editor/surface-cut-apply", {**request, "requestId": str(uuid4())}, code=409)
    with psycopg.connect(dsn) as conn:
        new = conn.execute(
            "SELECT model_key,file_manifest,revision FROM workshop.assets WHERE id=%s", (asset,)
        ).fetchone()
        assert (
            new[2] == revision + 1 and new[0] != old[0] and new[1]["model"]["sha256"] != old_sha
        )
        assert conn.execute(
            "SELECT state FROM workshop.asset_write_ops WHERE asset_id=%s AND request_id=%s",
            (asset, request["requestId"]),
        ).fetchone() == ("done",)
        assert conn.execute(
            "SELECT count(*) FROM workshop.surface_cut_intents WHERE asset_id=%s", (asset,)
        ).fetchone() == (0,)
    assert (
        hashlib.sha256(s3admin.get_object(Bucket=bucket, Key=old[0])["Body"].read()).hexdigest()
        == old_sha
    )
    assert (
        hashlib.sha256(s3admin.get_object(Bucket=bucket, Key=new[0])["Body"].read()).hexdigest()
        == new[1]["model"]["sha256"]
    )
    opened = post("editor/open", {"assetId": asset})
    assert opened["asset"]["revision"] == revision + 1
    after = post("editor/open", {"assetId": assembly["id"]})
    assert all(i["assetRevision"] == revision for i in after["scene"]["instances"])
    assert post("editor/frame", {"frameSeq": 5, "scene": after["scene"], "view": "front"})[
        "imageBase64"
    ].startswith("iVBOR")
    post("editor/surface-cut-capability", target, code=409)
