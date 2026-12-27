"""Independent V2 surface-prism production-style acceptance.

Uses disposable loopback PG/MinIO/native Render, synthetic producer and SSO only.
Never executes without WORKSHOP_GLBCUT_E2E=1 and explicit endpoints.
The separate PowerShell owner creates and removes the temporary containers.
"""

from __future__ import annotations

import base64
import hashlib
import io
import itertools
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import numpy as np
import psycopg
import pytest
import trimesh
from fastapi.testclient import TestClient
from PIL import Image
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
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.platform.surface_cut import create_surface_cut_router
from workshop_api.preview_views import PREVIEW_VIEWS as VIEWS
from workshop_api.render_client_v1 import PostRenderClient

VIEWS6 = ("front", "back", "left", "right", "top", "bottom")
NORMALS = {
    "front": (0, 0, 1),
    "back": (0, 0, -1),
    "left": (-1, 0, 0),
    "right": (1, 0, 0),
    "top": (0, 1, 0),
    "bottom": (0, -1, 0),
}
REQ = (
    "WORKSHOP_V23_TEST_DSN",
    "WORKSHOP_V23_TEST_S3_ENDPOINT",
    "WORKSHOP_V23_TEST_S3_USER",
    "WORKSHOP_V23_TEST_S3_PASSWORD",
    "WORKSHOP_V23_TEST_RENDER_URL",
    "WORKSHOP_V23_TEST_RENDER_TOKEN",
)
SOURCE_KEYS = {
    "assetId",
    "revision",
    "view",
    "projectionId",
    "width",
    "height",
    "spanM",
    "centerM",
    "right",
    "up",
    "depthMaxMm",
    "imagePng",
    "boundsMinM",
    "boundsMaxM",
}
PREVIEW_KEYS = {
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


def png(value, width=1000, height=700):
    raw = base64.b64decode(value, validate=True)
    assert base64.b64encode(raw).decode() == value and len(raw) < 3 * 1024 * 1024
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(raw)) as image:
        assert image.format == "PNG" and image.size == (width, height)
        image.load()
        return np.asarray(image.convert("RGBA")).copy()


def bounds(mask):
    y, x = np.where(mask)
    assert len(x)
    return [int(x.min()), int(y.min()), int(x.max()) + 1, int(y.max()) + 1]


def pixels_for(frame, shape):
    """Pick asymmetric interior coordinates from independently measured image alpha."""
    im = png(frame["imagePng"])
    left, t, r, b = bounds(im[:, :, 3] > 127)
    # Asymmetric subwindow catches flips, axis swaps and CSS/internal camera mismatches.
    box = [
        left + (r - left) * 0.35,
        t + (b - t) * 0.28,
        left + (r - left) * 0.64,
        t + (b - t) * 0.65,
    ]
    u0, v0, u1, v1 = box[0] / 1000, box[1] / 700, box[2] / 1000, box[3] / 700
    if shape == "polygon":
        return dict(
            shape=shape,
            points=[
                [u0, v0],
                [u1, v0],
                [u1, (v0 + v1) / 2],
                [(u0 + u1) / 2, (v0 + v1) / 2],
                [(u0 + u1) / 2, v1],
                [u0, v1],
            ],
        )
    return dict(shape=shape, bbox=[u0, v0, u1, v1])


def measured_selection_bbox(selection):
    if selection["shape"] == "polygon":
        p = np.array(selection["points"])
        return [
            p[:, 0].min() * 1000,
            p[:, 1].min() * 700,
            p[:, 0].max() * 1000,
            p[:, 1].max() * 700,
        ]
    return [a * b for a, b in zip(selection["bbox"], [1000, 700, 1000, 700])]


def check_frame(frame, asset, revision, view):
    assert set(frame) == SOURCE_KEYS
    assert (frame["assetId"], frame["revision"], frame["view"]) == (asset, revision, view)
    assert (frame["width"], frame["height"]) == (1000, 700)
    assert re.fullmatch("[0-9a-f]{64}", frame["projectionId"])
    n = np.array(NORMALS[view])
    right = np.array(frame["right"])
    up = np.array(frame["up"])
    # Independent expected handed basis for the six existing VTK orthographic cameras.
    up_hint = np.array([0, 0, -1] if view in ("top", "bottom") else [0, 1, 0])
    expected_right = np.cross(up_hint, n)
    expected_up = np.cross(n, expected_right)
    assert right == pytest.approx(expected_right, abs=1e-9)
    assert up == pytest.approx(expected_up, abs=1e-9)
    lo, hi, c = [np.asarray(frame[k], float) for k in ("boundsMinM", "boundsMaxM", "centerM")]
    assert np.isfinite([*lo, *hi, *c, frame["spanM"], frame["depthMaxMm"]]).all()
    assert (hi > lo).all()
    assert frame["depthMaxMm"] == pytest.approx(
        float(np.dot(hi - lo, abs(n)) * 1000), abs=0.001
    )
    assert c == pytest.approx((lo + hi) / 2, abs=1e-6)
    corners = np.asarray(list(itertools.product(*zip(lo, hi))))
    xy = np.column_stack(
        (
            500 + (corners - c) @ right * 700 / frame["spanM"],
            350 - (corners - c) @ up * 700 / frame["spanM"],
        )
    )
    expected = [*xy.min(axis=0), *xy.max(axis=0)]
    image = png(frame["imagePng"])
    measured = bounds(image[:, :, 3] > 127)
    assert measured == pytest.approx(expected, abs=2.5), (view, measured, expected)
    return image


def geometric_area(raw):
    scene = trimesh.load_scene(
        io.BytesIO(raw), file_type="glb", process=False, allow_remote=False
    )
    meshes = scene.dump()
    return float(sum(g.area for g in meshes))


def selection_area_m2(frame, selection):
    # Independent analytic formula; ellipse approximation bounded by one-pixel tessellation.
    sx, sy = frame["spanM"] * 1000 / 700, frame["spanM"]
    if selection["shape"] == "polygon":
        p = np.asarray(selection["points"]) * [sx, sy]
        return (
            abs(
                float(
                    np.dot(p[:, 0], np.roll(p[:, 1], -1))
                    - np.dot(p[:, 1], np.roll(p[:, 0], -1))
                )
            )
            / 2
        )
    u0, v0, u1, v1 = selection["bbox"]
    area = (u1 - u0) * sx * (v1 - v0) * sy
    return area * (np.pi / 4 if selection["shape"] == "ellipse" else 1)


@pytest.mark.skipif(
    os.getenv("WORKSHOP_GLBCUT_E2E") != "1" or not all(os.getenv(k) for k in REQ),
    reason="Must explicitly request disposable local native stack",
)
def test_surface_prism_v2_actual_qa():
    api_root = Path(__file__).resolve().parents[1]
    url = make_url(os.environ["WORKSHOP_V23_TEST_DSN"])
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert url.host in ("127.0.0.1", "::1")
    for origin in (endpoint, render_url):
        assert urlsplit(origin).hostname in ("127.0.0.1", "::1")
    suffix = uuid4().hex
    dbname = "test_cut_v2_qa_" + suffix
    bucket = "workshop-cut-v2-qa-" + suffix
    admin_dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    dsn = url.set(drivername="postgresql", database=dbname).render_as_string(
        hide_password=False
    )
    workspace, foreign_ws = uuid4(), uuid4()
    team, foreign_team = "CUT-QA-" + suffix[:10], "OTHER-" + suffix[:10]
    owner, foreign, admin = "cut_owner", "cut_other", "cut_admin"
    owner_token, foreign_token, admin_token = uuid4().hex, uuid4().hex, uuid4().hex
    cfg = dict(
        endpoint=endpoint,
        access_key=os.environ["WORKSHOP_V23_TEST_S3_USER"],
        secret_key=os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        region="us-east-1",
        allow_loopback_http=True,
    )
    s3 = sdk_client(**cfg, limits=S3Limits())
    created_db = created_bucket = False
    proof = {
        "sixViews": [],
        "savedShapes": [],
        "rejected": [],
        "sourceNotMutated": False,
        "immutableAssemblyPins": False,
        "concurrentApplyOnce": False,
        "featureFlagOff": False,
    }

    def bytes_of(desc):
        res = s3.get_object(Bucket=bucket, Key=desc["key"])
        with res["Body"] as stream:
            raw = stream.read()
        assert len(raw) == desc["bytes"] and hashlib.sha256(raw).hexdigest() == desc["sha256"]
        return raw

    with psycopg.connect(admin_dsn, autocommit=True) as pg:
        try:
            pg.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
            created_db = True
            env = {
                **os.environ,
                "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
                "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            env.pop("WORKSHOP_DATABASE_CA_FILE", None)
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=api_root,
                env=env,
                timeout=90,
                check=True,
            )
            with psycopg.connect(dsn) as conn:
                conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(%s,1,'fixture')",(admin,))
                for ws, t, m in ((workspace, team, owner), (foreign_ws, foreign_team, foreign)):
                    conn.execute(
                        "INSERT INTO workbench.team_workspaces(update_nt,id,official_team_id,team_name,members) VALUES('fixture',%s,%s,'Disposable QA workspace',jsonb_build_array(jsonb_build_object('nt',%s::text,'username',NULL)))",
                        (ws, t, m),
                    )
            s3.create_bucket(Bucket=bucket)
            created_bucket = True
            db = V23Database(dsn, allow_local_plaintext=True)
            store = V23ObjectStore.configure(**cfg, bucket=bucket)
            transport = httpx.Client(timeout=45, trust_env=False)
            renderer = PostRenderClient(
                transport,
                origin=render_url,
                token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
                canonical=True,
                strict=True,
                hard_deadline=True,
            )

            async def verify(token):
                if token == owner_token:
                    return OfficialClaims(owner, "fixture:" + owner)
                if token == foreign_token:
                    return OfficialClaims(foreign, "fixture:" + foreign)
                if token == admin_token:
                    return OfficialClaims(admin, "fixture:" + admin)
                return None

            identity = OfficialIdentityAdapter(db, verify)
            generation = GenerationV23Service(db, store, text_enabled=True)
            app = create_v23_app(
                db,
                origin="http://127.0.0.1",
                identity=identity,
                routers=[
                    generation_v23_router(generation, identity_dependency(identity)),
                    create_metadata_router(db, identity, store, surface_cut_enabled=True),
                    create_editor_router(db, identity, store, renderer, seven_views=True),
                    create_surface_cut_router(db, identity, store, renderer, enabled=True),
                ],
                resources=(store, SyncClientResource(transport)),
            )
            owner_headers = {"Authorization": "Bearer " + owner_token}
            admin_headers = {
                "Authorization": "Bearer " + admin_token,
                "X-Workspace-Id": str(workspace),
            }
            foreign_headers = {"Authorization": "Bearer " + foreign_token}

            def snapshot(asset):
                with psycopg.connect(dsn) as conn:
                    r = conn.execute(
                        "SELECT revision,file_manifest FROM workbench.assets WHERE id=%s",
                        (asset,),
                    ).fetchone()
                    return r

            def intent_count(asset):
                with psycopg.connect(dsn) as conn:
                    return conn.execute(
                        "SELECT count(*) FROM workbench.surface_cut_intents WHERE asset_id=%s",
                        (asset,),
                    ).fetchone()[0]

            with TestClient(app) as client:

                def post(path, body, headers=owner_headers, code=0):
                    r = client.post("/api/workbench/v1/" + path, headers=headers, json=body)
                    j = r.json()
                    expected = {code} if isinstance(code, int) else set(code)
                    assert j["code"] in expected, (path, r.status_code, r.text[:250], expected)
                    assert r.headers["cache-control"] == "private, no-store"
                    if j["code"] == 0:
                        assert r.status_code == 200
                    return j["data"]

                # Authenticated exact source frame, untrusted geometry never sent to browser.
                mesh = trimesh.creation.box(extents=[0.2, 0.1, 0.08])
                palette = np.array(
                    [
                        [100, 155, 210, 255],
                        [55, 80, 120, 255],
                        [180, 180, 184, 255],
                        [214, 220, 227, 255],
                        [92, 130, 174, 255],
                        [160, 185, 208, 255],
                    ],
                    dtype=np.uint8,
                )
                axes = np.argmax(np.abs(mesh.face_normals), axis=1)
                signs = (mesh.face_normals[np.arange(len(axes)), axes] < 0).astype(int)
                # Explicit vertices at each face preserve discontinuous colors without scipy face-to-vertex conversion.
                colors = np.repeat(palette[axes * 2 + signs], 3, axis=0)
                verts = mesh.vertices[mesh.faces].reshape(-1, 3)
                mesh = trimesh.Trimesh(
                    vertices=verts,
                    faces=np.arange(len(verts)).reshape(-1, 3),
                    vertex_colors=colors,
                    process=False,
                )
                source = mesh.export(file_type="glb")

                def generate(name):
                    return client.portal.call(
                        lambda: create_generated_box(
                            app,
                            db,
                            generation,
                            store,
                            renderer,
                            source,
                            owner_headers,
                            name=name,
                        )
                    )

                asset = generate("QA rectangle calibrated box")
                opened = post("editor/open", {"assetId": asset})
                scene = opened["scene"]
                scene["instances"][0]["dimensionsMm"] = [240, 150, 96]
                rev = post(
                    "editor/save",
                    {
                        "kind": "single",
                        "id": asset,
                        "expectedRevision": 0,
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )["revision"]
                target = dict(assetId=asset, expectedRevision=rev)
                original = snapshot(asset)
                raw = bytes_of(original[1]["model"])
                assert original[0] == rev and intent_count(asset) == 0
                # Create second asset pin before replacing original model.
                scene = post("editor/open", {"assetId": asset})["scene"]
                scene["instances"].append(
                    {**scene["instances"][0], "id": uuid4().hex, "positionMm": [300, 0, 0]}
                )
                assembly = post(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "name": "QA pinned boxes",
                        "requestId": str(uuid4()),
                        "scene": scene,
                    },
                )
                with psycopg.connect(dsn) as conn:
                    pins = conn.execute(
                        "SELECT assembly_dependencies FROM workbench.assets WHERE id=%s",
                        (assembly["id"],),
                    ).fetchone()[0]
                assert pins and all(bytes_of(pin) == raw for pin in pins)

                def base_recipe(with_target, frame, shape, through=True, review=None):
                    return {
                        **with_target,
                        "selectionView": frame["view"],
                        "projectionId": frame["projectionId"],
                        "selection": pixels_for(frame, shape),
                        "depthMm": frame["depthMaxMm"] * (1 if through else 0.25),
                        "through": through,
                        "view": review or frame["view"],
                    }

                hashes = set()
                frames = {}
                for view in VIEWS6:
                    frame = post("editor/surface-cut-source", {**target, "view": view})
                    check_frame(frame, asset, rev, view)
                    assert frame["projectionId"] not in hashes
                    hashes.add(frame["projectionId"])
                    frames[view] = frame
                    repeated = post("editor/surface-cut-source", {**target, "view": view})
                    assert repeated == frame
                    assert snapshot(asset) == original and intent_count(asset) == 0
                    recipe = base_recipe(target, frame, "rectangle", through=True)
                    result = post("editor/surface-cut-preview", recipe)
                    assert set(result) == PREVIEW_KEYS
                    before, after = png(result["sourcePreviewPng"]), png(result["previewPng"])
                    assert np.array_equal(before, png(frame["imagePng"]))
                    removed = (before[:, :, 3] > 127) & (after[:, :, 3] < 127)
                    assert bounds(removed) == pytest.approx(
                        measured_selection_bbox(recipe["selection"]), abs=3
                    )
                    assert snapshot(asset) == original
                    post(
                        "editor/surface-cut-cancel",
                        {**target, "previewId": result["previewId"]},
                    )
                    assert intent_count(asset) == 0
                    proof["sixViews"].append(
                        {
                            "view": view,
                            "removedPixels": int(removed.sum()),
                            "pixelBounds": bounds(removed),
                        }
                    )
                proof["sourceNotMutated"] = True
                # Wrong camera identity, stale revision, malformed contour, invalid ranges,
                # unknown/injected camera pose and origin-crossing scopes must fail closed.
                good = base_recipe(target, frames["front"], "rectangle", through=True)
                l0, t0, r0, b0 = bounds(png(frames["front"]["imagePng"])[:, :, 3] > 127)
                outer_trim = {
                    **good,
                    "selection": {
                        "shape": "rectangle",
                        "bbox": [
                            max(0, l0 - 3) / 1000,
                            max(0, t0 - 3) / 700,
                            (l0 + (r0 - l0) * 0.1) / 1000,
                            min(700, b0 + 3) / 700,
                        ],
                    },
                }
                bad = [
                    (outer_trim, 422, "outer extrema change anchor"),
                    ({**good, "projectionId": "0" * 64}, 422, "wrong projection hash"),
                    (
                        {**good, "selectionView": "back"},
                        422,
                        "projection mismatches selection view",
                    ),
                    ({**good, "expectedRevision": rev + 1}, 409, "stale revision"),
                    (
                        {
                            **good,
                            "selection": {"shape": "rectangle", "bbox": [0.7, 0.3, 0.1, 0.5]},
                        },
                        422,
                        "reversed rectangle",
                    ),
                    (
                        {**good, "selection": {"shape": "ellipse", "bbox": [0, 0.3, 0, 0.5]}},
                        422,
                        "zero ellipse",
                    ),
                    (
                        {
                            **good,
                            "selection": {
                                "shape": "polygon",
                                "points": [[0.4, 0.3], [0.6, 0.7], [0.4, 0.7], [0.6, 0.3]],
                            },
                        },
                        422,
                        "bowtie",
                    ),
                    (
                        {
                            **good,
                            "selection": {
                                "shape": "polygon",
                                "points": [[0.4, 0.3], [0.6, 0.3], [0.4, 0.3]],
                            },
                        },
                        422,
                        "duplicate vertex",
                    ),
                    (
                        {
                            **good,
                            "selection": {
                                "shape": "polygon",
                                "points": [[i / 100, 0.5] for i in range(65)],
                            },
                        },
                        422,
                        ">64 vertices",
                    ),
                    ({**good, "depthMm": 0}, 422, "zero depth"),
                    ({**good, "depthMm": frames["front"]["depthMaxMm"] + 1}, 422, "over-depth"),
                    (
                        {**good, "depthMm": frames["front"]["depthMaxMm"] * 0.5},
                        422,
                        "through depth inconsistent",
                    ),
                    ({**good, "through": "true"}, 422, "non-boolean through"),
                    ({**good, "camera": {"spoof": True}}, 422, "client projection injection"),
                    (
                        {
                            **good,
                            "selection": {"shape": "rectangle", "bbox": [0, 0, 0.05, 0.05]},
                        },
                        422,
                        "no intersection",
                    ),
                ]
                for body, code, label in bad:
                    post("editor/surface-cut-preview", body, code=code)
                    assert snapshot(asset) == original and intent_count(asset) == 0
                    proof["rejected"].append(label)
                for body, head, code, label in [
                    ({**target, "view": "iso"}, owner_headers, 422, "iso not source view"),
                    (
                        {**target, "view": "front", "centerM": [0, 0, 0]},
                        owner_headers,
                        422,
                        "source pose injection",
                    ),
                    (
                        {**target, "view": "front", "expectedRevision": rev + 1},
                        owner_headers,
                        409,
                        "source stale",
                    ),
                    (
                        {**target, "view": "front"},
                        foreign_headers,
                        (403, 404),
                        "cross workspace",
                    ),
                    ({**target, "view": "front"}, {}, (401, 403), "no token"),
                    (
                        {**target, "view": "front"},
                        {"Authorization": "Bearer " + admin_token},
                        (403, 404),
                        "no Admin workspace scope",
                    ),
                ]:
                    post("editor/surface-cut-source", body, headers=head, code=code)
                    proof["rejected"].append(label)
                assert snapshot(asset) == original and intent_count(asset) == 0
                post(
                    "editor/surface-cut-preview", good, headers=foreign_headers, code=(403, 404)
                )
                # Mixed-version fields must never silently select legacy interpretation.
                post(
                    "editor/surface-cut-preview",
                    {**good, "cutterMinM": [0, 0, 0], "cutterMaxM": [1, 1, 1]},
                    code=422,
                )

                # Feature-off valid calls must fail without hitting Render or persisting anything.
                async def disabled_checks():
                    off = create_v23_app(
                        db,
                        origin="http://127.0.0.1",
                        identity=identity,
                        routers=[
                            create_surface_cut_router(
                                db, identity, store, renderer, enabled=False
                            )
                        ],
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=off), base_url="http://127.0.0.1"
                    ) as a:
                        for path, body in [
                            ("surface-cut-source", {**target, "view": "front"}),
                            ("surface-cut-preview", good),
                        ]:
                            r = await a.post(
                                "/api/workbench/v1/editor/" + path, headers=owner_headers, json=body
                            )
                            assert r.json()["code"] == 404, (path, r.status_code, r.text[:250])

                client.portal.call(disabled_checks)
                proof["featureFlagOff"] = True
                # Shallow rectangle; through ellipse and concave polygon using actual saved GLB
                # and independent analytic area. Each fresh model is separately calibrated or authored.
                for shape, through in (
                    ("rectangle", False),
                    ("ellipse", True),
                    ("polygon", True),
                ):
                    if shape == "rectangle":
                        a, t, o, frame = asset, target, original, frames["front"]
                        head = admin_headers
                    else:
                        a = generate("QA " + shape)
                        t = dict(assetId=a, expectedRevision=0)
                        o = snapshot(a)
                        frame = post("editor/surface-cut-source", {**t, "view": "front"})
                        check_frame(frame, a, 0, "front")
                        head = owner_headers
                    original_raw = bytes_of(o[1]["model"])
                    recipe = base_recipe(
                        t, frame, shape, through=through, review="front" if through else "iso"
                    )
                    result = post("editor/surface-cut-preview", recipe, headers=head)
                    assert set(result) == PREVIEW_KEYS
                    pixel_changed = not np.array_equal(
                        png(result["sourcePreviewPng"]), png(result["previewPng"])
                    )
                    if through:
                        assert pixel_changed  # A shallow uniform-color box may look identical; verify actual geometry below.
                    assert snapshot(a) == o
                    request = {**t, "previewId": result["previewId"], "requestId": str(uuid4())}
                    if shape == "rectangle":
                        # Superseding receipt is unusable; actor scope and same request replay are fenced.
                        second = post("editor/surface-cut-preview", recipe, headers=head)
                        post("editor/surface-cut-apply", request, headers=head, code=409)
                        request = {
                            **t,
                            "previewId": second["previewId"],
                            "requestId": str(uuid4()),
                        }
                        post(
                            "editor/surface-cut-apply", request, headers=owner_headers, code=409
                        )

                        def apply_once():
                            r = client.post(
                                "/api/workbench/v1/editor/surface-cut-apply", headers=head, json=request
                            )
                            return r.json()

                        with ThreadPoolExecutor(max_workers=2) as pool:
                            responses = list(pool.map(lambda _: apply_once(), range(2)))
                        assert {r["code"] for r in responses} <= {0, 409} and any(
                            r["code"] == 0 for r in responses
                        )
                        saved = next(r["data"] for r in responses if r["code"] == 0)
                        proof["concurrentApplyOnce"] = True
                    else:
                        saved = post("editor/surface-cut-apply", request, headers=head)
                    assert saved == dict(id=a, revision=t["expectedRevision"] + 1)
                    assert post("editor/surface-cut-apply", request, headers=head) == saved
                    nr, manifest = snapshot(a)
                    assert nr == saved["revision"] and intent_count(a) == 0
                    new_raw = bytes_of(manifest["model"])
                    assert new_raw.startswith(b"glTF") and new_raw != original_raw
                    assert bytes_of(o[1]["model"]) == original_raw
                    expected_removed = selection_area_m2(frame, recipe["selection"]) * (
                        2 if through else 1
                    )
                    actual_removed = geometric_area(original_raw) - geometric_area(new_raw)
                    assert actual_removed == pytest.approx(
                        expected_removed, rel=0.025, abs=1e-7
                    ), (shape, actual_removed, expected_removed)
                    for view in VIEWS:
                        image = bytes_of(manifest[view])
                        with Image.open(io.BytesIO(image)) as im:
                            assert im.format == "PNG" and im.size == (512, 360)
                            im.load()
                    post(
                        "editor/surface-cut-source",
                        {**t, "view": "front"},
                        headers=head,
                        code=409,
                    )
                    with psycopg.connect(dsn) as conn:
                        assert conn.execute(
                            "SELECT state,previous_revision FROM workbench.asset_write_ops WHERE asset_id=%s AND request_id=%s",
                            (a, request["requestId"]),
                        ).fetchone() == ("done", t["expectedRevision"])
                    proof["savedShapes"].append(
                        dict(
                            shape=shape,
                            through=through,
                            oldRevision=t["expectedRevision"],
                            newRevision=nr,
                            removedM2=actual_removed,
                            expectedM2=expected_removed,
                            sourceFaces=result["sourceFaces"],
                            resultFaces=result["resultFaces"],
                            savedSevenPNG=len(VIEWS),
                            modelSHAChanged=True,
                            pixelChanged=pixel_changed,
                        )
                    )
                with psycopg.connect(dsn) as conn:
                    assert (
                        conn.execute(
                            "SELECT assembly_dependencies FROM workbench.assets WHERE id=%s",
                            (assembly["id"],),
                        ).fetchone()[0]
                        == pins
                    )
                assert all(bytes_of(pin) == raw for pin in pins)
                proof["immutableAssemblyPins"] = True
                report = os.getenv("WORKSHOP_CUT_QA_API_EVIDENCE")
                if report:
                    with Path(report).open("x", encoding="utf-8") as out:
                        json.dump(proof, out, indent=2)
        finally:
            if created_bucket:
                for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                    for obj in page.get("Contents", []):
                        s3.delete_object(Bucket=bucket, Key=obj["Key"])
                s3.delete_bucket(Bucket=bucket)
            s3.close()
            if created_db:
                pg.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(dbname))
                )
