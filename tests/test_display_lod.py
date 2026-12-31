"""Persistent LOD contract and actual disposable PG/MinIO/Render smoke."""

import base64
import copy
import hashlib
import json
import os
import struct
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app
from workshop_api.bootstrap import SyncClientResource
from workshop_api.db import WorkbenchDatabase
from workshop_api.object_store import S3Limits, WorkbenchObjectStore, sdk_client
from workshop_api.platform import display_lod
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.render_client_v1 import PostRenderClient


def tiny_glb(marker):
    payload = json.dumps(
        {"asset": {"version": "2.0", "extras": {"workbenchDisplayLod": marker}}}
    ).encode()
    payload += b" " * (-len(payload) % 4)
    return (
        struct.pack("<4sIIII", b"glTF", 2, 20 + len(payload), len(payload), 0x4E4F534A)
        + payload
    )


def receipt():
    corners = [[x, y, z] for x in (-0.5, 0.5) for y in (0.0, 1.0) for z in (-0.5, 0.5)]
    metadata = {
        "sourceSha256": "a" * 64,
        "algorithmVersion": display_lod.VERSION,
        "sourceFaces": 125000,
        "sourceBoundsM": [[-0.5, 0.0, -0.5], [0.5, 1.0, 0.5]],
        "sourceAnchorM": [0.0, 0.0, 0.0],
        "sourceDimensionsMm": [1000.0, 1000.0, 1000.0],
        "sourceCornersM": corners,
    }
    raw = tiny_glb({**metadata, "proxyFaces": 100000})
    return {
        **metadata,
        "status": "ready",
        "lod": {
            "faces": 100000,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "base64": base64.b64encode(raw).decode(),
        },
    }


def test_receipt_checksum_bindings_and_optional_descriptor():
    value = receipt()
    raw, meta = display_lod.decode_receipt(value, "a" * 64)
    source = {
        "sha256": "a" * 64,
        "contentType": "model/gltf-binary",
        "key": "owner/candidate/model.glb",
    }
    desc = {
        "role": "display_glb",
        "contentType": "model/gltf-binary",
        "key": "owner/candidate/display.glb",
        "bytes": len(raw),
        "sha256": meta["proxySha256"],
        "displayLod": meta,
    }
    assert display_lod.descriptor([desc], source) == desc
    assert display_lod.descriptor([desc, desc], source) is None
    assert (
        display_lod.descriptor([dict(desc, key="other/candidate/display.glb")], source) is None
    )
    assert display_lod.descriptor([desc], dict(source, sha256="b" * 64)) is None
    for broken in (
        dict(value, sourceFaces=0),
        dict(value, sourceSha256="b" * 64),
        dict(value, sourceDimensionsMm=[1.0, 2.0, 3.0]),
        dict(value, sourceCornersM=value["sourceCornersM"][:-1]),
        dict(value, lod=dict(value["lod"], sha256="b" * 64)),
        dict(value, lod=dict(value["lod"], faces=125000)),
    ):
        with pytest.raises(HTTPException):
            display_lod.decode_receipt(broken, "a" * 64)
    assert (
        display_lod.decode_receipt(dict(value, status="not_needed", lod=None), "a" * 64) is None
    )


def dense_glb():
    import numpy as np
    import trimesh as tm

    n = 250
    y, x = np.mgrid[0 : n + 1, 0 : n + 1]
    x, y = x / n, y / n
    vertices = np.column_stack(
        [x.ravel(), y.ravel(), (0.12 * np.sin(x * 13) * np.cos(y * 11)).ravel()]
    )
    a = (np.arange(n)[:, None] * (n + 1) + np.arange(n)).ravel()
    b, c, d = a + 1, a + n + 1, a + n + 2
    faces = np.concatenate([np.column_stack([a, b, c]), np.column_stack([b, d, c])])
    return tm.Scene(tm.Trimesh(vertices=vertices, faces=faces, process=False)).export(
        file_type="glb"
    )


NEEDED = (
    "WORKSHOP_V23_TEST_S3_ENDPOINT",
    "WORKSHOP_V23_TEST_S3_USER",
    "WORKSHOP_V23_TEST_S3_PASSWORD",
    "WORKSHOP_V23_TEST_RENDER_URL",
    "WORKSHOP_V23_TEST_RENDER_TOKEN",
)


@pytest.mark.skipif(
    not all(os.getenv(k) for k in NEEDED), reason="Disposable real S3/Render endpoints required"
)
def test_persistent_lod_real_import_frame_exact_pin_and_fallback(dsn):
    alembic(dsn, "upgrade", "head")
    endpoint, render_url = [os.environ[k] for k in (NEEDED[0], NEEDED[3])]
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    bucket = "workshop-lod-test-" + uuid4().hex
    cfg = dict(
        endpoint=endpoint,
        access_key=os.environ[NEEDED[1]],
        secret_key=os.environ[NEEDED[2]],
        region="us-east-1",
        allow_loopback_http=True,
    )
    s3 = sdk_client(**cfg, limits=S3Limits())
    s3.create_bucket(Bucket=bucket)
    vendor, category = uuid4(), uuid4()
    with psycopg.connect(dsn) as dbseed:
        dbseed.execute("""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
          VALUES ('TEAM1','One','[{"nt":"member","username":"Member"}]','seed'),
                 ('TEAM2','Two','[{"nt":"outsider","username":"Outside"}]','seed')""")
        dbseed.execute(
            "INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES('admin','admin',0,'seed')"
        )
        dbseed.execute(
            """INSERT INTO workbench.common_configs(id,config_group,config_key,config_value,updated_by)
          VALUES(%s,'vendor','lod-vendor','"LOD Vendor"','seed'),(%s,'category','lod-category','"LOD category"','seed')""",
            (vendor, category),
        )
    db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
    store = WorkbenchObjectStore.configure(**cfg, bucket=bucket)
    native = httpx.Client(timeout=60, trust_env=False)
    base = PostRenderClient(
        native, origin=render_url, token=os.environ[NEEDED[4]], canonical=True, strict=True
    )
    calls = []

    class Recording:
        strict = True
        fail_mode = None

        def call(self, action, files=None, **opts):
            calls.append(
                (
                    action,
                    [hashlib.sha256(b).hexdigest() for b in (files or {}).values()],
                    bool(opts.get("displayLods")),
                )
            )
            if action == "frame" and opts.get("displayLods") and self.fail_mode:
                raise HTTPException(422, self.fail_mode)
            return base.call(action, files, **opts)

    renderer = Recording()

    async def verify(token):
        return (
            OfficialClaims(token, "fixture:" + token)
            if token in ("member", "outsider", "admin")
            else None
        )

    identity = OfficialIdentityAdapter(db, verify)
    app = create_workbench_app(
        db,
        origin="http://127.0.0.1",
        identity=identity,
        routers=[
            create_editor_router(db, identity, store, renderer, seven_views=True),
            create_metadata_router(db, identity, store),
        ],
        resources=(store, SyncClientResource(native)),
    )

    def stored(aid):
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            return conn.execute("SELECT * FROM workbench.assets WHERE id=%s", (aid,)).fetchone()

    def bytes_at(desc):
        response = s3.get_object(Bucket=bucket, Key=desc["key"])
        return response["Body"].read()

    try:
        with TestClient(app) as client:
            auth = {"Authorization": "Bearer member"}

            def post(path, body, expected=0, header=auth):
                r = client.post("/api/workbench/v1/" + path, json=body, headers=header).json()
                assert r["code"] == expected, (path, r)
                return r["data"]

            raw = dense_glb()
            sha = hashlib.sha256(raw).hexdigest()
            r = client.post(
                "/api/workbench/v1/asset/import",
                headers=auth,
                data={
                    "name": "Dense",
                    "kind": "single",
                    "requestId": str(uuid4()),
                    "mediaSha256": sha,
                },
                files={"file": ("dense.glb", raw, "model/gltf-binary")},
            ).json()
            assert r["code"] == 0, r
            aid = r["data"]["id"]
            row = stored(aid)
            manifest = row["file_manifest"]
            original = manifest["model"]
            proxy = display_lod.descriptor(manifest["extras"], original)
            assert proxy is not None and original["sha256"] == sha
            assert bytes_at(original) == raw
            assert hashlib.sha256(bytes_at(proxy)).hexdigest() == proxy["sha256"]
            scene = {"instances": [{"id": "a", "assetId": aid, "assetRevision": 0}]}
            frame = {"scene": scene, "frameSeq": 1, "view": "iso", "viewport": [320, 240]}
            calls.clear()
            out = post("editor/frame", frame)
            assert (
                out["originalTriangles"] == 125000
                and out["renderedTriangles"] < 125000
                and out["approximate"]
            )
            assert calls == [("frame", [proxy["sha256"]], True)], calls
            calls.clear()
            exact = post("editor/frame", dict(frame, exactDisplay=True))
            assert exact["originalTriangles"] == 125000 and not exact["approximate"]
            assert calls == [("frame", [sha], False)], calls
            calls.clear()
            renderer.fail_mode = display_lod.REBUILD_MESSAGE
            post("editor/frame", frame)
            assert calls == [("frame", [proxy["sha256"]], True), ("frame", [sha], False)], calls
            calls.clear()
            renderer.fail_mode = "Other capacity problem."
            post("editor/frame", frame, expected=422)
            assert calls == [("frame", [proxy["sha256"]], True)], calls
            renderer.fail_mode = None
            saved = post(
                "editor/save",
                {
                    "kind": "assembly",
                    "name": "Pinned",
                    "requestId": str(uuid4()),
                    "scene": scene,
                },
            )
            pinned = stored(saved["id"])["file_manifest"]
            dep = pinned["dependencies"][0]
            pinned_proxy = dep["displayDerivative"]
            assert (
                pinned_proxy in pinned["extras"] and pinned_proxy["sha256"] == proxy["sha256"]
            )
            assert pinned_proxy["key"] != proxy["key"] and bytes_at(dep) == raw
            opened = post("editor/open", {"assetId": saved["id"]})
            calls.clear()
            out = post("editor/frame", dict(frame, scene=opened["scene"]))
            assert out["approximate"] and calls == [("frame", [proxy["sha256"]], True)]
            post(
                "editor/frame",
                dict(frame, scene=opened["scene"]),
                expected=404,
                header={"Authorization": "Bearer outsider"},
            )
            # Simulate a pre-feature workspace row: source bytes remain intact.
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE workbench.assets SET file_manifest=%s WHERE id=%s",
                    (Jsonb({**manifest, "extras": []}), aid),
                )
            calls.clear()
            assert post("editor/frame", frame)["approximate"]
            rebuilt = stored(aid)
            rebuilt_proxy = display_lod.descriptor(rebuilt["file_manifest"]["extras"], original)
            assert (
                rebuilt_proxy
                and rebuilt["revision"] == 0
                and rebuilt["updated_at"] == row["updated_at"]
            )
            assert rebuilt_proxy["key"] != proxy["key"] and bytes_at(original) == raw
            assert [a for a, _, _ in calls] == ["lod-build", "frame"], calls
            calls.clear()
            assert post("editor/frame", frame)["approximate"]
            assert calls == [("frame", [rebuilt_proxy["sha256"]], True)], calls
            # An authenticated invalid proxy response falls back once and is repaired
            # in a subsequent bounded operation; no other business failure retries.
            calls.clear()
            renderer.fail_mode = display_lod.BAD_LOD_MESSAGE
            post("editor/frame", frame)
            assert calls == [
                ("frame", [rebuilt_proxy["sha256"]], True),
                ("frame", [sha], False),
            ], calls
            renderer.fail_mode = None
            calls.clear()
            post("editor/frame", frame)
            repaired = display_lod.descriptor(stored(aid)["file_manifest"]["extras"], original)
            assert repaired and repaired["key"] != rebuilt_proxy["key"]
            assert [a for a, _, _ in calls] == ["lod-build", "frame"], calls
            # Missing optional bytes can also repair once from the unchanged original.
            s3.delete_object(Bucket=bucket, Key=repaired["key"])
            calls.clear()
            post("editor/frame", frame)
            assert [a for a, _, _ in calls] == ["lod-build", "frame"], calls
            # Admin explicitly prepares a historical catalog asset without uploading again.
            admin = {"Authorization": "Bearer admin", "X-Team-Id": "TEAM1"}
            stock = client.post(
                "/api/workbench/v1/library/upload",
                headers=admin,
                data={
                    "name": "Dense catalog",
                    "vendorId": str(vendor),
                    "categoryId": str(category),
                    "requestId": str(uuid4()),
                    "mediaSha256": sha,
                },
                files={"file": ("dense.glb", raw, "model/gltf-binary")},
            ).json()
            assert stock["code"] == 0, stock
            lib_id = stock["data"]["id"]
            with psycopg.connect(dsn, row_factory=dict_row) as conn:
                lib = conn.execute(
                    "SELECT * FROM workbench.robot_library_assets WHERE id=%s", (lib_id,)
                ).fetchone()
                legacy = copy.deepcopy(lib["file_manifest"])
                legacy["extras"] = [d for d in legacy["extras"] if d["role"] != "display_glb"]
                conn.execute(
                    "UPDATE workbench.robot_library_assets SET file_manifest=%s WHERE id=%s",
                    (Jsonb(legacy), lib_id),
                )
            req = {"assetId": lib_id, "expectedRevision": 0, "requestId": str(uuid4())}
            detail = post(
                "asset/detail",
                {"assetId": lib_id, "source": "library", "includeUnlisted": True},
                header=admin,
            )
            assert detail["displayPreparationAvailable"]
            post("library/display-prepare", req, expected=403)
            post(
                "library/display-prepare",
                dict(req, expectedRevision=1),
                expected=409,
                header=admin,
            )
            assert post("library/display-prepare", req, header=admin)["status"] == "ready"
            calls.clear()
            assert post("library/display-prepare", req, header=admin)["status"] == "ready"
            assert not any(c[0] == "lod-build" for c in calls)
            detail = post(
                "asset/detail",
                {"assetId": lib_id, "source": "library", "includeUnlisted": True},
                header=admin,
            )
            assert not detail["displayPreparationAvailable"]

            def catalog_manifest():
                with psycopg.connect(dsn, row_factory=dict_row) as conn:
                    return conn.execute(
                        "SELECT file_manifest FROM workbench.robot_library_assets WHERE id=%s",
                        (lib_id,),
                    ).fetchone()["file_manifest"]

            current = catalog_manifest()
            old = display_lod.descriptor(current["extras"], current["model"])
            assert old
            s3.delete_object(Bucket=bucket, Key=old["key"])
            assert (
                post(
                    "library/display-prepare", dict(req, requestId=str(uuid4())), header=admin
                )["status"]
                == "ready"
            )
            repaired = catalog_manifest()
            replacement = display_lod.descriptor(repaired["extras"], repaired["model"])
            assert replacement and replacement["key"] != old["key"]
            assert hashlib.sha256(bytes_at(replacement)).hexdigest() == replacement["sha256"]
            # Corrupted record with a different owner's path may be replaced but
            # must never be scheduled for physical removal.
            foreign_key = "foreign/other-owner/display.glb"
            foreign = b"untouchable"
            s3.put_object(Bucket=bucket, Key=foreign_key, Body=foreign)
            broken = {**replacement, "key": foreign_key}
            broken["displayLod"] = {**broken["displayLod"], "sourceSha256": "f" * 64}
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "UPDATE workbench.robot_library_assets SET file_manifest=%s WHERE id=%s",
                    (
                        Jsonb(
                            {
                                **repaired,
                                "extras": [d for d in repaired["extras"] if d != replacement]
                                + [broken],
                            }
                        ),
                        lib_id,
                    ),
                )
            detail = post(
                "asset/detail",
                {"assetId": lib_id, "source": "library", "includeUnlisted": True},
                header=admin,
            )
            assert detail["displayPreparationAvailable"]
            assert (
                post(
                    "library/display-prepare", dict(req, requestId=str(uuid4())), header=admin
                )["status"]
                == "ready"
            )
            repaired_again = catalog_manifest()
            assert display_lod.descriptor(repaired_again["extras"], repaired_again["model"])
            assert s3.get_object(Bucket=bucket, Key=foreign_key)["Body"].read() == foreign
            with psycopg.connect(dsn) as conn:
                assert not conn.execute(
                    "SELECT EXISTS(SELECT 1 FROM workbench.file_ops WHERE cleanup_keys ? %s)",
                    (foreign_key,),
                ).fetchone()[0]

    finally:
        listed = s3.list_objects_v2(Bucket=bucket)
        for obj in listed.get("Contents", []):
            s3.delete_object(Bucket=bucket, Key=obj["Key"])
        s3.delete_bucket(Bucket=bucket)
