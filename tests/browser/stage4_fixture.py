"""Real Workbench browser fixture for schema 0014; local disposable services only.

Run from repository with PYTHONPATH=src. Env binds DB, S3, Render, fixture JSON.
Optional WORKSHOP_STAGE4_SEED_TEAM=1 seeds two team models and an assembly
through the actual public API, in addition to published native Robot Library.
"""

import hashlib
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
import uvicorn
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from workbench_import_pressure import cases, robot  # noqa: E402

from workshop_api.app import create_workbench_app, identity_dependency
from workshop_api.bootstrap import SyncClientResource
from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_routes import generation_router
from workshop_api.generation_service import GenerationService
from workshop_api.object_store import S3Limits, WorkbenchObjectStore, sdk_client
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.render_client_v1 import PostRenderClient


def main():
    assert os.environ.get("WORKSHOP_STAGE4_DISPOSABLE") == "1"
    dsn = os.environ["WORKSHOP_STAGE4_BROWSER_DSN"]
    endpoint = os.environ["WORKSHOP_V23_TEST_S3_ENDPOINT"]
    render_url = os.environ["WORKSHOP_V23_TEST_RENDER_URL"]
    assert make_url(dsn).host in ("127.0.0.1", "::1")
    assert urlsplit(endpoint).hostname in ("127.0.0.1", "::1")
    assert urlsplit(render_url).hostname in ("127.0.0.1", "::1")
    destination = Path(os.environ["WORKSHOP_V24_STAGE4_BROWSER_FIXTURE"])
    assert not destination.exists(), "Fixture output must be new, never overwrite."
    suffix = uuid4().hex
    bucket = "workbench-browser-" + suffix
    team, member = "BROWSER-" + suffix[:12], "member-" + suffix[:12]
    admin_nt = "browser-stock-admin-" + suffix[:12]
    admin = os.environ.get("WORKSHOP_STAGE4_ADMIN_TOKEN", uuid4().hex)
    member_token = os.environ.get("WORKSHOP_STAGE4_MEMBER_TOKEN", uuid4().hex)
    vendor, category = uuid4(), uuid4()
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO workbench.user_roles(nt,role,priority,updated_by) VALUES(%s,'admin',1,'fixture')",
            (admin_nt,),
        )
        conn.execute(
            "INSERT INTO workbench.team_workspaces(updated_by,team_id,team_name,members) "
            "VALUES('fixture',%s,'Disposable browser team',jsonb_build_array(jsonb_build_object('nt',%s::text,'username',NULL)))",
            (team, member),
        )
        conn.execute(
            """INSERT INTO workbench.common_configs(id,config_group,config_key,config_value,updated_by)
              VALUES(%s,'vendor',%s,'"Browser Fixture Vendor"','fixture'),(%s,'category',%s,'"Browser Fixture Arm"','fixture')""",
            (
                vendor,
                "browser-vendor-" + suffix[:12],
                category,
                "browser-arm-" + suffix[:12],
            ),
        )
    s3config = {
        "endpoint": endpoint,
        "access_key": os.environ["WORKSHOP_V23_TEST_S3_USER"],
        "secret_key": os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        "region": "us-east-1",
        "allow_loopback_http": True,
    }
    sdk = sdk_client(**s3config, limits=S3Limits())
    try:
        sdk.create_bucket(Bucket=bucket)
    finally:
        sdk.close()
    db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
    store = WorkbenchObjectStore.configure(**s3config, bucket=bucket)
    transport = httpx.Client(timeout=60, trust_env=False)
    render = PostRenderClient(
        transport,
        origin=render_url,
        token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
        canonical=True,
        strict=True,
    )

    async def verify(token):
        if token == admin:
            return OfficialClaims(admin_nt, "fixture:" + admin_nt)
        if token == member_token:
            return OfficialClaims(member, "fixture:" + member)
        return None

    identity = OfficialIdentityAdapter(db, verify)
    generation = GenerationService(db, store, text_enabled=False)
    with socket.socket() as api_socket:
        api_socket.bind(("127.0.0.1", int(os.getenv("WORKSHOP_API_PORT", "0"))))
        api_socket.listen()
        api_port = api_socket.getsockname()[1]
        with socket.socket() as web_socket:
            web_socket.bind(("127.0.0.1", int(os.getenv("WORKSHOP_V23_BROWSER_PORT", "0"))))
            web_port = web_socket.getsockname()[1]
        app = create_workbench_app(
            db,
            origin=f"http://127.0.0.1:{web_port}",
            identity=identity,
            routers=[
                generation_router(generation, identity_dependency(identity)),
                create_metadata_router(db, identity, store),
                create_editor_router(db, identity, store, render, seven_views=True),
            ],
            resources=(store, SyncClientResource(transport)),
        )
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning")
        )
        failure = []

        def seed():
            try:
                with httpx.Client(
                    base_url=f"http://127.0.0.1:{api_port}", timeout=90, trust_env=False
                ) as client:

                    def post(route, token, **kwargs):
                        r = client.post(
                            "/api/workbench/v1/" + route,
                            headers={"Authorization": "Bearer " + token},
                            **kwargs,
                        )
                        r.raise_for_status()
                        payload = r.json()
                        assert payload["code"] == 0, payload
                        return payload["data"]

                    for _ in range(100):
                        try:
                            post("access/context", member_token, json={})
                            break
                        except (httpx.HTTPError, AssertionError):
                            time.sleep(0.1)
                    else:
                        raise RuntimeError("Browser fixture API failed startup")
                    fixtures = cases()
                    glb = fixtures[0][2]
                    mixed = fixtures[3][2]

                    def upload(route, token, name, filename, raw):
                        fields = {
                            "requestId": str(uuid4()),
                            "name": name,
                            "mediaSha256": hashlib.sha256(raw).hexdigest(),
                        }
                        fields.update(
                            {"kind": "single"}
                            if route == "asset/import"
                            else {"vendorId": str(vendor), "categoryId": str(category)}
                        )
                        return post(
                            route,
                            token,
                            data=fields,
                            files={"file": (filename, raw, "application/octet-stream")},
                        )

                    ids = {}
                    for name, filename, raw in (
                        ("Browser Arm", "arm.ZIP", mixed),
                        ("Browser Gripper", "gripper.URDF", robot()),
                    ):
                        record = upload("library/upload", admin, name, filename, raw)
                        published = post(
                            "library/visibility",
                            admin,
                            json={
                                "assetId": record["id"],
                                "expectedRevision": record["revision"],
                                "requestId": str(uuid4()),
                                "visible": True,
                            },
                        )
                        ids[name] = {
                            "id": record["id"],
                            "revision": published["revision"],
                        }
                    if os.getenv("WORKSHOP_STAGE4_SEED_TEAM") == "1":
                        a = upload(
                            "asset/import",
                            member_token,
                            "Browser Machine",
                            "machine.GLB",
                            glb,
                        )
                        b = upload(
                            "asset/import",
                            member_token,
                            "Browser Gripper",
                            "gripper.ZIP",
                            mixed,
                        )
                        left = post("editor/open", member_token, json={"assetId": a["id"]})[
                            "scene"
                        ]["instances"][0]
                        right = post("editor/open", member_token, json={"assetId": b["id"]})[
                            "scene"
                        ]["instances"][0]
                        right["id"] = "fixture-gripper"
                        right["positionMm"] = [250, 0, 0]
                        assembly = post(
                            "editor/save",
                            member_token,
                            json={
                                "kind": "assembly",
                                "name": "Browser Assembly",
                                "requestId": str(uuid4()),
                                "scene": {
                                    "schemaVersion": 1,
                                    "instances": [left, right],
                                },
                            },
                        )
                        ids.update(
                            {
                                "SINGLE-Browser Machine": a,
                                "SINGLE-Browser Gripper": b,
                                "ASSEMBLY-Browser Assembly": assembly,
                            }
                        )
                    with destination.open("x", encoding="utf-8") as output:
                        json.dump(
                            {
                                "disposable": True,
                                "apiPort": api_port,
                                "webPort": web_port,
                                "adminToken": admin,
                                "memberToken": member_token,
                                "teamId": team,
                                "vendorId": str(vendor),
                                "categoryId": str(category),
                                "assetIds": ids,
                            },
                            output,
                        )
            except Exception as exc:  # noqa: BLE001 - fixture thread boundary
                failure.append(exc)
                server.should_exit = True

        thread = threading.Thread(target=seed, daemon=True)
        thread.start()
        server.run(sockets=[api_socket])
        thread.join(timeout=10)
        if failure:
            raise failure[0]


if __name__ == "__main__":
    main()
