"""Synthetic identity and genuine Image→CAD job fixture for Chromium acceptance.

Only explicitly disposable loopback PostgreSQL, MinIO and private Render.
The caller owns the unique fixture services and removes them after testing.
Never launch this as a production entrypoint.
"""
import asyncio
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import numpy as np
import psycopg
import trimesh
import uvicorn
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
from workshop_api.platform.surface_cut import create_surface_cut_router
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.v24_prompt_check import PromptChecker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from surface_cut_fixture_helpers import create_generated_box  # noqa: E402


async def main(check_origin=None):
    assert os.environ.get("WORKSHOP_CUT_DISPOSABLE") == "1"
    dsn = os.environ["WORKSHOP_CUT_BROWSER_DSN"]
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert make_url(dsn).host in ("127.0.0.1", "::1")
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    destination = Path(os.environ["WORKSHOP_CUT_BROWSER_FIXTURE_JSON"])
    assert not destination.exists(), "Fixture output must be new, never overwrite."
    ws, suffix = uuid4(), uuid4().hex
    bucket = "workshop-cut-browser-" + suffix
    team, member = "CUT-" + suffix[:12], "member-" + suffix[:12]
    admin, token = uuid4().hex, uuid4().hex
    admin_nt = "cut-browser-admin"
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(%s,1,'fixture')",(admin_nt,))
        conn.execute(
            "INSERT INTO workbench.team_workspaces(update_nt,id,official_team_id,team_name,members) "
            "VALUES('fixture',%s,%s,'Disposable cut browser team',jsonb_build_array(jsonb_build_object('nt',%s::text,'username',NULL)))",
            (ws, team, member),
        )
        if check_origin:
            conn.execute(
                "UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24', "
                "admission_open=true WHERE scope='text'"
            )
    s3config = dict(
        endpoint=endpoint,
        access_key=os.environ["WORKSHOP_V23_TEST_S3_USER"],
        secret_key=os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        region="us-east-1", allow_loopback_http=True,
    )
    sdk = sdk_client(**s3config, limits=S3Limits())
    try:
        sdk.create_bucket(Bucket=bucket)
    finally:
        sdk.close()
    db = V23Database(dsn, allow_local_plaintext=True)
    store = V23ObjectStore.configure(**s3config, bucket=bucket)
    transport = httpx.Client(timeout=45, trust_env=False)
    render = PostRenderClient(
        transport, origin=render_url, token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
        canonical=True, strict=True, hard_deadline=True,
    )

    async def verify(value):
        if value == admin:
            return OfficialClaims(admin_nt, "fixture:" + admin_nt)
        if value == token:
            return OfficialClaims(member, "fixture:" + member)
        return None

    identity = OfficialIdentityAdapter(db, verify)
    checker = PromptChecker(check_origin, allow_loopback=True, api_key="synthetic-interview-provider-"+"x"*32) if check_origin else None
    generation = GenerationV23Service(
        db, store, text_enabled=bool(checker), text_callback_enabled=bool(checker),
        prompt_check_required=bool(checker), prompt_checker=checker,
    )
    with socket.socket() as api_socket:
        api_socket.bind(("127.0.0.1", 0))
        api_socket.listen()
        api_port = api_socket.getsockname()[1]
        with socket.socket() as web_socket:
            web_socket.bind(("127.0.0.1", 0))
            web_port = web_socket.getsockname()[1]
        origin = f"http://127.0.0.1:{web_port}"
        app = create_v23_app(
            db, origin=origin, identity=identity,
            routers=[
                generation_v23_router(generation, identity_dependency(identity)),
                create_metadata_router(db, identity, store, surface_cut_enabled=True),
                create_editor_router(db, identity, store, render, seven_views=True),
                create_surface_cut_router(db, identity, store, render, enabled=True),
            ],
            resources=(store, SyncClientResource(transport), *([checker] if checker else [])),
        )
        if os.getenv("WORKSHOP_CUT_BROWSER_PRISM") == "1":
            mesh = trimesh.creation.box(extents=[0.2, 0.1, 0.08])
            # Synthetic, visibly distinguishable panel faces: makes a shallow cut obvious
            # even when the unrendered model interior is only a triangle shell.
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
            colors = np.repeat(palette[axes * 2 + signs], 3, axis=0)
            verts = mesh.vertices[mesh.faces].reshape(-1, 3)
            mesh = trimesh.Trimesh(
                vertices=verts,
                faces=np.arange(len(verts)).reshape(-1, 3),
                vertex_colors=colors,
                process=False,
            )
            source = mesh.export(file_type="glb")
        else:
            source = trimesh.creation.box(extents=[0.2, 0.1, 0.08]).export(file_type="glb")
        owner_headers = {"Authorization": "Bearer " + token}
        asset = await create_generated_box(app, db, generation, store, render, source,
            owner_headers, name="Cut browser generated box")
        headers = {"Authorization": "Bearer " + admin, "X-Workspace-Id": str(ws)}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            opened = await client.post("/api/workbench/v1/editor/open", headers=owner_headers,
                                       json={"assetId":asset})
            assert opened.status_code == 200 and opened.json()["code"] == 0, opened.text
            scene = opened.json()["data"]["scene"]
            scene["instances"][0]["dimensionsMm"] = [240,150,96]
            saved = await client.post("/api/workbench/v1/editor/save", headers=owner_headers,
                json={"kind":"single","id":asset,"expectedRevision":0,
                      "requestId":str(uuid4()),"scene":scene})
            assert saved.status_code == 200 and saved.json()["code"] == 0, saved.text
            revision = saved.json()["data"]["revision"]
            response = await client.post("/api/workbench/v1/editor/surface-cut-capability",
                headers=headers, json={"assetId": asset, "expectedRevision": revision})
            assert response.status_code == 200 and response.json()["code"] == 0, response.text
            data = response.json()["data"]
            assert data["enabled"], data
        lo,hi = data["boundsMinM"], data["boundsMaxM"]
        minimum = [(lo[0]+hi[0])/2-(hi[0]-lo[0])/8,
                   (lo[1]+hi[1])/2-(hi[1]-lo[1])/8, hi[2]-(hi[2]-lo[2])/8]
        maximum = [(lo[0]+hi[0])/2+(hi[0]-lo[0])/8,
                   (lo[1]+hi[1])/2+(hi[1]-lo[1])/8, hi[2]+.005]
        with destination.open("x", encoding="utf-8") as output:
            json.dump({"disposable":True,"apiPort":api_port,"webPort":web_port,
                       "token":admin,"memberToken":token,"team":str(ws),"asset":asset,"revision":revision,
                       "box":{"min": minimum,"max":maximum},
                       "expectedAdminNt":admin_nt}, output)
        await uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=api_port,
                                            log_level="warning")).serve(sockets=[api_socket])


class SyntheticPromptHandler(BaseHTTPRequestHandler):
    """Real private loopback HTTP checker for browser acceptance, never a deployed service."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        assert self.path == "/api/text2cad/v1/generation/prompt-check"
        assert self.headers.get("Authorization") is None and self.headers.get("Cookie") is None
        assert self.headers.get("X-API-Key") == "synthetic-interview-provider-"+"x"*32
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert {"requestId", "messages"} <= set(body) <= {"requestId", "messages", "locale"}
        from workshop_api.v24_prompt_check import validate_messages
        messages = validate_messages(body["messages"])
        prompt = messages[0]["content"]
        latest = messages[-1]["content"]
        needs_revision = len(messages) == 1 and "needs detail" in prompt.lower()
        if needs_revision:
            time.sleep(10)
            stage, feedback = "question", "### Describe the intended joint and dimensions.\n\n" + chr(96)*3 + "single\nA. Revolute joint\nB. Prismatic joint\n" + chr(96)*3
        elif len(messages) > 1 and latest == "y":
            stage, feedback = "passed", ""
        else:
            stage, feedback = "confirm", "\n".join(m["content"].removeprefix("n\n") for m in messages if m["role"]=="user")
        raw = json.dumps({
            "code": 0, "message": "Success", "data": {
                "stage": stage, "passed": stage == "passed", "feedback": feedback,
            }
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


if __name__ == "__main__":
    if os.getenv("WORKSHOP_PROMPT_BROWSER") == "1":
        assert os.environ.get("WORKSHOP_CUT_DISPOSABLE") == "1"
        with ThreadingHTTPServer(("127.0.0.1", 0), SyntheticPromptHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(main(f"http://127.0.0.1:{server.server_port}"))
            finally:
                server.shutdown()
                thread.join(timeout=5)
    else:
        asyncio.run(main())
