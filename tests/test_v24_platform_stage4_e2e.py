"""Stage4 acceptance with disposable actual PG/MinIO/Render, synthetic official identity only."""

import asyncio
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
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
from test_v24_render_stage3_e2e import NEEDED, ROOT

from workshop_api.app import create_v23_app
from workshop_api.bootstrap import SyncClientResource
from workshop_api.db import V23Database
from workshop_api.object_store import S3Limits, V23ObjectStore, sdk_client
from workshop_api.platform import metadata
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.render_client_v1 import PostRenderClient


@pytest.mark.skipif(
    not all(os.getenv(k) for k in NEEDED), reason="Disposable real services required"
)
def test_stage4_platform_security_and_publish(monkeypatch):
    trimesh = pytest.importorskip("trimesh")
    url = make_url(os.environ["WORKSHOP_V23_TEST_DSN"])
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert url.host in ("127.0.0.1", "::1")
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    dbname = "test_v24_stage4_" + uuid4().hex
    bucket = "workshop-v24-test-" + uuid4().hex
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
    with psycopg.connect(admin_dsn, autocommit=True) as pg_admin:
        pg_admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
        made_bucket = False
        try:
            migration = subprocess.run(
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
            assert migration.returncode == 0, migration.stdout + migration.stderr
            ws = uuid4()
            with psycopg.connect(dsn) as conn:
                conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('stock-admin',1,'fixture')")
                conn.execute(
                    "INSERT INTO workbench.team_workspaces "
                    "(update_nt,id,official_team_id,team_name,members) "
                    "VALUES('fixture',%s,'STAGE4','stage4',jsonb_build_array(jsonb_build_object('nt','member','username',NULL)))",
                    (ws,),
                )
            s3admin.create_bucket(Bucket=bucket)
            made_bucket = True
            entered, release = threading.Event(), threading.Event()

            async def verify(token):
                if token == "member":
                    return OfficialClaims('member', "fixture:" + 'member')
                if token in {"admin", "admin-delayed"}:
                    if token == "admin-delayed":
                        entered.set()
                        if not await asyncio.to_thread(release.wait, 4):
                            raise TimeoutError("test competing admin verification barrier")
                    return OfficialClaims('stock-admin', "fixture:" + 'stock-admin')
                if token == "race-delayed":
                    entered.set()
                    if not await asyncio.to_thread(release.wait, 4):
                        raise TimeoutError("test race barrier")
                if token in {"race-delayed", "race-positive", "race-negative"}:
                    return OfficialClaims('race-admin', "fixture:" + 'race-admin')
                return None

            def app():
                db = V23Database(dsn, allow_local_plaintext=True)
                store = V23ObjectStore.configure(**s3config, bucket=bucket)
                client = httpx.Client(timeout=45, trust_env=False)
                render = PostRenderClient(
                    client,
                    origin=render_url,
                    token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                    canonical=True,
                    strict=True,
                    hard_deadline=True,
                )
                identity = OfficialIdentityAdapter(db, verify)
                return create_v23_app(
                    db,
                    origin="http://127.0.0.1",
                    identity=identity,
                    routers=[
                        create_metadata_router(db, identity, store),
                        create_editor_router(db, identity, store, render, seven_views=True),
                    ],
                    resources=(store, SyncClientResource(client)),
                )

            def headers(token="member", explicit=False):
                result = {"Authorization": "Bearer " + token}
                if explicit:
                    result["X-Workspace-Id"] = str(ws)
                return result

            def request(client, path, body, token="member", explicit=False):
                return client.post(
                    "/api/workbench/v1/" + path, json=body, headers=headers(token, explicit)
                )

            def call(client, path, body, token="member", expected=0, explicit=False):
                response = request(client, path, body, token, explicit)
                assert response.status_code in (200, 401, 502, 503), (
                    path,
                    response.status_code,
                    response.text[:300],
                )
                envelope = response.json()
                acceptable = (expected,) if isinstance(expected, int) else expected
                assert envelope["code"] in acceptable, (path, envelope)
                if envelope["code"]:
                    assert envelope["data"] is None
                return envelope["data"]

            with ExitStack() as stack:
                a = stack.enter_context(TestClient(app()))
                b = stack.enter_context(TestClient(app()))
                pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
                assert call(a, "access/context", {})["activeWorkspaceId"] == str(ws)
                # Separate DB pools and application replicas, controlled verifier responses.
                old = pool.submit(request, a, "runtime/query", {}, "race-delayed")
                try:
                    assert entered.wait(3)
                    call(b, "runtime/query", {}, "race-negative", 403)
                    # Later verified negative with no previous grant is durable.
                finally:
                    release.set()
                assert old.result(timeout=6).json()["code"] == 403
                # Old positive can never borrow a newer grant after revoke + regrant.
                with psycopg.connect(dsn) as conn:
                    conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('race-admin',1,'fixture')")
                call(b, "runtime/query", {}, "race-positive")
                entered.clear()
                release.clear()
                old = pool.submit(request, a, "runtime/query", {}, "race-delayed")
                try:
                    assert entered.wait(3)
                    with psycopg.connect(dsn) as conn:
                        conn.execute("DELETE FROM workbench.user_roles WHERE nt='race-admin'")
                    call(b, "runtime/query", {}, "race-negative", 403)
                    with psycopg.connect(dsn) as conn:
                        conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('race-admin',1,'fixture')")
                    call(b, "runtime/query", {}, "race-positive")
                finally:
                    release.set()
                assert old.result(timeout=6).json()["code"] == 0
                # Also block an already minted Principal at the route's final guard.
                entered.clear()
                release.clear()
                real_guard = metadata.recheck_admin
                intercepted = False

                async def delayed_guard(session, p):
                    nonlocal intercepted
                    if p.nt == "race-admin" and not intercepted:
                        intercepted = True
                        entered.set()
                        if not await asyncio.to_thread(release.wait, 4):
                            raise TimeoutError("test route guard barrier")
                    return await real_guard(session, p)

                with monkeypatch.context() as patch:
                    patch.setattr(metadata, "recheck_admin", delayed_guard)
                    old = pool.submit(request, a, "runtime/query", {}, "race-positive")
                    try:
                        assert entered.wait(3)
                        with psycopg.connect(dsn) as conn:
                            conn.execute("DELETE FROM workbench.user_roles WHERE nt='race-admin'")
                        call(b, "access/context", {}, "race-negative")
                        with psycopg.connect(dsn) as conn:
                            conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('race-admin',1,'fixture')")
                        assert (
                            call(b, "access/context", {}, "race-positive")["libraryAdmin"]
                            is True
                        )
                    finally:
                        release.set()
                    assert old.result(timeout=6).json()["code"] == 403

                def config(group, key):
                    return call(
                        a,
                        "config/upsert",
                        {
                            "group": group,
                            "key": key,
                            "displayName": key.title(),
                            "value": {},
                            "requestId": str(uuid4()),
                        },
                        "admin",
                    )

                vendor = config("vendor", "stage4vendor")
                category = config("category", "stage4category")
                # Simulate legacy private config content in DB; public projection must not leak.
                sentinel = "SYNTHETIC_SECRET_NEVER_RETURNED"
                with psycopg.connect(dsn) as conn:
                    conn.execute(
                        "UPDATE workbench.common_configs SET value_json=value_json || "
                        "jsonb_build_object('internalToken',CAST(%s AS text)) WHERE id=%s",
                        (sentinel, vendor["id"]),
                    )
                config_public = call(
                    a, "config/query", {"group": "vendor", "keyword": "stage4vendor"}
                )
                assert config_public["total"] == 1
                assert config_public["items"][0]["value"] == {
                    "displayName": vendor["displayName"]
                }
                assert sentinel not in str(config_public)
                call(a, "config/query", {"group": "internal"}, expected=403)
                call(a, "config/query", {"includeInactive": True}, expected=403)
                raw = trimesh.creation.box(extents=[0.2, 0.1, 0.08]).export(file_type="glb")
                fields = {
                    "name": "Stage4 stock",
                    "vendorId": vendor["id"],
                    "categoryId": category["id"],
                    "requestId": str(uuid4()),
                    "mediaSha256": hashlib.sha256(raw).hexdigest(),
                }

                def upload(form, token="admin", files=None):
                    return a.post(
                        "/api/workbench/v1/library/upload",
                        headers=headers(token),
                        data=form,
                        files=files or {"file": ("box.glb", raw, "model/gltf-binary")},
                    )

                assert upload(fields, "member").json()["code"] == 403
                assert (
                    upload(
                        {**fields, "requestId": str(uuid4()), "mediaSha256": "0" * 64}
                    ).json()["code"]
                    == 422
                )
                assert (
                    upload({**fields, "requestId": str(uuid4()), "unexpected": "field"}).json()[
                        "code"
                    ]
                    == 400
                )
                duplicate = [
                    ("file", ("box.glb", raw, "model/gltf-binary")),
                    ("file", ("dup.glb", raw, "model/gltf-binary")),
                ]
                assert (
                    upload({**fields, "requestId": str(uuid4())}, files=duplicate).json()[
                        "code"
                    ]
                    == 400
                )
                result = upload(fields).json()
                assert result["code"] == 0, result
                draft = result["data"]
                ident = draft["id"]
                rev = draft["revision"]
                assert draft["status"] == "unlisted" and draft["ready"]
                assert upload(fields).json()["data"] == draft
                address = {"assetId": ident, "source": "library"}
                listing = {
                    "scope": "library",
                    "categoryId": category["id"],
                    "keyword": "Stage4 stock",
                }
                for token in ("member", "admin"):
                    visible = call(a, "asset/list", listing, token)
                    assert visible["total"] == 0 and visible["vendorFacets"] == []
                    call(a, "asset/detail", address, token, 404)
                    call(
                        a,
                        "asset/preview",
                        {**address, "expectedRevision": rev, "view": "front"},
                        token,
                        404,
                    )
                call(a, "asset/list", {**listing, "includeUnlisted": True}, expected=403)
                call(a, "asset/detail", {**address, "includeUnlisted": True}, expected=403)
                drafts = call(a, "asset/list", {**listing, "includeUnlisted": True}, "admin")
                assert drafts["total"] == 1 and drafts["items"][0]["id"] == ident
                assert drafts["items"][0]["status"] == "unlisted"
                assert {x["id"] for x in drafts["vendorFacets"]} == {vendor["id"]}
                assert sentinel not in str(drafts)
                assert "robotic_workshop/" not in str(drafts)
                detail = call(a, "asset/detail", {**address, "includeUnlisted": True}, "admin")
                assert detail["id"] == ident and set(detail["availableViews"]) == {
                    "front",
                    "back",
                    "left",
                    "right",
                    "top",
                    "bottom",
                    "iso",
                }
                preview = {
                    **address,
                    "expectedRevision": rev,
                    "view": "iso",
                    "includeUnlisted": True,
                }
                r = request(a, "asset/preview", preview, "admin")
                assert r.status_code == 200 and r.headers["content-type"].startswith(
                    "image/png"
                )
                with Image.open(io.BytesIO(r.content), formats=["PNG"]) as im:
                    im.load()
                    assert im.size == (768, 540) and im.mode == "RGBA"
                call(a, "asset/preview", preview, expected=403)
                scene = {
                    "schemaVersion": 1,
                    "instances": [{"id": "candidate", "assetId": ident, "assetRevision": rev}],
                }
                call(
                    a,
                    "editor/frame",
                    {"scene": scene, "view": "front", "frameSeq": 1},
                    "admin",
                    (403, 404),
                    True,
                )
                call(
                    a,
                    "editor/open",
                    {**address, "includeUnlisted": True},
                    "admin",
                    (403, 422),
                    True,
                )

                def stock():
                    with psycopg.connect(dsn, row_factory=dict_row) as conn:
                        return conn.execute(
                            "SELECT * FROM workbench.robot_library_assets WHERE id=%s", (ident,)
                        ).fetchone()

                before = stock()
                desc = before["file_manifest"]["iso"]
                with s3admin.get_object(Bucket=bucket, Key=desc["key"])["Body"] as stream:
                    png = stream.read()
                assert hashlib.sha256(png).hexdigest() == desc["sha256"]
                # Real bytes corrupted in an isolated bucket; visibility cannot publish.
                s3admin.put_object(
                    Bucket=bucket,
                    Key=desc["key"],
                    Body=b"broken preview",
                    ContentType="image/png",
                )
                publish = {
                    "assetId": ident,
                    "expectedRevision": rev,
                    "requestId": str(uuid4()),
                    "visible": True,
                }
                call(a, "library/visibility", publish, "admin", (422, 502, 503))
                assert stock()["visible"] is False and stock()["revision"] == rev
                s3admin.put_object(
                    Bucket=bucket, Key=desc["key"], Body=png, ContentType="image/png"
                )
                # A missing manifest role is rejected either by the persistent SQL
                # constraint itself or by the API's full manifest verification.
                try:
                    with psycopg.connect(dsn) as conn:
                        conn.execute(
                            "UPDATE workbench.robot_library_assets SET file_manifest=file_manifest-'iso' WHERE id=%s",
                            (ident,),
                        )
                except psycopg.errors.CheckViolation:
                    assert stock()["file_manifest"] == before["file_manifest"]
                else:
                    call(a, "library/visibility", publish, "admin", (422, 502, 503))
                    assert stock()["visible"] is False and stock()["revision"] == rev
                    with psycopg.connect(dsn) as conn:
                        conn.execute(
                            "UPDATE workbench.robot_library_assets SET file_manifest=CAST(%s AS jsonb) WHERE id=%s",
                            (json.dumps(before["file_manifest"]), ident),
                        )
                published = call(a, "library/visibility", publish, "admin")
                assert published["revision"] == rev + 1 and published["visible"]
                assert call(a, "library/visibility", publish, "admin") == published
                visible = call(a, "asset/list", listing)
                assert visible["total"] == 1 and visible["items"][0]["id"] == ident
                scene["instances"][0]["assetRevision"] = published["revision"]
                frame = call(
                    a,
                    "editor/frame",
                    {"scene": scene, "view": "front", "frameSeq": 2, "exactDisplay": True},
                )
                assert frame["renderedTriangles"] == 12 and not frame["approximate"]
                saved = call(
                    a,
                    "editor/save",
                    {
                        "kind": "assembly",
                        "name": "Stock pin",
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )
                # Admin metadata update and soft delete are revision-bound across replicas.
                # The upload/name reservation shares the same normalized-name lock.
                assert upload({**fields, "requestId": str(uuid4()), "name":"Ｓtage4   STOCK"}).json()["code"] == 409
                other = upload({**fields, "requestId":str(uuid4()), "name":"Other stock"}).json()["data"]
                duplicate_edit = {
                    "assetId": other["id"], "expectedRevision":other["revision"], "requestId":str(uuid4()),
                    "name":"Stage4 STOCK", "vendorId":vendor["id"], "categoryId":category["id"],
                    "referenceUrl":None,
                }
                call(a,"library/update",duplicate_edit,expected=403)
                call(a,"library/update",duplicate_edit,"admin",409)
                competing_edits = [
                    {**duplicate_edit, "requestId":str(uuid4()),"name":name}
                    for name in ("Competing left", "Competing right")
                ]
                # Force reverse IdP completion across replicas for two edits by
                # the same already-established grant. The older confirmation
                # must reach revision CAS (409), not spuriously lose Admin (403).
                entered.clear()
                release.clear()
                with ThreadPoolExecutor(max_workers=2) as parallel:
                    older = parallel.submit(request, a, "library/update", competing_edits[0], "admin-delayed")
                    try:
                        assert entered.wait(3)
                        newer = parallel.submit(request, b, "library/update", competing_edits[1], "admin")
                        latest_outcome = newer.result(timeout=10).json()
                    finally:
                        release.set()
                    outcomes = [older.result(timeout=10).json(), latest_outcome]
                assert [x["code"] for x in outcomes] == [409, 0], outcomes
                winner = next(i for i,x in enumerate(outcomes) if x["code"] == 0)
                assert call(b,"library/update",competing_edits[winner],"admin") == outcomes[winner]["data"]
                vendor2 = config("vendor","stage4vendor2")
                category2 = config("category","stage4category2")
                edit = {
                    "assetId":ident, "expectedRevision":published["revision"], "requestId":str(uuid4()),
                    "name":"Stage4 revised", "vendorId":vendor2["id"], "categoryId":category2["id"],
                    "referenceUrl":"https://example.invalid/robot",
                }
                with psycopg.connect(dsn) as conn:
                    conn.execute("UPDATE workbench.team_workspaces SET read_only=true WHERE id=%s", (ws,))
                # Shared catalog maintenance is independent of team freeze.
                call(a,"library/update",edit,expected=403)
                updated = call(a,"library/update",edit,"admin")
                assert updated == call(b,"library/update",edit,"admin")
                assert updated["revision"] == published["revision"]+1
                assert stock()["visible"] and stock()["file_manifest"] == before["file_manifest"]
                assert stock()["model_key"] == before["model_key"]
                assert upload(fields).json()["data"] == draft  # exact original upload replay after metadata move
                call(a,"library/update",{**edit,"requestId":str(uuid4())},"admin",409)
                call(a,"library/update",{**edit,"name":"Different"},"admin",409)
                assert call(a,"asset/list",listing)["total"] == 0
                assert call(a,"asset/list",{"scope":"library","categoryId":category2["id"]})["total"] == 1
                assert call(a,"asset/detail",address)["referenceUrl"] == edit["referenceUrl"]
                def facet_map(items):
                    return {item["id"]:item["count"] for item in items}
                filters = {"scope":"library","categoryId":category2["id"],
                           "vendorIds":[vendor["id"],vendor["id"]]}
                public = call(a,"asset/list",filters)
                assert public["total"] == 0
                assert facet_map(public["categories"])[category2["id"]] == 0
                assert facet_map(public["vendorFacets"]) == {vendor2["id"]:1}
                assert facet_map(public["vendors"])[vendor["id"]] == 0
                private = call(a,"asset/list",{**filters,"includeUnlisted":True},"admin")
                assert private["total"] == 0
                assert facet_map(private["categories"])[category["id"]] == 1
                assert facet_map(private["vendorFacets"]) == {vendor2["id"]:1}
                all_private = call(a,"asset/list",{"scope":"library","includeUnlisted":True},"admin")
                assert all_private["total"] == 2
                assert facet_map(all_private["categories"])[category["id"]] == 1
                assert facet_map(all_private["categories"])[category2["id"]] == 1
                out_of_page = call(a,"asset/list",{"scope":"library","includeUnlisted":True,"page":2},"admin")
                assert not out_of_page["items"] and out_of_page["total"] == 2
                assert out_of_page["vendorFacets"] == all_private["vendorFacets"]
                searched = call(a,"asset/list",{"scope":"library","includeUnlisted":True,"keyword":"STAGE4 REVISED"},"admin")
                assert searched["total"] == 1 and facet_map(searched["vendorFacets"]) == {vendor2["id"]:1}
                excluded = call(a,"asset/list",{"scope":"library","includeUnlisted":True,"excludeAssetId":ident},"admin")
                assert excluded["total"] == 1 and facet_map(excluded["vendorFacets"]) == {vendor["id"]:1}
                call(a,"asset/list",{"scope":"library","includeUnlisted":True},expected=403)

                with psycopg.connect(dsn) as conn:
                    conn.execute("""UPDATE workbench.common_configs SET value_json=jsonb_build_object('readOnly',true)
                                    WHERE config_group='workshop_policy'""")
                # Verified Admin remains writable even while both team/site are frozen.
                global_edit = {**edit, "expectedRevision":updated["revision"], "requestId":str(uuid4())}
                call(a, "library/update", global_edit, expected=403)
                updated = call(a, "library/update", global_edit, "admin")
                delete = {"assetId":ident,"expectedRevision":updated["revision"],"requestId":str(uuid4())}
                with psycopg.connect(dsn) as conn:
                    conn.execute("""UPDATE workbench.common_configs SET value_json=jsonb_build_object('readOnly',false)
                                    WHERE config_group='workshop_policy'""")
                    conn.execute("UPDATE workbench.team_workspaces SET read_only=false WHERE id=%s", (ws,))
                call(a,"library/delete",delete,expected=403)
                call(a,"library/delete",{**delete,"expectedRevision":published["revision"]},"admin",409)
                call(
                    a,
                    "library/visibility",
                    {
                        "assetId": ident,
                        "expectedRevision": updated["revision"],
                        "requestId": str(uuid4()),
                        "visible": False,
                    },
                    "admin",
                )
                call(a, "asset/detail", address, expected=404)
                pinned = call(a, "editor/open", {"assetId": saved["id"]})["scene"]
                reopened = call(
                    a,
                    "editor/frame",
                    {"scene": pinned, "view": "front", "frameSeq": 3, "exactDisplay": True},
                )
                assert reopened["imageBase64"] == frame["imageBase64"]
                assert stock()["file_manifest"] == before["file_manifest"]
                # Delete a published model and prove that even admin draft/detail
                # reads are hidden, while existing assembly pins remain renderable.
                republished = call(a,"library/visibility",{
                    "assetId":ident,"expectedRevision":stock()["revision"],
                    "requestId":str(uuid4()),"visible":True,
                },"admin")
                delete = {**delete, "requestId":str(uuid4()),"expectedRevision":republished["revision"]}
                deleted = call(a,"library/delete",delete,"admin")
                assert deleted == call(b,"library/delete",delete,"admin")
                assert deleted["deleted"] and deleted["revision"] == republished["revision"]+1
                call(a,"library/delete",{**delete,"requestId":str(uuid4())},"admin",404)
                call(a,"asset/detail",{**address,"includeUnlisted":True},"admin",404)
                call(a,"asset/preview",{**address,"includeUnlisted":True,"expectedRevision":deleted["revision"],"view":"iso"},"admin",404)
                assert call(a,"asset/list",{"scope":"library","includeUnlisted":True,"categoryId":category2["id"]},"admin")["total"] == 0
                after_delete = call(a,"asset/list",{"scope":"library","includeUnlisted":True},"admin")
                assert facet_map(after_delete["vendors"])[vendor2["id"]] == 0
                assert facet_map(after_delete["categories"])[category2["id"]] == 0
                assert stock()["deleted_by"] == "stock-admin" and not stock()["visible"]
                assert stock()["deleted_at"] and stock()["file_manifest"] == before["file_manifest"]
                for file in before["file_manifest"].values():
                    assert s3admin.head_object(Bucket=bucket,Key=file["key"])["ContentLength"] == file["bytes"]
                assert upload(fields).json()["code"] == 404
                call(a,"editor/frame",{"scene":scene,"view":"front","frameSeq":4},expected=404)
                reopened_deleted = call(a,"editor/open",{"assetId":saved["id"]})["scene"]
                assert call(a,"editor/frame",{"scene":reopened_deleted,"view":"front","frameSeq":5,"exactDisplay":True})["imageBase64"] == frame["imageBase64"]

                # Real native worker with one compute slot: hold an incomplete
                # authenticated request at native admission, never actual compute.
                # Both API replicas must survive the same genuine precompute busy
                # response without retrying the public save or creating extra assets.
                native_url = urlsplit(render_url)
                native_token = os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"]
                def hold_native():
                    sock = socket.create_connection((native_url.hostname, native_url.port), timeout=3)
                    sock.sendall(
                        ("POST /api/render/v1/frame HTTP/1.1\r\n"
                         f"Host: {native_url.netloc}\r\nX-API-Key: {native_token}\r\n"
                         "Content-Type: multipart/form-data; boundary=hold\r\nContent-Length: 100\r\n\r\n--hold\r\n").encode()
                    )
                    try:
                        with httpx.Client(timeout=3, trust_env=False) as probe:
                            end = time.monotonic() + 3
                            while time.monotonic() < end:
                                r = probe.post(render_url + "/api/render/v1/frame",
                                               headers={"X-API-Key":native_token}, json={})
                                if r.status_code == 503 and r.json().get("message") == "Render worker busy":
                                    return sock
                                time.sleep(0.05)
                        raise AssertionError("The actual native worker was not saturated")
                    except BaseException:
                        sock.close()
                        raise

                def assembly_body(name):
                    return {"kind":"assembly", "name":name, "requestId":str(uuid4()), "scene":pinned}

                # Simultaneous save through two API replicas, separate DB pools.
                first, second = assembly_body("Concurrent one"), assembly_body("Concurrent two")
                with ThreadPoolExecutor(max_workers=5) as parallel:
                    holder = hold_native()
                    try:
                        f1 = parallel.submit(request, a, "editor/save", first)
                        f2 = parallel.submit(request, b, "editor/save", second)
                        time.sleep(0.7)
                        assert not f1.done() and not f2.done()
                    finally:
                        holder.close()
                    receipts = [future.result(timeout=30).json() for future in (f1,f2)]
                    assert [r["code"] for r in receipts] == [0,0], receipts
                    assert call(a,"editor/save",first) == receipts[0]["data"]
                    assert call(b,"editor/save",second) == receipts[1]["data"]
                    assert receipts[0]["data"]["id"] != receipts[1]["data"]["id"]

                    # Complete exhaustion in one API replica: active=2, waiting=2,
                    # fifth request rejects promptly, native retries are finite.
                    cases = [assembly_body(f"Saturated {i}") for i in range(5)]
                    holder = hold_native()
                    try:
                        started = time.monotonic()
                        futures = [parallel.submit(request, a, "editor/save", body) for body in cases]
                        # Capacity must stay bounded under adversarial overlapping saves.
                        outcomes = [f.result(timeout=20).json() for f in futures]
                        assert all(r["code"] == 503 for r in outcomes), outcomes
                        assert time.monotonic() - started < 15
                        with psycopg.connect(dsn) as conn:
                            assert conn.execute(
                                "SELECT count(*) FROM workbench.assets WHERE name LIKE 'ASSEMBLY-Saturated %' AND state='saved'"
                            ).fetchone()[0] == 0
                    finally:
                        holder.close()
                    # Same requestId is safe even after partial admission, and
                    # a rejected operation never produces the empty saved draft.
                    replay = call(a, "editor/save", cases[0])
                    assert call(a, "editor/save", cases[0]) == replay
                    assert call(a, "editor/open", {"assetId":replay["id"]})["scene"]["instances"]

                # A valid GLB may render within its display budget, while
                # exact mesh export exceeds an independent byte/vertex/texture limit.
                # Inject only that precise private error, then use actual native
                # preview generation and verify persisted source, scale and pins.
                imported = a.post("/api/workbench/v1/asset/import", headers=headers(),
                    data={"name":"Exact capacity", "kind":"single",
                          "requestId":str(uuid4()), "mediaSha256":hashlib.sha256(raw).hexdigest()},
                    files={"file":("box.glb",raw,"model/gltf-binary")}).json()
                assert imported["code"] == 0, imported
                model = imported["data"]
                opened = call(a,"editor/open",{"assetId":model["id"]})
                model_scene = opened["scene"]
                dims = [float(v) * 1.2 for v in opened["asset"]["dimensionsMm"]]
                model_scene["instances"][0]["dimensionsMm"] = dims
                edit = {"kind":"single","id":model["id"],"expectedRevision":model["revision"],
                        "requestId":str(uuid4()),"scene":model_scene}
                from workshop_api.render_client_v1 import error_payload
                real_render_call = PostRenderClient.call
                def export_budget(self, action, files=None, **options):
                    if action == "resize":
                        raise error_payload(422, "Derived GLB exceeds 32 MiB limit")
                    return real_render_call(self,action,files,**options)
                with monkeypatch.context() as patch:
                    patch.setattr(PostRenderClient,"call",export_budget)
                    result = call(a,"editor/save",edit)
                assert result["revision"] == model["revision"] + 1
                with psycopg.connect(dsn) as conn:
                    manifest, scale = conn.execute(
                        "SELECT file_manifest,scale_xyz FROM workbench.assets WHERE id=%s",
                        (model["id"],)).fetchone()
                assert manifest["model"]["sha256"] == hashlib.sha256(raw).hexdigest()
                assert scale == pytest.approx([1.2]*3)
                current = call(a,"editor/open",{"assetId":model["id"]})
                assert current["asset"]["dimensionsMm"] == pytest.approx(dims)
                pin = call(a,"editor/save",{"kind":"assembly","name":"Capacity calibrated pin",
                    "requestId":str(uuid4()),"scene":current["scene"]})
                with psycopg.connect(dsn) as conn:
                    dependencies = conn.execute(
                        "SELECT assembly_dependencies FROM workbench.assets WHERE id=%s",
                        (pin["id"],)).fetchone()[0]
                assert dependencies[0]["sha256"] == hashlib.sha256(raw).hexdigest()
                assert dependencies[0]["scale"] == pytest.approx([1.2]*3)
                rejected = {"kind":"single","id":model["id"],"expectedRevision":result["revision"],
                            "requestId":str(uuid4()),"scene":current["scene"]}
                rejected["scene"]["instances"][0]["dimensionsMm"] = dims
                def unsupported(self, action, files=None, **options):
                    if action == "resize":
                        raise error_payload(422, "Invalid or unsupported GLB")
                    return real_render_call(self,action,files,**options)
                with monkeypatch.context() as patch:
                    patch.setattr(PostRenderClient,"call",unsupported)
                    call(a,"editor/save",rejected,expected=422)
                assert call(a,"editor/open",{"assetId":model["id"]})["asset"]["revision"] == result["revision"]

                # Runtime protocol cannot be flipped until its independent scope is drained.
                rows = call(a, "runtime/query", {}, "admin")["items"]
                by_scope = {x["scope"]: x for x in rows}
                call(a, "runtime/query", {}, expected=403)
                for scope in ("image_video", "text"):
                    row = by_scope[scope]
                    other = (
                        "callback_v24"
                        if row["providerProtocol"] == "receipt_v23"
                        else "receipt_v23"
                    )

                    def update(row, changes, expected=0):
                        return call(
                            a,
                            "runtime/update",
                            {
                                "scope": scope,
                                "changes": changes,
                                "expectedRevision": row["revision"],
                                "requestId": str(uuid4()),
                            },
                            "admin",
                            expected,
                        )

                    if row["admissionOpen"] or row["maxActive"]:
                        update(row, {"providerProtocol": other}, 409)
                    drained = update(row, {"admissionOpen": False, "maxActive": 0})
                    next_state = update(drained, {"providerProtocol": other})
                    assert (
                        next_state["providerProtocol"] == other
                        and not next_state["admissionOpen"]
                    )
                    assert next_state["maxActive"] == 0
                    update(next_state, {"providerProtocol": row["providerProtocol"]})
        finally:
            if made_bucket:
                for item in s3admin.list_objects_v2(Bucket=bucket).get("Contents", []):
                    s3admin.delete_object(Bucket=bucket, Key=item["Key"])
                s3admin.delete_bucket(Bucket=bucket)
            s3admin.close()
            pg_admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(dbname))
            )
