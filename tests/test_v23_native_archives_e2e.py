"""Actual PG + MinIO + VTK native archive and pinned assembly acceptance.

Official identity and generation provider are deliberately NOT real integrations.
This test creates unique disposable DB/bucket and refuses non-loopback destinations.
"""

import base64
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from workshop_api.app import create_workbench_app, identity_dependency
from workshop_api.bootstrap import SyncClientResource
from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_routes import generation_router
from workshop_api.generation_service import GenerationService
from workshop_api.object_store import S3Limits, WorkbenchObjectStore, sdk_client
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.platform.surface_cut import create_surface_cut_router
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


def fixture_xml(mesh):
    visual = (
        '<mesh filename="package://kit/meshes/arm.glb"/>'
        if mesh
        else '<box size=".24 .06 .05"/>'
    )
    return f"""<robot name="fixture">
      <link name="base"><visual><origin xyz="0 0 .05"/><geometry><box size=".14 .16 .10"/></geometry></visual></link>
      <link name="arm"><visual><origin xyz=".16 0 .08"/><geometry>{visual}</geometry></visual></link>
      <joint name="hinge" type="revolute"><parent link="base"/><child link="arm"/>
        <origin xyz="0 0 .1"/><axis xyz="0 0 1"/><limit lower="-1.5" upper="1.5" effort="1" velocity="1"/>
      </joint>
    </robot>""".encode()


def fixture_glb(tm):
    model = tm.Scene()
    red = tm.creation.box(extents=[0.20, 0.05, 0.08])
    red.visual.vertex_colors = [255, 10, 20, 255]
    red.apply_translation([0.09, 0.00, 0.04])
    blue = tm.creation.box(extents=[0.06, 0.09, 0.10])
    blue.visual.vertex_colors = [20, 40, 255, 255]
    blue.apply_translation([-0.02, 0.05, -0.01])
    model.add_geometry(red, geom_name="arm")
    model.add_geometry(blue, geom_name="grip")
    return model.export(file_type="glb")


def fixture_textured_ngon_glb(tm):
    """A real binary glTF with embedded PBR texture and Assimp n-gon hint."""
    import numpy as np

    cube = tm.creation.box(extents=[0.2, 0.1, 0.18])
    pixels = Image.new("RGB", (4, 4), (245, 60, 35))
    pixels.putpixel((0, 0), (10, 160, 240))
    cube.visual = tm.visual.texture.TextureVisuals(
        uv=np.asarray(cube.vertices[:, :2]) * 5 + 0.5,
        material=tm.visual.material.PBRMaterial(
            baseColorTexture=pixels, metallicFactor=0.15, roughnessFactor=0.6,
        ),
    )
    src = cube.export(file_type="glb")
    _, _, _, size, _ = struct.unpack_from("<4sIII4s", src)
    metadata = json.loads(src[20:20 + size])
    metadata.setdefault("extensionsUsed", []).append("FB_ngon_encoding")
    for mesh in metadata["meshes"]:
        for primitive in mesh["primitives"]:
            primitive.setdefault("extensions", {})["FB_ngon_encoding"] = {}
    data = json.dumps(metadata).encode()
    data += b" " * (-len(data) % 4)
    body = src[20 + size:]
    return struct.pack("<4sIII4s", b"glTF", 2, 20 + len(data) + len(body),
                       len(data), b"JSON") + data + body


def archive_bytes(files, seven=False, password=None):
    out = io.BytesIO()
    if seven:
        import py7zr

        with py7zr.SevenZipFile(out, "w", password=password) as bundle:
            for name, data in files.items():
                bundle.writestr(data, name)
    else:
        with ZipFile(out, "w") as bundle:
            for name, data in files.items():
                bundle.writestr(name, data)
    return out.getvalue()


def external_glb(data):
    _, _, _, size, _ = struct.unpack_from("<4sIII4s", data)
    metadata = json.loads(data[20 : 20 + size])
    metadata["buffers"][0]["uri"] = "external.bin"
    text = json.dumps(metadata).encode()
    text += b" " * (-len(text) % 4)
    body = data[20 + size :]
    return (
        struct.pack("<4sIII4s", b"glTF", 2, 20 + len(text) + len(body), len(text), b"JSON")
        + text
        + body
    )


@pytest.mark.skipif(
    not all(os.getenv(k) for k in NEEDED),
    reason="Explicit disposable PG, S3, Render test environment required.",
)
def test_native_archive_calibration_and_pins(monkeypatch):
    trimesh = pytest.importorskip("trimesh")
    seven_views = os.getenv("WORKSHOP_V24_TEST_SEVEN_VIEWS") == "1"
    cut_enabled = os.getenv("WORKSHOP_GLBCUT_E2E") == "1"
    monkeypatch.setenv("WORKSHOP_SURFACE_SIGNING_KEY", "local-disposable-cut-signing-key-123456")
    url = make_url(os.environ["WORKSHOP_V23_TEST_DSN"])
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert url.host in ("127.0.0.1", "::1")
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    dbname = "test_v23_native_" + uuid4().hex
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
            w1, w2 = "TEAM1", "TEAM2"
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "INSERT INTO workbench.team_workspaces"
                    "(updated_by,team_id,team_name,members)"
                    "VALUES('fixture',%s,'one',jsonb_build_array(jsonb_build_object('nt','one','username',NULL))),"
                    "('fixture',%s,'two',jsonb_build_array(jsonb_build_object('nt','two','username',NULL)))",
                    (w1, w2),
                )
            vendor, category = uuid4(), uuid4()
            with psycopg.connect(dsn) as conn:
                conn.execute(
                    "INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES('admin','admin',0,'fixture')"
                )
                conn.execute(
                    """INSERT INTO workbench.common_configs(id,config_group,config_key,config_value,updated_by)
                    VALUES(%s,'vendor','fixture-vendor','"Fixture Vendor"','fixture'),
                    (%s,'category','fixture-arm','"Arm"','fixture')""",
                    (vendor, category),
                )
            s3admin.create_bucket(Bucket=bucket)
            created_bucket = True
            db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
            store = WorkbenchObjectStore.configure(**s3config, bucket=bucket)
            render_http = httpx.Client(timeout=45, trust_env=False)
            renderer = PostRenderClient(
                render_http,
                origin=render_url,
                token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                canonical=True,
                strict=os.getenv("WORKSHOP_RENDER_V24_STRICT") == "1",
            )

            async def verifier(token):
                if token == "one-test-token":
                    return OfficialClaims("one", "fixture:" + "one")
                if token == "two-test-token":
                    return OfficialClaims("two", "fixture:" + "two")
                if token == "admin-test-token":
                    return OfficialClaims("admin", "fixture:admin")
                return None

            identity = OfficialIdentityAdapter(db, verifier)
            # No actual text provider: do not accept new work when worker is unavailable.
            generation = GenerationService(db, store, text_enabled=False)
            app = create_workbench_app(
                db,
                origin="http://127.0.0.1",
                identity=identity,
                routers=[
                    generation_router(generation, identity_dependency(identity)),
                    create_metadata_router(db, identity, store, surface_cut_enabled=cut_enabled),
                    create_surface_cut_router(db, identity, store, renderer, enabled=cut_enabled),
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

                assert post("access/context", {})["activeTeamId"] == str(w1)

                def api_failure(path, body, codes=(422,), auth=one):
                    result = client.post("/api/workbench/v1/" + path, json=body, headers=auth)
                    assert result.status_code == 200, (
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
                            """SELECT id,state,format,revision,file_manifest,
                               file_manifest->'model'->>'key' AS model_key,
                               file_manifest->'extras' AS extra_files,
                               file_manifest->'dependencies' AS assembly_dependencies,
                               model_properties AS dimensions, model_properties->'scaleXYZ' AS scale_xyz,
                               model_properties->'jointPreset' AS joint_preset,
                               is_deleted FROM workbench.assets WHERE id=%s""",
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

                def frame(scene, seq, **extra):
                    result = post(
                        "editor/frame",
                        {"scene": scene, "view": "iso", "frameSeq": seq, **extra},
                    )
                    assert result["frameSeq"] == seq
                    raw = base64.b64decode(result["imageBase64"], validate=True)
                    png_ok(raw, (1000, 700))
                    return raw

                primitive = fixture_xml(False)
                visual = (
                    fixture_xml(True)
                    .replace(
                        b"</geometry></visual></link>",
                        b'</geometry></visual><collision><geometry><mesh filename="package://kit/meshes/arm.stl"/>'
                        b"</geometry></collision></link>",
                    )
                    .replace(b"arm.glb", b"arm.GLB")
                )
                glb = fixture_glb(trimesh)
                stl = trimesh.creation.box(extents=[0.2, 0.05, 0.08]).export(file_type="stl")
                packaged = {
                    "kit/robot.urdf": visual,
                    "kit/meshes/arm.GLB": glb,
                    "kit/meshes/arm.stl": stl,
                }
                zipped = archive_bytes(packaged)
                seven = archive_bytes(packaged, seven=True)
                bad_traversal = archive_bytes(
                    {"safe.urdf": primitive, "../escaped.txt": b"bad"}
                )
                bad_missing = archive_bytes({"kit/robot.urdf": visual})
                bad_external = archive_bytes(
                    {**packaged, "kit/meshes/arm.GLB": external_glb(glb)}
                )
                invalid_archives = (
                    ("invalid.zip", bad_traversal, "application/zip"),
                    ("invalid.zip", bad_missing, "application/zip"),
                    ("invalid.zip", bad_external, "application/zip"),
                    (
                        "invalid.zip",
                        archive_bytes({"one.urdf": primitive, "two.urdf": primitive}),
                        "application/zip",
                    ),
                    ("invalid.zip", zipped[:-3], "application/zip"),
                    ("invalid.7z", seven[:-3], "application/x-7z-compressed"),
                    (
                        "invalid.7z",
                        archive_bytes({"one.urdf": primitive}, seven=True, password="fixture"),
                        "application/x-7z-compressed",
                    ),
                    (
                        "invalid.urdf",
                        visual.replace(
                            b"package://kit/meshes/arm.GLB", b"https://example.invalid/arm.glb"
                        ),
                        "application/xml",
                    ),
                )
                for i, (filename, invalid, mime) in enumerate(invalid_archives):
                    upload("bad archive " + str(i), filename, invalid, mime, expect=422)
                with psycopg.connect(dsn) as conn:
                    failures = conn.execute(
                        "SELECT a.state,a.file_manifest,f.error_code,f.state "
                        "FROM workbench.assets a JOIN workbench.file_ops f ON f.target_id=a.id AND f.target_type='asset' "
                    ).fetchall()
                    assert len(failures) == len(invalid_archives)
                    assert all(
                        state == "discarded"
                        and manifest is None
                        and error
                        and owner == "failed"
                        for state, manifest, error, owner in failures
                    )
                assert not s3admin.list_objects_v2(Bucket=bucket).get("Contents")

                # The same public import route accepts ordinary GLB bytes irrespective
                # of a client's extension casing or generic MIME hint.
                imported_glb = upload(
                    "Static GLB", "STATIC.GLB", glb, "application/octet-stream"
                )
                static = stored(imported_glb["id"])
                assert static["format"] == "glb"
                assert s3_bytes(static["file_manifest"]["model"]) == glb
                assert static["file_manifest"]["model"]["contentType"] == "model/gltf-binary"
                all_previews(imported_glb["id"], imported_glb["revision"])

                # Regression: import had accepted the Assimp hint but exact assembly
                # export/resize previously rejected it. Use actual Renderer + MinIO and
                # verify the assembly's source pin retains the original textured GLB.
                textured = fixture_textured_ngon_glb(trimesh)
                imported_texture = upload("Textured FB ngon", "ngon.glb", textured,
                                          "model/gltf-binary")
                texture_id = imported_texture["id"]
                original = stored(texture_id)
                assert s3_bytes(original["file_manifest"]["model"]) == textured
                assert all_previews(texture_id, imported_texture["revision"])
                texture_open = post("editor/open", {"assetId": texture_id})
                texture_scene = texture_open["scene"]
                plain_open = post("editor/open", {"assetId": imported_glb["id"]})["scene"]
                plain = {**plain_open["instances"][0], "id": uuid4().hex, "positionMm": [350, 0, 0]}
                assert plain["id"] != texture_scene["instances"][0]["id"]
                mixed = {"schemaVersion": 1, "instances": [texture_scene["instances"][0], plain]}
                mixed_frame = frame(mixed, 101)
                mixed_save = post("editor/save", {"kind": "assembly", "name": "NGon texture regression",
                    "requestId": str(uuid4()), "scene": mixed})
                mixed_manifest = stored(mixed_save["id"])
                assert len(mixed_manifest["assembly_dependencies"]) == 2
                pin = next(d for d in mixed_manifest["assembly_dependencies"] if d["assetId"] == texture_id)
                assert s3_bytes(pin) == textured
                merged = next(e for e in mixed_manifest["extra_files"] if e["role"] == "merged_glb")
                assert s3_bytes(merged).startswith(b"glTF")
                reopened_mixed = post("editor/open", {"assetId": mixed_save["id"]})
                assert frame(reopened_mixed["scene"], 102) == mixed_frame
                assert all_previews(mixed_save["id"], mixed_save["revision"])
                # Single-model resize exercises private Render exact export as well.
                dims = [v * 1.1 for v in texture_open["asset"]["dimensionsMm"]]
                texture_scene["instances"][0]["dimensionsMm"] = dims
                resized = post("editor/save", {"kind": "single", "id": texture_id,
                    "expectedRevision": imported_texture["revision"], "requestId": str(uuid4()),
                    "scene": texture_scene})
                assert resized["revision"] == imported_texture["revision"] + 1
                assert post("editor/open", {"assetId": texture_id})["asset"]["dimensionsMm"] == pytest.approx(dims)
                # Extended source cannot be replaced by a derivative that loses FB
                # polygon/material data. Logical resize must retain the full input.
                latest_texture = stored(texture_id)
                assert s3_bytes(latest_texture["file_manifest"]["model"]) == textured
                assert latest_texture["scale_xyz"] == pytest.approx([1.1, 1.1, 1.1])
                assert s3_bytes(pin) == textured  # original dependency remains intact
                assert frame(post("editor/open", {"assetId": mixed_save["id"]})["scene"], 103) == mixed_frame

                if cut_enabled:
                    assert post("access/context", {})["features"]["surfaceCut"] is True
                    cube = trimesh.creation.box(extents=[0.20, 0.20, 0.20]).export(file_type="glb")
                    cut_asset = upload("Imported cut cube", "cube.glb", cube, "model/gltf-binary")
                    target = {"assetId": cut_asset["id"], "expectedRevision": cut_asset["revision"]}
                    assert post("editor/surface-cut-capability", target)["enabled"] is True
                    projection = post("editor/surface-cut-source", {**target, "view": "front"})
                    preview = post("editor/surface-cut-preview", {
                        **target, "selectionView": "front", "projectionId": projection["projectionId"],
                        "selection": {"shape": "rectangle", "bbox": [0.43, 0.43, 0.57, 0.57]},
                        "depthMm": projection["depthMaxMm"], "through": True, "view": "iso",
                    })
                    assert preview["previewPng"] != preview["sourcePreviewPng"]
                    # Preview does not mutate persisted geometry until Apply.
                    row = stored(cut_asset["id"])
                    assert row["revision"] == cut_asset["revision"]
                    assert s3_bytes(row["file_manifest"]["model"]) == cube
                    applied = post("editor/surface-cut-apply", {
                        **target, "previewId": preview["previewId"], "requestId": str(uuid4()),
                    })
                    assert applied["revision"] == cut_asset["revision"] + 1
                    updated = stored(cut_asset["id"])
                    assert s3_bytes(updated["file_manifest"]["model"]) != cube
                    assert all_previews(cut_asset["id"], applied["revision"])
                    api_failure("editor/surface-cut-source", {**target, "view": "front"}, (409,))

                saved = []
                for label, fmt, filename, raw, mime in (
                    ("Primitive", "urdf", "primitive.urdf", primitive, "application/xml"),
                    ("GLB visual Zip", "zip", "visual.zip", zipped, "application/zip"),
                    (
                        "GLB visual Seven",
                        "7z",
                        "visual.7z",
                        seven,
                        "application/x-7z-compressed",
                    ),
                ):
                    created = upload(label, filename, raw, mime)
                    asset, revision = created["id"], created["revision"]
                    detail = post("asset/detail", {"assetId": asset, "source": "workspace"})
                    assert detail["format"] == fmt and detail["name"] == "SINGLE-" + label
                    assert {"base", "arm"} == set(detail["links"])
                    controls = detail["controls"]
                    assert len(controls) == 1 and controls[0]["name"] == "hinge"
                    assert controls[0]["type"] == "revolute"
                    assert controls[0]["lower"] == pytest.approx(-1.5)
                    assert controls[0]["upper"] == pytest.approx(1.5)
                    original = stored(asset)
                    assert original["format"] == fmt
                    assert s3_bytes(original["file_manifest"]["model"]) == raw
                    assert original["file_manifest"]["model"]["contentType"] == mime
                    assert len(original["extra_files"]) == 1
                    assert s3_bytes(original["extra_files"][0]).startswith(b"glTF")
                    neutral_previews = all_previews(asset, revision)
                    opened = post("editor/open", {"assetId": asset})
                    scene = opened["scene"]
                    dimensions = opened["asset"]["dimensionsMm"]
                    first = scene["instances"][0]
                    neutral = frame(scene, 1)
                    first["joints"] = {"hinge": 0.7}
                    rotated = frame(scene, 2)
                    assert rotated != neutral, label
                    first["joints"] = {"hinge": 2.0}
                    api_failure("editor/frame", {"scene": scene, "view": "iso", "frameSeq": 3})
                    first["joints"] = {"typo": 0.0}
                    api_failure("editor/frame", {"scene": scene, "view": "iso", "frameSeq": 4})
                    first["joints"] = {"hinge": 0.7}
                    first["dimensionsMm"] = [dimensions[0] * 1.25, dimensions[1], dimensions[2]]
                    api_failure(
                        "editor/save",
                        {
                            "kind": "single",
                            "id": asset,
                            "expectedRevision": revision,
                            "requestId": str(uuid4()),
                            "scene": scene,
                        },
                    )
                    after_bad = stored(asset)
                    assert after_bad["revision"] == revision
                    assert after_bad["model_key"] == original["model_key"]
                    new_dims = [x * 1.25 for x in dimensions]
                    first["dimensionsMm"] = new_dims
                    edit = post(
                        "editor/save",
                        {
                            "kind": "single",
                            "id": asset,
                            "expectedRevision": revision,
                            "requestId": str(uuid4()),
                            "scene": scene,
                        },
                    )
                    assert edit["id"] == asset and edit["revision"] == revision + 1
                    api_failure(
                        "asset/preview",
                        {
                            "assetId": asset,
                            "source": "workspace",
                            "expectedRevision": revision,
                            "view": "front",
                        },
                        (409,),
                    )
                    latest = stored(asset)
                    assert latest["model_key"] != original["model_key"]
                    assert latest["format"] == fmt
                    assert latest["joint_preset"] == {"hinge": 0.7}
                    assert latest["scale_xyz"] == pytest.approx([1.25, 1.25, 1.25])
                    assert latest["dimensions"]["dimensionsMm"] == pytest.approx(new_dims)
                    assert s3_bytes(latest["file_manifest"]["model"]) == raw
                    assert s3_bytes(original["file_manifest"]["model"]) == raw
                    assert s3_bytes(latest["extra_files"][0]).startswith(b"glTF")
                    changed_previews = all_previews(asset, edit["revision"])
                    assert any(
                        neutral_previews[v] != changed_previews[v] for v in neutral_previews
                    )
                    fresh = post("editor/open", {"assetId": asset})
                    assert fresh["asset"]["dimensionsMm"] == pytest.approx(new_dims)
                    assert fresh["asset"]["jointPreset"] == {"hinge": 0.7}
                    assert fresh["scene"]["instances"][0]["joints"] == {"hinge": 0.7}
                    assert fresh["scene"]["instances"][0]["assetRevision"] == edit["revision"]
                    saved.append((asset, edit["revision"], raw, fresh["scene"]["instances"][0]))

                scene = {"schemaVersion": 1, "instances": []}
                for i, (ident, revision, raw, instance) in enumerate(saved):
                    scene["instances"].append({**instance, "positionMm": [650 * i, 0, 0]})
                scene["instances"][1]["parentId"] = scene["instances"][0]["id"]
                scene["instances"][1]["linkId"] = "arm"
                scene["instances"][1]["positionMm"] = [60, 0, 0]
                selected = post(
                    "editor/frame",
                    {
                        "scene": scene,
                        "view": "iso",
                        "frameSeq": 6,
                        "selected": scene["instances"][1]["id"],
                    },
                )
                assert selected["localRight"] and selected["localUp"]
                assert selected["localRight"] != selected["right"]
                png_ok(base64.b64decode(selected["layerBase64"], validate=True), (1000, 700))
                before_save = frame(scene, 7)
                api_failure(
                    "editor/frame",
                    {"scene": scene, "view": "iso", "frameSeq": 70, "cacheScope": str(w2)},
                    (422,),
                )
                assembly = post(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "name": "Native archive pins",
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )
                assembly_row = stored(assembly["id"])
                deps = assembly_row["assembly_dependencies"]
                assert len(deps) == len(saved)
                assert {d["format"] for d in deps} == {"urdf", "zip", "7z"}
                for asset, revision, raw, _ in saved:
                    matching = [
                        d
                        for d in deps
                        if d["assetId"] == asset and d["assetRevision"] == revision
                    ]
                    assert len(matching) == 1
                    assert matching[0]["jointPreset"] == {"hinge": 0.7}
                    assert matching[0]["scale"] == pytest.approx([1.25, 1.25, 1.25])
                    assert s3_bytes(matching[0]) == raw
                reopened = post("editor/open", {"assetId": assembly["id"]})
                assert len(reopened["scene"]["instances"]) == len(saved)
                assert all(
                    x["pin"]["assemblyId"] == assembly["id"]
                    for x in reopened["scene"]["instances"]
                )
                pinned_frame = frame(reopened["scene"], 8)
                assert pinned_frame == before_save
                for ident, revision, raw, _ in saved:
                    deleted = post(
                        "asset/delete",
                        {
                            "assetId": ident,
                            "expectedRevision": revision,
                            "requestId": str(uuid4()),
                        },
                    )
                    assert deleted["deleted"] is True
                    assert stored(ident)["is_deleted"] is True
                    api_failure(
                        "asset/detail", {"assetId": ident, "source": "workspace"}, (404,)
                    )
                    api_failure(
                        "asset/preview",
                        {
                            "assetId": ident,
                            "source": "workspace",
                            "expectedRevision": revision,
                            "view": "front",
                        },
                        (404,),
                    )
                reopened_after_delete = post("editor/open", {"assetId": assembly["id"]})
                assert frame(reopened_after_delete["scene"], 9) == pinned_frame
                all_previews(assembly["id"], assembly["revision"])
                # Reuse one previously saved assembly twice in a new assembly.
                # New instance IDs/parents must be remapped while old pin IDs and
                # original joint/mesh revisions remain authoritative, even though
                # the individual workspace assets were soft-deleted above.
                nested_scene = {"schemaVersion": 1, "instances": []}
                original_instances = reopened_after_delete["scene"]["instances"]
                for group in range(2):
                    remap = {n["id"]: uuid4().hex for n in original_instances}
                    for n in original_instances:
                        item = {**n, "id": remap[n["id"]], "positionMm": list(n["positionMm"])}
                        if n.get("parentId"):
                            item["parentId"] = remap[n["parentId"]]
                        else:
                            item["positionMm"][1] += 1300 * group
                        nested_scene["instances"].append(item)
                nested_frame = frame(nested_scene, 91)
                nested = post(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "name": "Repeated native assembly",
                        "requestId": str(uuid4()),
                        "scene": nested_scene,
                    },
                )
                nested_deps = stored(nested["id"])["assembly_dependencies"]
                assert len(nested_deps) == len(saved)  # each source stored only once
                assert all(len(d["instanceIds"]) == 2 for d in nested_deps)
                assert {i for d in nested_deps for i in d["instanceIds"]} == {
                    n["id"] for n in nested_scene["instances"]
                }
                for d in nested_deps:
                    source_raw = next(
                        raw
                        for ident, rev, raw, _ in saved
                        if ident == d["assetId"] and rev == d["assetRevision"]
                    )
                    assert s3_bytes(d) == source_raw
                nested_open = post("editor/open", {"assetId": nested["id"]})["scene"]
                assert frame(nested_open, 92) == nested_frame
                for item in nested_open["instances"]:
                    assert item["pin"]["assemblyId"] == nested["id"]
                    assert item["pin"]["instanceId"] == item["id"]
                assert len([n for n in nested_open["instances"] if n.get("parentId")]) == 2
                api_failure("editor/open", {"assetId": nested["id"]}, (403, 404), auth=two)
                edited_scene = reopened_after_delete["scene"]
                edited_scene["instances"][2]["positionMm"][0] += 130
                changed_frame = frame(edited_scene, 10)
                assert changed_frame != pinned_frame
                superseding = post(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "id": assembly["id"],
                        "expectedRevision": assembly["revision"],
                        "requestId": str(uuid4()),
                        "scene": edited_scene,
                    },
                )
                assert (
                    superseding["id"] == assembly["id"]
                    and superseding["revision"] == assembly["revision"] + 1
                )
                reopened_after_replace = post("editor/open", {"assetId": assembly["id"]})
                assert frame(reopened_after_replace["scene"], 11) == changed_frame
                all_previews(assembly["id"], superseding["revision"])
                assert (
                    frame(post("editor/open", {"assetId": nested["id"]})["scene"], 93)
                    == nested_frame
                )
                api_failure("editor/open", {"assetId": assembly["id"]}, (403, 404), auth=two)

                # Admin imports the same mixed visual/collision archive through the
                # actual public Robot Library route, without creating a team asset.
                catalog_auth = {"Authorization": "Bearer admin-test-token"}
                fields = {
                    "name": "Native Robot Library",
                    "requestId": str(uuid4()),
                    "vendorId": str(vendor),
                    "categoryId": str(category),
                    "mediaSha256": hashlib.sha256(zipped).hexdigest(),
                }
                denied = client.post(
                    "/api/workbench/v1/library/upload",
                    headers=one,
                    data=fields,
                    files={"file": ("UR5.ZIP", zipped, "application/octet-stream")},
                )
                assert denied.status_code == 200 and denied.json()["code"] == 403
                response = client.post(
                    "/api/workbench/v1/library/upload",
                    headers=catalog_auth,
                    data=fields,
                    files={"file": ("UR5.ZIP", zipped, "application/octet-stream")},
                )
                assert response.status_code == 200 and response.json()["code"] == 0, (
                    response.text
                )
                record = response.json()["data"]
                assert record["ready"] and record["status"] == "unlisted"
                with psycopg.connect(dsn, row_factory=dict_row) as conn:
                    catalog = conn.execute(
                        "SELECT * FROM workbench.robot_library_assets WHERE id=%s",
                        (record["id"],),
                    ).fetchone()
                assert not catalog["is_deleted"] and len(catalog["file_manifest"]["views"]) == 7
                assert s3_bytes(catalog["file_manifest"]["model"]) == zipped
                assert any(
                    e["role"] == "derived_glb" and s3_bytes(e).startswith(b"glTF")
                    for e in catalog["file_manifest"]["extras"]
                )

                # Fab library types grant only instance resize. Upload stays
                # administrator-owned; existing standard GLB cannot be retyped
                # via an idempotent replay or the scene body.
                def lib_upload(name, asset_type, raw, filename, request_id=None, auth=catalog_auth):
                    result = client.post("/api/workbench/v1/library/upload", headers=auth,
                        data={"name":name, "assetType":asset_type, "vendorId":str(vendor),
                              "categoryId":str(category), "requestId":request_id or str(uuid4()),
                              "mediaSha256":hashlib.sha256(raw).hexdigest()},
                        files={"file":(filename,raw,"application/octet-stream")})
                    assert result.status_code == 200, result.text
                    return result.json()

                assert lib_upload("Invalid Fab","fab_static",zipped,"asset.zip")["code"] == 422
                assert lib_upload("Denied Fab","fab_static",glb,"asset.glb",auth=one)["code"] == 403
                rid = str(uuid4())
                robot = lib_upload("GLB robot","robot",glb,"asset.glb",rid)["data"]
                assert lib_upload("GLB robot","fab_static",glb,"asset.glb",rid)["code"] == 409
                fab = lib_upload("Fab cart","fab_static",glb,"asset.glb")["data"]
                for item in (robot,fab):
                    updated = post("library/visibility", {"assetId":item["id"],"expectedRevision":item["revision"],
                                  "requestId":str(uuid4()),"visible":True},auth=catalog_auth)
                    item["revision"] = updated["revision"]
                fab_meta = post("asset/detail", {"assetId":fab["id"],"source":"library"})
                assert fab_meta["instanceResizeAllowed"] and fab_meta["locked"] and not fab_meta["editable"]
                base = fab_meta["dimensionsMm"]
                def instance(item,name,size):
                    return {"id":name,"name":name,"assetId":item["id"],"assetRevision":item["revision"],
                            "dimensionsMm":[float(d)*s for d,s in zip(base,size)],"positionMm":[0.0,0.0,0.0]}
                rscene = {"schemaVersion":1,"instances":[instance(robot,"standard",[2,1,1])]}
                api_failure("editor/frame",{"scene":rscene,"frameSeq":901},(403,))
                assert post("access/context", {})["editorLimits"] == {"maxSceneInstances":24}
                fscene = {"schemaVersion":1,"instances":[
                    {**instance(fab,f"cart{i}",[2,1,1] if i%2==0 else [1,2,1]),
                     "positionMm":[float(i%8*600),0.0,float(i//8*600)]}
                    for i in range(24)]}
                too_many = {"schemaVersion":1,"instances":[*fscene["instances"],instance(fab,"extra",[1,1,1])]}
                api_failure("editor/frame",{"scene":too_many,"frameSeq":905},(422,))
                api_failure("editor/save",{"kind":"assembly","name":"Over capacity rejected",
                            "requestId":str(uuid4()),"scene":too_many},(422,))
                before = frame(fscene,902)
                detail = post("editor/frame", {"scene": fscene, "frameSeq": 907,
                              "detailPreview": True, "viewport": [1600, 1120]})
                png_ok(base64.b64decode(detail["imageBase64"], validate=True), (1600, 1120))
                assert not ({"layerBase64", "backgroundBase64"} & detail.keys())
                api_failure("editor/frame", {"scene": fscene, "frameSeq": 908,
                            "detailPreview": True, "viewport": [1600, 1120],
                            "selected": "cart0"}, (422,))
                saved_fab = post("editor/save",{"kind":"assembly","name":"Fab pin test",
                                  "requestId":str(uuid4()),"scene":fscene})
                pinned_fab = post("editor/open",{"assetId":saved_fab["id"]})
                assert all(x["assetType"] == "fab_static" and x["instanceResizeAllowed"]
                           for x in pinned_fab["sources"])
                assert [x["dimensionsMm"] for x in pinned_fab["scene"]["instances"]] == [x["dimensionsMm"] for x in fscene["instances"]]
                assert len(pinned_fab["scene"]["instances"]) == 24
                pin_manifest = stored(saved_fab["id"])["file_manifest"]
                assert len(pin_manifest["dependencies"]) == 1
                dep_key = pin_manifest["dependencies"][0]["key"]
                gets = []
                original_get = store.get

                async def count_get(bucket_name, key, limit):
                    gets.append(key)
                    return await original_get(bucket_name,key,limit)

                monkeypatch.setattr(store,"get",count_get)
                assert frame(pinned_fab["scene"],903) == before
                assert gets.count(dep_key) == 1, gets
                bad_pin_scene = {"schemaVersion":1,"instances":[
                    pinned_fab["scene"]["instances"][0],
                    {**pinned_fab["scene"]["instances"][1],
                     "pin":{**pinned_fab["scene"]["instances"][1]["pin"],"instanceId":"bad-pin"}}]}
                # Cached bytes cannot authorize an invalid individual pin.
                api_failure("editor/frame",{"scene":bad_pin_scene,"frameSeq":906},(404,))
                monkeypatch.setattr(store,"get",original_get)
                post("library/delete",{"assetId":fab["id"],"expectedRevision":fab["revision"],
                                       "requestId":str(uuid4())},auth=catalog_auth)
                assert frame(pinned_fab["scene"],904) == before
                with psycopg.connect(dsn,row_factory=dict_row) as conn:
                    fab_row = conn.execute("SELECT asset_type,file_manifest,is_deleted FROM workbench.robot_library_assets WHERE id=%s",(fab["id"],)).fetchone()
                assert fab_row["is_deleted"] and fab_row["asset_type"] == "fab_static"
                assert s3_bytes(fab_row["file_manifest"]["model"]) == glb

                # Retire exact superseded files; logical deletion retains the latest
                # underlying model bytes and assembly's independent owned copies.
                from workshop_api.platform.file_ops import manifest_keys
                from workshop_api.platform.garbage import collect_asset_garbage

                with psycopg.connect(dsn, row_factory=dict_row) as conn:
                    assets = conn.execute(
                        "SELECT file_manifest,is_deleted FROM workbench.assets WHERE file_manifest IS NOT NULL"
                    ).fetchall()
                    retained = set().union(*(manifest_keys(a["file_manifest"]) for a in assets))
                    assert any(a["is_deleted"] for a in assets)
                    cleanup = conn.execute(
                        "SELECT cleanup_keys FROM workbench.file_ops WHERE state='committed' AND cleanup_keys<>'[]'"
                    ).fetchall()
                    retired = set().union(*(set(a["cleanup_keys"]) for a in cleanup))
                    assert retired and retired.isdisjoint(retained)
                    conn.execute("""UPDATE workbench.file_ops SET created_at=clock_timestamp()-interval '30 hours',
                        updated_at=clock_timestamp()-interval '25 hours'
                        WHERE state='committed' AND cleanup_keys<>'[]'""")
                assert client.portal.call(collect_asset_garbage, db, store) >= len(retired)
                assert client.portal.call(collect_asset_garbage, db, store) == 0
                objects = {
                    item["Key"]
                    for item in s3admin.list_objects_v2(Bucket=bucket).get("Contents", [])
                }
                assert retained <= objects
                assert retired.isdisjoint(objects)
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
