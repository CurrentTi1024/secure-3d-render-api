"""Synthetic identity fixture for a real Stage4 browser acceptance test.

Requires *explicit disposable loopback* PostgreSQL, MinIO and private Render.
Never imports or accesses the website identity provider or production data.
The caller owns and removes the disposable service containers.
"""

import json
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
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
    ws, suffix = uuid4(), uuid4().hex
    bucket = "workshop-v24-browser-" + suffix
    team, member = "BROWSER-" + suffix[:12], "member-" + suffix[:12]
    admin, member_token = uuid4().hex, uuid4().hex
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('browser-stock-admin',1,'fixture')")
        conn.execute(
            "INSERT INTO workbench.team_workspaces(update_nt,id,official_team_id,team_name,members) "
            "VALUES('fixture',%s,%s,'Disposable browser team',jsonb_build_array(jsonb_build_object('nt',%s::text,'username',NULL)))",
            (ws, team, member),
        )
    s3config = dict(
        endpoint=endpoint,
        access_key=os.environ["WORKSHOP_V23_TEST_S3_USER"],
        secret_key=os.environ["WORKSHOP_V23_TEST_S3_PASSWORD"],
        region="us-east-1",
        allow_loopback_http=True,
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
        transport,
        origin=render_url,
        token=os.environ["WORKSHOP_V23_TEST_RENDER_TOKEN"],
        canonical=True,
        strict=True,
    )

    async def verify(token):
        if token == admin:
            return OfficialClaims('browser-stock-admin', "fixture:" + 'browser-stock-admin')
        if token == member_token:
            return OfficialClaims(member, "fixture:" + member)
        return None

    identity = OfficialIdentityAdapter(db, verify)
    generation = GenerationV23Service(db, store, text_enabled=False)
    with socket.socket() as api_socket:
        api_socket.bind(("127.0.0.1", 0))
        api_socket.listen()
        api_port = api_socket.getsockname()[1]
        with socket.socket() as web_socket:
            web_socket.bind(("127.0.0.1", 0))
            web_port = web_socket.getsockname()[1]
        origin = f"http://127.0.0.1:{web_port}"
        app = create_v23_app(
            db,
            origin=origin,
            identity=identity,
            routers=[
                generation_v23_router(generation, identity_dependency(identity)),
                create_metadata_router(db, identity, store),
                create_editor_router(db, identity, store, render, seven_views=True),
            ],
            resources=(store, SyncClientResource(transport)),
        )
        with destination.open("x", encoding="utf-8") as output:
            json.dump(
                {
                    "disposable": True,
                    "apiPort": api_port,
                    "webPort": web_port,
                    "adminToken": admin,
                    "memberToken": member_token,
                },
                output,
            )
        uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning")
        ).run(sockets=[api_socket])


if __name__ == "__main__":
    main()
