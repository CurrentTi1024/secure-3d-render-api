"""Disposable Workbench integration pressure test. Copy into API scripts/.

Run against local PostgreSQL, S3-compatible HTTP and actual Render.
Set PRESSURE_PG, PRESSURE_S3, PRESSURE_S3_USER, PRESSURE_S3_PASSWORD,
PRESSURE_RENDER, PRESSURE_RENDER_TOKEN, PRESSURE_RENDER_PID,
PRESSURE_API_PORT. Explicit loopback only. Requires runtime dependencies +
trimesh numpy Pillow py7zr psutil. Use --heavy for 100k/500k/~1M/>1.5M faces.
Always saves JSON after each phase; do not point to production.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import io
import itertools
import json
import os
import statistics
import struct
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import numpy as np
import psutil
import psycopg
import py7zr
import trimesh
from PIL import Image
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url
from workshop_api.app import create_workbench_app
from workshop_api.bootstrap import SyncClientResource
from workshop_api.db import WorkbenchDatabase
from workshop_api.object_store import S3Limits, WorkbenchObjectStore, sdk_client
from workshop_api.platform.editor import ASSET_NS, _id, create_editor_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.render_client_v1 import PostRenderClient

ROOT = Path(__file__).resolve().parents[1]
ACTOR = {"TEAM1": "one", "TEAM2": "two", "admin": "admin"}
VIEWS = {"front", "back", "left", "right", "top", "bottom", "iso"}
ENV = os.environ


def loopback(url):
    if urlsplit(url).hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("Refusing non-loopback endpoint")
    return url


def s3config():
    return {
        "endpoint": loopback(ENV["PRESSURE_S3"]),
        "access_key": ENV["PRESSURE_S3_USER"],
        "secret_key": ENV["PRESSURE_S3_PASSWORD"],
        "region": "us-east-1",
        "allow_loopback_http": True,
    }


def server():
    import uvicorn

    dsn = loopback(ENV["PRESSURE_FIXTURE_DSN"])
    db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
    store = WorkbenchObjectStore.configure(**s3config(), bucket=ENV["PRESSURE_BUCKET"])

    class FaultStore:
        def __getattr__(self, name):
            return getattr(store, name)

        async def put_bytes(self, bucket, key, data, mime):
            fault = ENV.get("PRESSURE_FAIL_ASSET")
            if fault and fault in key.split("/") and key.endswith("/previews/left.png"):
                raise OSError("synthetic PUT fault")
            return await store.put_bytes(bucket, key, data, mime)

    async def verifier(token):
        actor = token.removeprefix("fixture-")
        if token.startswith("fixture-") and actor in ACTOR.values():
            return OfficialClaims(actor, "fixture:" + actor)
        return None

    identity = OfficialIdentityAdapter(db, verifier)
    native = httpx.Client(timeout=90, trust_env=False)
    renderer = PostRenderClient(
        native,
        origin=loopback(ENV["PRESSURE_RENDER"]),
        token=ENV["PRESSURE_RENDER_TOKEN"],
        canonical=True,
        strict=True,
    )
    app = create_workbench_app(
        db,
        origin="http://127.0.0.1",
        identity=identity,
        routers=[
            create_metadata_router(db, identity, FaultStore()),
            create_editor_router(
                db, identity, FaultStore(), renderer, seven_views=True
            ),
        ],
        resources=(store, SyncClientResource(native)),
    )
    uvicorn.run(
        app, host="127.0.0.1", port=int(ENV["PRESSURE_API_PORT"]), log_level="warning"
    )


def modify(data, optional=True, required=False, external=False):
    _, _, _, size, _ = struct.unpack_from("<4sIII4s", data)
    meta = json.loads(data[20 : 20 + size])
    if optional:
        if not meta.get("materials"):
            meta["materials"] = [
                {"pbrMetallicRoughness": {"baseColorFactor": [0.4, 0.7, 0.9, 1]}}
            ]
            for mesh in meta["meshes"]:
                for p in mesh["primitives"]:
                    p["material"] = 0
        meta["materials"][0]["extensions"] = {
            "KHR_materials_specular": {"specularFactor": 0.5}
        }
        meta["extensionsUsed"] = ["KHR_materials_specular"]
        if required:
            meta["extensionsRequired"] = ["KHR_materials_specular"]
    if external:
        meta["buffers"][0]["uri"] = "https://example.invalid/mesh.bin"
    raw = json.dumps(meta, separators=(",", ":")).encode()
    raw += b" " * (-len(raw) % 4)
    tail = data[20 + size :]
    return (
        struct.pack(
            "<4sIII4s", b"glTF", 2, 20 + len(raw) + len(tail), len(raw), b"JSON"
        )
        + raw
        + tail
    )


def package(files, seven=False):
    out = io.BytesIO()
    if seven:
        with py7zr.SevenZipFile(out, "w") as z:
            for k, v in files.items():
                z.writestr(v, k)
    else:
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for k, v in files.items():
                z.writestr(k, v)
    return out.getvalue()


def robot(mesh=None):
    geom = (
        '<box size=".15 .14 .12"/>'
        if not mesh
        else f'<mesh filename="package://kit/meshes/{mesh}"/>'
    )
    collision = (
        ""
        if not mesh
        else '<collision><geometry><mesh filename="package://kit/meshes/body.stl"/></geometry></collision>'
    )
    return f"""<robot name="fixture"><link name="base"><visual><geometry><box size=".1 .1 .1"/></geometry></visual></link>
    <link name="arm"><visual><geometry>{geom}</geometry></visual>{collision}</link>
    <link name="grip"><visual><geometry><box size=".03 .02 .05"/></geometry></visual></link>
    <joint name="rotate" type="revolute"><parent link="base"/><child link="arm"/><origin xyz=".1 0 .1"/><axis xyz="0 0 1"/><limit lower="-1" upper="1" effort="1" velocity="1"/></joint>
    <joint name="extend" type="prismatic"><parent link="arm"/><child link="grip"/><origin xyz=".15 0 0"/><axis xyz="1 0 0"/><limit lower="0" upper=".04" effort="1" velocity="1"/></joint></robot>""".encode()


def dae():
    return b"""<?xml version="1.0" encoding="utf-8"?><COLLADA xmlns="http://www.collada.org/2005/11/COLLADASchema" version="1.4.1"><asset><unit meter="1"/><up_axis>Z_UP</up_axis></asset>
    <library_geometries><geometry id="g"><mesh><source id="p"><float_array id="p-array" count="12">0 0 0 .12 0 0 0 .08 0 0 0 .1</float_array>
    <technique_common><accessor source="#p-array" count="4" stride="3"><param name="X" type="float"/><param name="Y" type="float"/><param name="Z" type="float"/></accessor></technique_common></source>
    <vertices id="v"><input semantic="POSITION" source="#p"/></vertices><triangles count="4"><input semantic="VERTEX" source="#v" offset="0"/><p>0 2 1 0 1 3 1 2 3 2 0 3</p></triangles></mesh></geometry></library_geometries>
    <library_visual_scenes><visual_scene id="scene"><node id="part"><instance_geometry url="#g"/></node></visual_scene></library_visual_scenes><scene><instance_visual_scene url="#scene"/></scene></COLLADA>"""


def textured():
    scene = trimesh.Scene()
    m = trimesh.creation.box(extents=(0.02, 0.03, 0.04))
    m.visual.vertex_colors = [255, 10, 20, 255]
    scene.add_geometry(m, node_name="bracket")
    m = trimesh.creation.box(extents=(0.03, 0.04, 0.05))
    texture = Image.new("RGB", (128, 128), (13, 100, 240))
    for i in range(128):
        for j in range(128):
            if (i // 16 + j // 16) % 2:
                texture.putpixel((i, j), (230, 170, 19))
    m.visual = trimesh.visual.TextureVisuals(
        uv=np.tile([[0.0, 0.0], [0.0, 1.0], [1.0, 0.0], [1.0, 1.0]], (2, 1)),
        material=trimesh.visual.material.PBRMaterial(baseColorTexture=texture),
    )
    scene.add_geometry(
        m,
        node_name="label",
        transform=trimesh.transformations.translation_matrix([0, 0, 0.16]),
    )
    return modify(scene.export(file_type="glb"))


def cases():
    glb = trimesh.creation.box(extents=(0.14, 0.12, 0.1)).export(file_type="glb")
    stl = trimesh.creation.box(extents=(0.14, 0.12, 0.1)).export(file_type="stl")
    opt = modify(glb)
    mixed = {
        "kit/robot.URDF": robot("body.GLB"),
        "kit/meshes/body.GLB": opt,
        "kit/meshes/body.stl": stl,
    }
    zipped = package(mixed)
    tex = textured()
    return [
        ("glb", "box.GLB", glb, 0),
        ("optional-glb", "optional.GLB", opt, 0),
        ("primitive-urdf", "robot.URDF", robot(), 0),
        ("mixed-zip-uppercase", "UR5.ZIP", zipped, 0),
        ("mixed-7z", "UR5.7Z", package(mixed, True), 0),
        (
            "stl-visual",
            "robot.zip",
            package({"kit/robot.urdf": robot("body.stl"), "kit/meshes/body.stl": stl}),
            0,
        ),
        (
            "dae-visual",
            "robot.zip",
            package(
                {
                    "kit/robot.urdf": robot("body.DAE"),
                    "kit/meshes/body.DAE": dae(),
                    "kit/meshes/body.stl": stl,
                }
            ),
            0,
        ),
        ("textured-glb", "texture.GLB", tex, 0),
        (
            "textured-mixed",
            "texture.ZIP",
            package({**mixed, "kit/meshes/body.GLB": tex}),
            0,
        ),
        ("required-extension", "bad.glb", modify(glb, required=True), 422),
        ("external-glb", "bad.glb", modify(glb, optional=False, external=True), 422),
        ("truncated-glb", "bad.glb", glb[:-1], 422),
        ("path-traversal", "bad.zip", package({**mixed, "../outside.txt": b"x"}), 422),
        (
            "missing-mesh",
            "bad.zip",
            package({"kit/robot.urdf": robot("missing.GLB")}),
            422,
        ),
        (
            "external-urdf-uri",
            "bad.urdf",
            robot("body.GLB").replace(
                b"package://kit/meshes/body.GLB", b"https://example.invalid/mesh.glb"
            ),
            422,
        ),
        ("truncated-archive", "bad.zip", zipped[:-5], 422),
        ("invalid-bytes", "bad.glb", b"not a model", 422),
    ]


def dense(n):
    x, y = np.meshgrid(np.linspace(-0.3, 0.3, n + 1), np.linspace(-0.3, 0.3, n + 1))
    vertices = np.stack(
        (x, y, 0.02 * np.cos(20 * x) * np.sin(20 * y)), axis=-1
    ).reshape(-1, 3)
    a = (
        np.arange((n + 1) ** 2, dtype=np.int32)
        .reshape(n + 1, n + 1)[:-1, :-1]
        .flatten()
    )
    faces = np.concatenate(
        [
            np.stack((a, a + 1, a + n + 1), axis=1),
            np.stack((a + 1, a + n + 2, a + n + 1), axis=1),
        ]
    )
    return trimesh.Trimesh(vertices=vertices, faces=faces, process=False).export(
        file_type="glb"
    )


class Sampler:
    def __init__(self, procs):
        self.procs = {k: psutil.Process(v) for k, v in procs.items()}
        self.done = threading.Event()
        self.rows = []

    def once(self):
        row = {"t": time.monotonic()}
        for k, p in self.procs.items():
            try:
                group = [p, *p.children(recursive=True)]
                row[k] = (
                    sum(x.memory_info().rss for x in group),
                    sum(x.cpu_times().user + x.cpu_times().system for x in group),
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        self.rows.append(row)

    def loop(self):
        while not self.done.wait(0.1):
            self.once()

    def __enter__(self):
        self.once()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.done.set()
        self.thread.join()
        self.once()

    def metrics(self):
        output = {}
        for k in self.procs:
            points = [(r["t"], *r[k]) for r in self.rows if k in r]
            if len(points) < 2:
                continue
            seconds = points[-1][0] - points[0][0]
            cpu = points[-1][2] - points[0][2]
            output[k] = {
                "baseline_rss_MiB": round(points[0][1] / 2**20, 2),
                "peak_rss_MiB": round(max(v[1] for v in points) / 2**20, 2),
                "cpu_seconds": round(cpu, 3),
                "cpu_mean_cores": round(cpu / max(seconds, 0.001), 3),
                "sampled_peak_cores": round(
                    max(
                        (
                            max(0, (b[2] - a[2]) / (b[0] - a[0]))
                            for a, b in itertools.pairwise(points)
                            if b[0] > a[0]
                        ),
                        default=0,
                    ),
                    3,
                ),
            }
        return output


def run(path, heavy):
    root = make_url(loopback(ENV["PRESSURE_PG"]))
    slug = uuid.uuid4().hex
    dbname = "test_import_pressure_" + slug
    bucket = "workbench-pressure-" + slug
    dsn = root.set(database=dbname).render_as_string(hide_password=False)
    rootdsn = root.render_as_string(hide_password=False)
    vendor, category, fail_req = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    fail_target = _id(ASSET_NS, "team", "TEAM1", "one", str(fail_req))
    s3 = sdk_client(**s3config(), limits=S3Limits())
    proc = None
    created_db = False
    created_bucket = False
    endpoint = "http://127.0.0.1:" + ENV["PRESSURE_API_PORT"]
    render_pid = int(ENV["PRESSURE_RENDER_PID"])
    results = {
        "scope": "isolated real PostgreSQL/native Render/HTTP S3; fixture auth",
        "render_cpu_affinity": psutil.Process(render_pid).cpu_affinity(),
        "cases": [],
        "pressure": [],
        "dense": [],
    }

    def checkpoint():
        Path(path).write_text(json.dumps(results, indent=2), encoding="utf-8")

    def call(route, team, **kwargs):
        started = time.monotonic()
        try:
            r = httpx.post(
                endpoint + "/api/workbench/v1/" + route,
                headers={"Authorization": "Bearer fixture-" + ACTOR[team]},
                timeout=180,
                trust_env=False,
                **kwargs,
            )
            b = r.json()
            return {
                "http": r.status_code,
                "code": b["code"],
                "message": b["message"],
                "data": b.get("data"),
                "seconds": round(time.monotonic() - started, 4),
            }
        except (httpx.HTTPError, ValueError) as e:
            return {
                "http": 0,
                "code": -1,
                "message": type(e).__name__,
                "seconds": round(time.monotonic() - started, 4),
            }

    def upload(route, team, label, filename, data, rid=None):
        fields = {
            "requestId": str(rid or uuid.uuid4()),
            "name": label,
            "mediaSha256": hashlib.sha256(data).hexdigest(),
        }
        fields.update(
            {"kind": "single"}
            if route == "asset/import"
            else {"vendorId": str(vendor), "categoryId": str(category)}
        )
        return call(
            route,
            team,
            data=fields,
            files={"file": (filename, data, "application/octet-stream")},
        )

    def batch(tasks, concurrency):
        started = time.monotonic()
        with Sampler(procs) as m, cf.ThreadPoolExecutor(max_workers=concurrency) as e:
            replies = list(e.map(lambda x: upload(*x), tasks))
        elapsed = time.monotonic() - started
        lat = sorted(r["seconds"] for r in replies)
        ok = sum(r["code"] == 0 for r in replies)
        return {
            "elapsed": elapsed,
            "offered_rps": len(replies) / elapsed,
            "successful_rps": ok / elapsed,
            "p50_seconds": statistics.median(lat),
            "p95_seconds": lat[min(len(lat) - 1, int(np.ceil(len(lat) * 0.95)) - 1)],
            "codes": {
                str(c): sum(r["code"] == c for r in replies)
                for c in {r["code"] for r in replies}
            },
            "individual": replies,
            "resources": m.metrics(),
        }

    try:
        with psycopg.connect(rootdsn, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
            created_db = True
        s3.create_bucket(Bucket=bucket)
        created_bucket = True
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            check=True,
            timeout=90,
            env={
                **ENV,
                "WORKSHOP_MIGRATION_DATABASE_URL": dsn,
                "WORKSHOP_MIGRATION_LOCAL_PLAINTEXT": "1",
            },
        )
        with psycopg.connect(dsn) as conn:
            conn.execute("""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by) VALUES
                ('TEAM1','One','[{"nt":"one","username":"One"}]','fixture'),('TEAM2','Two','[{"nt":"two","username":"Two"}]','fixture')""")
            conn.execute(
                "INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES('admin','admin',0,'fixture')"
            )
            conn.execute(
                """INSERT INTO workbench.common_configs(id,config_group,config_key,config_value,updated_by) VALUES
                (%s,'vendor','pressure-vendor','"Pressure Vendor"','fixture'),(%s,'category','pressure-arm','"Arm"','fixture')""",
                (vendor, category),
            )
        with Path(path).with_suffix(".api.log").open("w") as log:
            proc = subprocess.Popen(
                [sys.executable, __file__, "--serve"],
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                env={
                    **ENV,
                    "PRESSURE_FIXTURE_DSN": dsn,
                    "PRESSURE_BUCKET": bucket,
                    "PRESSURE_FAIL_ASSET": str(fail_target),
                },
            )
            for _ in range(100):
                if call("access/context", "TEAM1", json={})["code"] == 0:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("Fixture API did not start")
            procs = {"api": proc.pid, "render": render_pid}
            fixture = cases()
            raw = fixture[1][2]
            zipped = fixture[3][2]
            for route, team in (("asset/import", "TEAM1"), ("library/upload", "admin")):
                for label, filename, data, want in [
                    *fixture,
                    ("size+1", "large.GLB", b"x" * (32 * 2**20 + 1), 413),
                ]:
                    with Sampler(procs) as m:
                        result = upload(route, team, label, filename, data)
                    results["cases"].append(
                        {
                            "route": route,
                            "label": label,
                            "bytes": len(data),
                            "expected": want,
                            "matched": result["code"] == want
                            or want == 413
                            and result["http"] == 413,
                            "result": result,
                            "resources": m.metrics(),
                        }
                    )
                    checkpoint()
                    print(route, label, result["code"], flush=True)
            for n in (1, 2, 4, 8):
                for mixed in (False, True):
                    tasks = [
                        (
                            "library/upload"
                            if mixed and i % 3 == 0
                            else "asset/import",
                            "admin"
                            if mixed and i % 3 == 0
                            else "TEAM2"
                            if mixed and i % 2 == 0
                            else "TEAM1",
                            f"pressure-{n}-{mixed}-{i}",
                            "model.GLB" if i % 2 else "model.ZIP",
                            raw if i % 2 else zipped,
                        )
                        for i in range(n)
                    ]
                    results["pressure"].append(
                        {"concurrency": n, "mixed": mixed, **batch(tasks, n)}
                    )
                    checkpoint()

            def paced(i):
                time.sleep(0.9 * i)
                return upload(
                    "asset/import",
                    "TEAM1" if i % 2 else "TEAM2",
                    f"paced-{i}",
                    "fixture.GLB",
                    raw,
                )

            with Sampler(procs) as m, cf.ThreadPoolExecutor(max_workers=8) as e:
                replies = list(e.map(paced, range(8)))
            results["paced"] = {
                "interval_seconds": 0.9,
                "individual": replies,
                "resources": m.metrics(),
            }
            checkpoint()
            rid = uuid.uuid4()
            with cf.ThreadPoolExecutor(max_workers=4) as e:
                dups = list(
                    e.map(
                        lambda _: upload(
                            "asset/import", "TEAM1", "same-request", "box.GLB", raw, rid
                        ),
                        range(4),
                    )
                )
            replay = upload(
                "asset/import", "TEAM1", "same-request", "box.GLB", raw, rid
            )
            mismatch = upload("asset/import", "TEAM1", "mismatch", "box.GLB", raw, rid)
            results["duplicate_import"] = {
                "responses": dups,
                "replay": replay,
                "different_payload": mismatch,
            }
            checkpoint()
            target = (replay.get("data") or {}).get("id")
            if target:
                opened = call("editor/open", "TEAM1", json={"assetId": target})
                if opened["code"] == 0:
                    cmd = {
                        "id": target,
                        "kind": "single",
                        "expectedRevision": replay["data"]["revision"],
                        "requestId": str(uuid.uuid4()),
                        "scene": opened["data"]["scene"],
                    }
                    with cf.ThreadPoolExecutor(max_workers=4) as e:
                        saves = list(
                            e.map(
                                lambda _: call("editor/save", "TEAM1", json=cmd),
                                range(4),
                            )
                        )
                    results["duplicate_save"] = {
                        "responses": saves,
                        "replay": call("editor/save", "TEAM1", json=cmd),
                        "stale": call(
                            "editor/save",
                            "TEAM1",
                            json={**cmd, "requestId": str(uuid.uuid4())},
                        ),
                    }
            results["partial_write"] = {
                "result": upload(
                    "asset/import", "TEAM1", "injected-fault", "box.GLB", raw, fail_req
                ),
                "target": str(fail_target),
            }
            checkpoint()
            if heavy:
                for n in (225, 500, 707, 868):
                    data = dense(n)
                    with Sampler(procs) as m:
                        result = upload(
                            "asset/import", "TEAM2", f"dense-{n}", "dense.GLB", data
                        )
                    results["dense"].append(
                        {
                            "faces": 2 * n * n,
                            "bytes": len(data),
                            "result": result,
                            "resources": m.metrics(),
                        }
                    )
                    checkpoint()
            with psycopg.connect(dsn, row_factory=dict_row) as conn:
                assets = conn.execute(
                    "SELECT id,state,file_manifest FROM workbench.assets"
                ).fetchall()
                catalog = conn.execute(
                    "SELECT id,status,file_manifest FROM workbench.robot_library_assets"
                ).fetchall()
                ops = conn.execute(
                    "SELECT target_id,state,cleanup_keys,candidate_prefix FROM workbench.file_ops"
                ).fetchall()

            def verify(rows, field, ready):
                bad = []
                for row in rows:
                    m = row["file_manifest"]
                    if row[field] in ready:
                        if not m or set(m["views"]) != VIEWS:
                            bad.append(str(row["id"]))
                            continue
                        for desc in (
                            m["model"],
                            *m["views"].values(),
                            *m["extras"],
                            *m["dependencies"],
                        ):
                            if (
                                s3.head_object(Bucket=bucket, Key=desc["key"])[
                                    "ContentLength"
                                ]
                                != desc["bytes"]
                            ):
                                bad.append(str(row["id"]))
                    elif m is not None:
                        bad.append(str(row["id"]))
                return bad

            results["persistence"] = {
                "assets": len(assets),
                "catalog": len(catalog),
                "saved": sum(x["state"] == "saved" for x in assets),
                "library_ready": sum(
                    x["status"] in ("unlisted", "published") for x in catalog
                ),
                "half_manifest": verify(assets, "state", {"saved"})
                + verify(catalog, "status", {"unlisted", "published"}),
                "writing_ops": sum(o["state"] == "writing" for o in ops),
                "failed_ops": sum(o["state"] == "failed" for o in ops),
                "duplicate_target_count": sum(str(a["id"]) == target for a in assets),
            }
            fault = next(o for o in ops if str(o["target_id"]) == str(fail_target))
            keys = {
                i["Key"]
                for i in s3.list_objects_v2(
                    Bucket=bucket, Prefix=fault["candidate_prefix"] + "/"
                ).get("Contents", [])
            }
            results["partial_write"].update(
                state=fault["state"],
                registered_keys=len(fault["cleanup_keys"]),
                actual_objects=len(keys),
                all_written_keys_registered=keys <= set(fault["cleanup_keys"]),
            )
            checkpoint()
    finally:
        checkpoint()
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        try:
            if created_bucket:
                for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                    for item in page.get("Contents", []):
                        s3.delete_object(Bucket=bucket, Key=item["Key"])
                s3.delete_bucket(Bucket=bucket)
        finally:
            s3.close()
            if created_db:
                with psycopg.connect(rootdsn, autocommit=True) as conn:
                    conn.execute(
                        sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                            sql.Identifier(dbname)
                        )
                    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--serve", action="store_true")
    p.add_argument("--heavy", action="store_true")
    p.add_argument("--output")
    args = p.parse_args()
    if args.serve:
        server()
    else:
        run(args.output, args.heavy)
