"""Disposable real-service exact display and final publish regression."""

import base64
import hashlib
import io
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
from PIL import Image
from psycopg import sql
from psycopg.rows import dict_row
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


class MalformedFrameWire(httpx.HTTPTransport):
    """A single controlled mutation of an otherwise real Render response."""

    armed = False
    observed = 0

    def handle_request(self, request):
        response = super().handle_request(request)
        if not self.armed or not request.url.path.endswith("/frame"):
            return response
        self.armed = False
        try:
            assert response.status_code == 200
            response.read()
            payload = response.json()
            assert payload["code"] == 0
            del payload["data"]["span"]
            self.observed += 1
            return httpx.Response(200, json=payload)
        finally:
            response.close()


@pytest.mark.skipif(
    not all(os.getenv(k) for k in NEEDED),
    reason="Explicit disposable PG, S3, Render test environment required.",
)
def test_stage3_exact_display_final_cas_and_rollback(monkeypatch):
    trimesh = pytest.importorskip("trimesh")
    seven_views = True
    url = make_url(os.environ["WORKSHOP_V23_TEST_DSN"])
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert url.host in ("127.0.0.1", "::1")
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    dbname = "test_v24_stage3_" + uuid4().hex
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
            wire = MalformedFrameWire(trust_env=False)
            render_http = httpx.Client(timeout=45, trust_env=False, transport=wire)
            renderer = PostRenderClient(
                render_http,
                origin=render_url,
                token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                canonical=True,
                strict=True,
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
                    create_editor_router(
                        db, identity, store, renderer, seven_views=seven_views
                    ),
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

                def api_failure(path, body, codes=(422,), auth=one):
                    result = client.post("/api/workbench/v1/" + path, json=body, headers=auth)
                    assert result.status_code == (502 if codes == (502,) else 200), (
                        path,
                        result.status_code,
                        result.text[:300],
                    )
                    assert result.json()["code"] in codes, (path, result.json())
                    assert result.json()["data"] is None
                    return result.json()

                def upload(name, filename, raw, content_type, expect=0):
                    request_id = str(uuid4())
                    fields = {
                        "requestId": request_id,
                        "name": name,
                        "kind": "single",
                        "mediaSha256": hashlib.sha256(raw).hexdigest(),
                    }
                    result = client.post(
                        "/api/workbench/v1/asset/import",
                        headers=one,
                        data=fields,
                        files={"file": (filename, raw, content_type)},
                    )
                    assert result.status_code == 200, (
                        name,
                        result.status_code,
                        result.text[:300],
                    )
                    envelope = result.json()
                    assert envelope["code"] == expect, (name, envelope)
                    if expect:
                        assert envelope["data"] is None
                    return envelope["data"]

                def stored(ident):
                    with psycopg.connect(dsn, row_factory=dict_row) as conn:
                        row = conn.execute(
                            """SELECT id,state,format,revision,model_key,file_manifest,
                               extra_files,assembly_dependencies,dimensions,scale_xyz,joint_preset,
                               deleted_at FROM workbench.assets WHERE id=%s""",
                            (ident,),
                        ).fetchone()
                    assert row is not None and row["state"] == "saved"
                    return row

                def s3_bytes(desc):
                    stream = s3admin.get_object(Bucket=bucket, Key=desc["key"])["Body"]
                    try:
                        raw = stream.read()
                    finally:
                        stream.close()
                    assert len(raw) == desc["bytes"]
                    assert hashlib.sha256(raw).hexdigest() == desc["sha256"]
                    return raw

                def png_ok(raw, size):
                    with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
                        image.load()
                        assert image.size == size and image.n_frames == 1
                        assert (
                            image.mode == "RGBA" and image.getchannel("A").getextrema()[1] > 0
                        )

                def all_previews(ident, revision):
                    pictures = {}
                    for view in ("front", "back", "left", "right", "top", "bottom") + (
                        ("iso",) if seven_views else ()
                    ):
                        r = client.post(
                            "/api/workbench/v1/asset/preview",
                            headers=one,
                            json={
                                "assetId": ident,
                                "source": "workspace",
                                "expectedRevision": revision,
                                "view": view,
                            },
                        )
                        assert r.status_code == 200, (view, r.status_code)
                        png_ok(r.content, (512, 360))
                        assert r.headers["content-type"].startswith("image/png")
                        pictures[view] = r.content
                    return pictures

                raw = trimesh.creation.box(extents=[0.20, 0.10, 0.08]).export(file_type="glb")
                model = upload("Exact box", "box.glb", raw, "model/gltf-binary")
                aid = model["id"]
                opened = post("editor/open", {"assetId": aid})
                before = stored(aid)
                scene = opened["scene"]
                frame = post(
                    "editor/frame",
                    {
                        "scene": scene,
                        "view": "front",
                        "frameSeq": 1,
                        "exactDisplay": True,
                    },
                )
                png_ok(base64.b64decode(frame["imageBase64"], validate=True), (1000, 700))
                assert frame["originalTriangles"] == frame["renderedTriangles"] == 12
                assert frame["approximate"] is False
                wire.armed = True
                api_failure(
                    "editor/frame",
                    {"scene": scene, "view": "front", "frameSeq": 100, "exactDisplay": True},
                    (502,),
                )
                assert wire.observed == 1
                pick = {
                    "scene": scene,
                    "view": frame["view"],
                    "frameSeq": 2,
                    "spanMm": frame["spanMm"],
                    "centerMm": frame["centerMm"],
                }
                hit = post("editor/frame", {**pick, "points": [[0.5, 0.5]]})
                assert hit["hit"]["instanceId"] == scene["instances"][0]["id"]
                assert post("editor/frame", {**pick, "points": [[0, 0]]})["hit"] is None
                api_failure("editor/frame", {**pick, "spanMm": 0, "points": [[0.5, 0.5]]})
                api_failure("editor/frame", {**pick, "draftId": str(uuid4())})
                measured = post(
                    "editor/frame", {**pick, "points": [[0.49, 0.50], [0.51, 0.50]]}
                )
                assert measured["distanceMm"] == pytest.approx(
                    frame["spanMm"] * 20 / 700, abs=0.5
                )
                all_previews(aid, model["revision"])
                # Source revision changes after preparation but before final locked CAS.
                from workshop_api.platform import editor as editor_module

                lock = editor_module.lock_names
                fired = False

                async def change_source_then_lock(session, workspace):
                    nonlocal fired
                    if not fired:
                        fired = True
                        with psycopg.connect(dsn) as conn:
                            conn.execute("SET LOCAL lock_timeout = '2s'")
                            conn.execute(
                                "UPDATE workbench.assets SET revision=revision+1 WHERE id=%s",
                                (aid,),
                            )
                    return await lock(session, workspace)

                save_body = {
                    "kind": "assembly",
                    "name": "Race test",
                    "requestId": str(uuid4()),
                    "scene": scene,
                }
                with monkeypatch.context() as patch:
                    patch.setattr(editor_module, "lock_names", change_source_then_lock)
                    api_failure("editor/save", save_body, (409,))
                assert fired
                fresh_source = stored(aid)
                assert fresh_source["revision"] == before["revision"] + 1
                assert fresh_source["file_manifest"] == before["file_manifest"]
                assert s3_bytes(before["file_manifest"]["model"]) == raw
                with psycopg.connect(dsn) as conn:
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM workbench.assets WHERE kind='assembly' AND state='saved'"
                        ).fetchone()[0]
                        == 0
                    )
                fresh = post("editor/open", {"assetId": aid})["scene"]
                body = {**save_body, "requestId": str(uuid4()), "scene": fresh}
                saved = post("editor/save", body)
                assert post("editor/save", body) == saved
                api_failure("editor/open", {"assetId": saved["id"]}, (403, 404), auth=two)
                current = stored(saved["id"])
                assert len(current["assembly_dependencies"]) == 1
                assert s3_bytes(current["assembly_dependencies"][0]) == raw
                pinned = post("editor/open", {"assetId": saved["id"]})["scene"]
                post(
                    "asset/delete",
                    {
                        "assetId": aid,
                        "expectedRevision": fresh_source["revision"],
                        "requestId": str(uuid4()),
                    },
                )
                api_failure("asset/detail", {"assetId": aid, "source": "workspace"}, (404,))
                post(
                    "editor/frame",
                    {"scene": pinned, "view": "front", "frameSeq": 11, "exactDisplay": True},
                )
                # Independent rollback process must still read seven views, never replace
                # a seven-view manifest with six or produce a fake isometric image.
                db6 = V23Database(dsn, allow_local_plaintext=True)
                store6 = V23ObjectStore.configure(**s3config, bucket=bucket)
                http6 = httpx.Client(timeout=45, trust_env=False)
                renderer6 = PostRenderClient(
                    http6,
                    origin=render_url,
                    token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                    canonical=True,
                    strict=False,
                )
                identity6 = OfficialIdentityAdapter(db6, verifier)
                app6 = create_v23_app(
                    db6,
                    origin="http://127.0.0.1",
                    identity=identity6,
                    routers=[
                        create_metadata_router(db6, identity6, store6),
                        create_editor_router(
                            db6, identity6, store6, renderer6, seven_views=False
                        ),
                    ],
                    resources=(store6, SyncClientResource(http6)),
                )
                with TestClient(app6) as old:
                    iso = old.post(
                        "/api/workbench/v1/asset/preview",
                        headers=one,
                        json={
                            "assetId": saved["id"],
                            "source": "workspace",
                            "expectedRevision": saved["revision"],
                            "view": "iso",
                        },
                    )
                    png_ok(iso.content, (512, 360))
                    compatible = old.post(
                        "/api/workbench/v1/editor/frame",
                        headers=one,
                        json={
                            "scene": pinned,
                            "view": "front",
                            "frameSeq": 17,
                            "exactDisplay": True,
                        },
                    )
                    assert compatible.status_code == 200 and compatible.json()["code"] == 0
                    assert compatible.json()["data"]["approximate"] is False

                    same = old.post("/api/workbench/v1/editor/save", headers=one, json=body)
                    assert same.json()["data"] == saved
                    rejected = old.post(
                        "/api/workbench/v1/editor/save",
                        headers=one,
                        json={
                            "kind": "assembly",
                            "id": saved["id"],
                            "expectedRevision": saved["revision"],
                            "requestId": str(uuid4()),
                            "scene": pinned,
                        },
                    )
                    assert rejected.json()["code"] == 409, rejected.json()
                assert stored(saved["id"])["file_manifest"] == current["file_manifest"]
                # Successive overwrite and historical receipt must not resurrect old manifest.
                pinned["instances"][0]["positionMm"][0] += 25
                replacement = {
                    "kind": "assembly",
                    "id": saved["id"],
                    "expectedRevision": saved["revision"],
                    "requestId": str(uuid4()),
                    "scene": pinned,
                }
                overwrite = post("editor/save", replacement)
                assert overwrite["revision"] == saved["revision"] + 1
                assert post("editor/save", body) == saved
                after = stored(saved["id"])
                assert after["revision"] == overwrite["revision"]
                assert after["file_manifest"] != current["file_manifest"]
                incoming = post("editor/open", {"assetId": saved["id"]})["scene"]
                incoming["instances"][0]["positionMm"][0] += 20
                calls = 0

                async def change_target_then_lock(session, workspace):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        with psycopg.connect(dsn) as conn:
                            conn.execute("SET LOCAL lock_timeout = '2s'")
                            conn.execute(
                                "UPDATE workbench.assets SET revision=revision+1 WHERE id=%s",
                                (saved["id"],),
                            )
                    return await lock(session, workspace)

                with monkeypatch.context() as patch:
                    patch.setattr(editor_module, "lock_names", change_target_then_lock)
                    api_failure(
                        "editor/save",
                        {
                            **replacement,
                            "expectedRevision": overwrite["revision"],
                            "requestId": str(uuid4()),
                            "scene": incoming,
                        },
                        (409,),
                    )
                assert calls == 2
                target = stored(saved["id"])
                assert target["revision"] == after["revision"] + 1
                assert target["file_manifest"] == after["file_manifest"]
                assert s3_bytes(target["assembly_dependencies"][0]) == raw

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
