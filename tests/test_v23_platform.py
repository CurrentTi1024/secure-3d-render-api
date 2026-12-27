"""V2.3 route/PG/MinIO regressions, opt in against disposable infrastructure only."""

import asyncio
import base64
import hashlib
import io
import os
import struct
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from PIL import Image
from sqlalchemy import text

from workshop_api.db import V23Database
from workshop_api.object_store import S3Limits, V23ObjectStore, sdk_client
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.garbage import collect_asset_garbage, expire_one_asset_write
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import create_metadata_router

VIEWS = ("front", "back", "left", "right", "top", "bottom")


class FakeRender:
    """Deterministic transport substitute. This tests real DB/storage, not native VTK."""

    def __init__(self):
        self.display_scopes = []
        buf = io.BytesIO()
        Image.new("RGBA", (512, 360), (30, 90, 210, 255)).save(buf, "PNG")
        self.png = base64.b64encode(buf.getvalue()).decode()
        j = b'{"asset":{"version":"2.0"}}'
        j += b" " * ((-len(j)) % 4)
        self.glb = (
            b"glTF"
            + struct.pack("<II", 2, 20 + len(j))
            + struct.pack("<I", len(j))
            + b"JSON"
            + j
        )

    def call(self, action, files=None, **opts):
        if action in ("frame", "preview-six") and opts.get("interactionProxy"):
            self.display_scopes.append(opts.get("cacheScope"))
        if action == "inspect":
            return {"dimensions": [100.0, 80.0, 50.0]}
        if action in ("resize", "export", "urdf"):
            return self.glb
        if action == "rig":
            return {
                "links": ["base", "tip"],
                "controls": [
                    {
                        "name": "joint1",
                        "type": "revolute",
                        "lower": -1.0,
                        "upper": 1.0,
                        "default": 0.0,
                    }
                ],
            }
        if action == "preview-six":
            return {
                "views": {x: self.png for x in VIEWS},
                **(
                    {
                        "approximate": False,
                        "originalTriangles": 100,
                        "renderedTriangles": 100,
                        "dimensionsMm": [100.0, 80.0, 50.0],
                    }
                    if opts.get("interactionProxy")
                    else {}
                ),
            }
        if action == "frame":
            if len(opts.get("points", [])) == 2:
                return {"distance": 123.4}
            return {
                "view": "front",
                "image": self.png,
                **(
                    {"approximate": False, "originalTriangles": 100, "renderedTriangles": 100}
                    if opts.get("interactionProxy")
                    else {}
                ),
                "span": 240.0,
                "center": [0, 0, 0],
                "right": [1, 0, 0],
                "up": [0, 1, 0],
                "selected": opts["nodes"][0]["id"],
            }
        raise AssertionError(action)


def test_v23_platform_disposable():
    dsn = os.getenv("WORKSHOP_PLATFORM_TEST_DSN")
    endpoint = os.getenv("WORKSHOP_PLATFORM_TEST_S3")
    if not dsn or not endpoint:
        pytest.skip("Requires opt-in disposable PostgreSQL/MinIO with V2.3 DDL applied.")
    assert "127.0.0.1" in dsn and endpoint.startswith("http://127.0.0.1:")

    async def main():
        db = V23Database(dsn, allow_local_plaintext=True)
        ids = [uuid4(), uuid4()]
        suffix = uuid4().hex[:10]
        ta, tb = "create", "ops"
        async with db.transaction() as s:
            for i, team, nt in zip(ids, [ta, tb], ["alice", "bob"]):
                await s.execute(
                    text("""INSERT INTO workbench.team_workspaces(update_nt,id,official_team_id,team_name,members)
                    VALUES('fixture',:id,:t,:t,jsonb_build_array(jsonb_build_object('nt',CAST(:nt AS text),'username',NULL)))"""),
                    {"id": i, "t": team, "nt": nt},
                )
            await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES ('admin',1,'fixture'),('revoked-writer',1,'fixture')"))
        revoked_calls = 0
        revoked_writer_calls = 0

        async def verified(token):
            nonlocal revoked_calls, revoked_writer_calls
            if token == "revoked-writer":
                revoked_writer_calls += 1
                if revoked_writer_calls > 1:
                    async with db.transaction() as session:
                        await session.execute(text("DELETE FROM workbench.user_roles WHERE nt='revoked-writer'"))
                return OfficialClaims('revoked-writer', "fixture:" + 'revoked-writer')
            if token == "revoked-admin":
                revoked_calls += 1
                return OfficialClaims('admin', "fixture:" + 'admin') if revoked_calls == 1 else None
            return {
                "alice": OfficialClaims('alice', "fixture:" + 'alice'),
                "bob": OfficialClaims('bob', "fixture:" + 'bob'),
                "admin": OfficialClaims('admin', "fixture:" + 'admin'),
            }.get(token)

        ident = OfficialIdentityAdapter(db, verified)
        limits = S3Limits()
        settings = dict(
            endpoint=endpoint,
            access_key=os.environ["WORKSHOP_PLATFORM_TEST_S3_KEY"],
            secret_key=os.environ["WORKSHOP_PLATFORM_TEST_S3_SECRET"],
            region="us-east-1",
            limits=limits,
            allow_loopback_http=True,
        )
        bucket = "workshop-platform-it-" + suffix
        sdk = sdk_client(**settings)
        sdk.create_bucket(Bucket=bucket)
        storage = V23ObjectStore(sdk, bucket=bucket, limits=limits)
        render = FakeRender()
        app = FastAPI()

        @app.exception_handler(HTTPException)
        async def business(_: Request, exc: HTTPException):
            return JSONResponse(
                {"code": exc.status_code, "message": str(exc.detail), "data": None},
                status_code=401 if exc.status_code == 401 else 200,
            )

        app.include_router(create_metadata_router(db, ident, storage))
        app.include_router(create_editor_router(db, ident, storage, render))
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:

                async def call(path, body=None, token="alice", scope=None, code=0, **kwargs):
                    headers = {"Authorization": "Bearer " + token}
                    if scope:
                        headers["X-Workspace-Id"] = str(scope)
                    r = await client.post(
                        "/api/workbench/v1/" + path, headers=headers, json=body, **kwargs
                    )
                    if r.headers.get("content-type", "").startswith("image/png"):
                        assert code == 0
                        return r.content
                    result = r.json()
                    assert result["code"] == code, (path, r.status_code, result)
                    return result["data"]

                ctx = await call("access/context", {})
                assert ctx["activeWorkspaceId"] == str(ids[0]) and ctx["permissions"]["canEdit"]
                await call("access/context", {}, scope=ids[1], code=403)
                admin = await call("access/context", {}, token="admin", scope=ids[0])
                assert admin["permissions"]["canRead"] and admin["permissions"]["canEdit"]
                assert not admin["permissions"]["canSubmitRegistration"]
                await call("access/context", {}, token="bad", code=401)
                conf = []
                for group in ("vendor", "category"):
                    body = {
                        "group": group,
                        "key": "create" if group == "vendor" else "ops",
                        "displayName": group + suffix,
                        "value": {},
                        "requestId": str(uuid4()),
                    }
                    x = await call("config/upsert", body, token="admin")
                    assert x == await call("config/upsert", body, token="admin")
                    conf.append(x["id"])
                query = await call("config/query", {"group": "vendor", "keyword": suffix})
                assert query["total"] == 1
                await call("runtime/query", {}, code=403)
                configs = await call("runtime/query", {}, token="admin")
                g = next(x for x in configs["items"] if x["scope"] == "global")
                runtime = {
                    "scope": "global",
                    "expectedRevision": g["revision"],
                    "requestId": str(uuid4()),
                    "changes": {"workerMaxActive": 1},
                }
                updated = await call("runtime/update", runtime, token="admin")
                assert updated["workerMaxActive"] == 1 and updated == await call(
                    "runtime/update", runtime, token="admin"
                )
                raw = render.glb
                fp = hashlib.sha256(raw).hexdigest()
                request = str(uuid4())
                form = {
                    "name": "Unit",
                    "kind": "single",
                    "requestId": request,
                    "mediaSha256": fp,
                }
                f = {"file": ("fixture.glb", raw, "model/gltf-binary")}
                a = await call("asset/import", token="alice", files=f, data=form)
                assert a == await call("asset/import", token="alice", files=f, data=form)
                assert render.display_scopes[-1] == str(ids[0])
                assert (await call("asset/list", {"scope": "single"}))["total"] == 1
                assert (await call("asset/list", {"scope": "single"}, token="bob"))[
                    "total"
                ] == 0
                await call("asset/detail", {"assetId": a["id"]}, token="bob", code=404)
                image = await call(
                    "asset/preview",
                    {"assetId": a["id"], "expectedRevision": 0, "view": "front"},
                )
                assert image.startswith(b"\x89PNG")
                await call(
                    "asset/preview",
                    {"assetId": a["id"], "expectedRevision": 0, "view": "front"},
                    token="revoked-admin",
                    scope=ids[0],
                    code=401,
                )
                sc = (await call("editor/open", {"assetId": a["id"]}))["scene"]
                count = len(render.display_scopes)
                spoof = await client.post(
                    "/api/workbench/v1/editor/frame", headers={"Authorization": "Bearer alice"},
                    json={"frameSeq": 0, "scene": sc, "view": "front", "cacheScope": str(ids[1])},
                )
                # This fixture mounts routers into vanilla FastAPI (not V23Boundary).
                assert spoof.status_code == 422 and len(render.display_scopes) == count
                frame = await call(
                    "editor/frame",
                    {
                        "frameSeq": 1,
                        "scene": sc,
                        "view": "front",
                        "spanMm": 240,
                        "centerMm": [0, 0, 0],
                        "points": [[0.1, 0.2], [0.5, 0.6]],
                    },
                )
                assert frame["distanceMm"] == 123.4
                assembly = await call(
                    "editor/save",
                    {
                        "kind": "assembly",
                        "name": "Assembly",
                        "requestId": str(uuid4()),
                        "scene": sc,
                    },
                )
                assert render.display_scopes[-1] == str(ids[0])
                opened = await call("editor/open", {"assetId": assembly["id"]})
                assert opened["scene"]["instances"][0]["pin"]["assemblyId"] == assembly["id"]
                replace = {
                    "kind": "assembly",
                    "id": assembly["id"],
                    "expectedRevision": 0,
                    "requestId": str(uuid4()),
                    "scene": opened["scene"],
                }
                saved = await call("editor/save", replace)
                assert saved["revision"] == 1 and saved == await call("editor/save", replace)

                # Two-phase GC: prove an intentionally reachable previous key is not
                # deleted, then remove that test pin and retire the verified old set.
                async with db.transaction() as s:
                    op = (
                        (
                            await s.execute(
                                text(
                                    "SELECT id,previous_manifest FROM workbench.asset_write_ops WHERE asset_id=CAST(:id AS uuid) AND state='done'"
                                ),
                                {"id": assembly["id"]},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    old_model = op["previous_manifest"]["model"]
                    current = (
                        (
                            await s.execute(
                                text(
                                    "SELECT model_key,extra_files,file_manifest,revision FROM workbench.assets WHERE id=CAST(:id AS uuid)"
                                ),
                                {"id": assembly["id"]},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    await s.execute(
                        text(
                            "UPDATE workbench.assets SET extra_files=extra_files||jsonb_build_array(CAST(:desc AS jsonb)) WHERE id=CAST(:id AS uuid)"
                        ),
                        {"desc": __import__("json").dumps(old_model), "id": assembly["id"]},
                    )
                    await s.execute(
                        text(
                            "UPDATE workbench.asset_write_ops SET finished_at=clock_timestamp()-interval '2 hours',gc_after=clock_timestamp()-interval '1 hour' WHERE id=:id"
                        ),
                        {"id": op["id"]},
                    )
                await collect_asset_garbage(db, storage, limit=1)
                assert (await storage.get(bucket, old_model["key"], 32 * 1024**2)).data
                async with db.transaction() as s:
                    await s.execute(
                        text(
                            "UPDATE workbench.assets SET extra_files=CAST(:extras AS jsonb) WHERE id=CAST(:id AS uuid)"
                        ),
                        {
                            "extras": __import__("json").dumps(current["extra_files"]),
                            "id": assembly["id"],
                        },
                    )
                    await s.execute(
                        text(
                            "UPDATE workbench.asset_write_ops SET gc_after=clock_timestamp()-interval '1 minute' WHERE id=:id"
                        ),
                        {"id": op["id"]},
                    )
                await collect_asset_garbage(db, storage, limit=1)
                with pytest.raises(FileNotFoundError):
                    await storage.get(bucket, old_model["key"], 32 * 1024**2)
                assert (await storage.get(bucket, current["model_key"], 32 * 1024**2)).data
                async with db.transaction() as s:
                    assert await s.scalar(
                        text(
                            "SELECT gc_done_at IS NOT NULL FROM workbench.asset_write_ops WHERE id=:id"
                        ),
                        {"id": op["id"]},
                    )
                    # Create a synthetic stale, uncommitted replacement candidate.
                    oid = uuid4()
                    root = current["model_key"].split("/ops/", 1)[0]
                    prefix = root + "/ops/" + str(oid)
                    await s.execute(
                        text("""INSERT INTO workbench.asset_write_ops(id,asset_id,request_id,requested_by,request_fingerprint,state,previous_revision,previous_manifest,target_manifest,staging_map,lease_owner,lease_until,fence,updated_at)
                        VALUES(:oid,CAST(:id AS uuid),:rid,'alice',:fp,'writing',:rev,CAST(:manifest AS jsonb),'{}',CAST(:plan AS jsonb),:owner,clock_timestamp()-interval '2 hours',1,clock_timestamp()-interval '2 hours')"""),
                        {
                            "oid": oid,
                            "id": assembly["id"],
                            "rid": uuid4(),
                            "fp": "a" * 64,
                            "rev": current["revision"],
                            "manifest": __import__("json").dumps(current["file_manifest"]),
                            "plan": __import__("json").dumps({"prefix": prefix}),
                            "owner": uuid4(),
                        },
                    )
                candidate = prefix + "/test.glb"
                await storage.put_bytes(bucket, candidate, raw, "model/gltf-binary")
                assert await expire_one_asset_write(db)
                async with db.transaction() as s:
                    assert (
                        await s.scalar(
                            text("SELECT state FROM workbench.asset_write_ops WHERE id=:id"),
                            {"id": oid},
                        )
                        == "failed"
                    )
                    await s.execute(
                        text(
                            "UPDATE workbench.asset_write_ops SET finished_at=clock_timestamp()-interval '2 hours',gc_after=clock_timestamp()-interval '1 hour' WHERE id=:id"
                        ),
                        {"id": oid},
                    )
                await collect_asset_garbage(db, storage, limit=1)
                with pytest.raises(FileNotFoundError):
                    await storage.get(bucket, candidate, 32 * 1024**2)
                assert (await storage.get(bucket, current["model_key"], 32 * 1024**2)).data
                await call(
                    "asset/delete",
                    {"assetId": a["id"], "expectedRevision": 0, "requestId": str(uuid4())},
                )
                assert (await call("asset/list", {"scope": "single"}))["total"] == 0
                opened = await call("editor/open", {"assetId": assembly["id"]})
                await call(
                    "editor/frame", {"frameSeq": 2, "scene": opened["scene"], "view": "front"}
                )
                stock = {
                    "name": "Stock",
                    "vendorId": conf[0],
                    "categoryId": conf[1],
                    "requestId": str(uuid4()),
                    "mediaSha256": fp,
                }
                uploaded = await call("library/upload", token="admin", files=f, data=stock)
                assert uploaded["status"] == "unlisted"
                visible = await call(
                    "library/visibility",
                    {
                        "assetId": uploaded["id"],
                        "expectedRevision": 0,
                        "requestId": str(uuid4()),
                        "visible": True,
                    },
                    token="admin",
                )
                catalog = await call("asset/list", {"scope": "library", "categoryId": conf[1]})
                assert catalog["total"] == 1 and catalog["items"][0]["vendorId"] == conf[0]
                assert await call(
                    "asset/preview",
                    {
                        "assetId": uploaded["id"],
                        "source": "library",
                        "expectedRevision": visible["revision"],
                        "view": "front",
                    },
                )
                # Fault-injection: a real MinIO PUT succeeds but the response is lost.
                # The row must be failed/hidden, preserve a verifiable retired prefix,
                # and retry the same logical ID under a new fence.
                original_put = storage.put_bytes

                async def row_for(table, rid):
                    async with db.transaction() as s:
                        return (
                            (
                                await s.execute(
                                    text(
                                        f"SELECT * FROM workbench.{table} WHERE creation_request_id=CAST(:rid AS uuid)"
                                    ),
                                    {"rid": rid},
                                )
                            )
                            .mappings()
                            .one()
                        )

                async def age_retirement(table, row):
                    from datetime import datetime, timedelta, timezone

                    records = [
                        {
                            **r,
                            "retiredAt": (
                                datetime.now(timezone.utc) - timedelta(hours=2)
                            ).isoformat(),
                        }
                        for r in row["retired_creations"]
                    ]
                    async with db.transaction() as s:
                        await s.execute(
                            text(
                                f"UPDATE workbench.{table} SET retired_creations=CAST(:v AS jsonb),creation_cleanup_after=clock_timestamp()-interval '1 minute' WHERE id=:id"
                            ),
                            {"id": row["id"], "v": __import__("json").dumps(records)},
                        )
                    return records

                for route, table, failed, payload, token in (
                    (
                        "asset/import",
                        "assets",
                        "discarded",
                        {**form, "name": "LostUpload", "requestId": str(uuid4())},
                        "alice",
                    ),
                    (
                        "library/upload",
                        "robot_library_assets",
                        "failed",
                        {**stock, "name": "LostStock", "requestId": str(uuid4())},
                        "admin",
                    ),
                ):
                    put_failure = False

                    async def lose_ack(bucket_, key, data, mime):
                        nonlocal put_failure
                        etag = await original_put(bucket_, key, data, mime)
                        if not put_failure and "/create/" in key:
                            put_failure = True
                            raise OSError("synthetic lost acknowledgement after actual PUT")
                        return etag

                    storage.put_bytes = lose_ack
                    try:
                        await call(route, token=token, files=f, data=payload, code=503)
                    finally:
                        storage.put_bytes = original_put
                    row = await row_for(table, payload["requestId"])
                    state = "state" if table == "assets" else "creation_state"
                    assert (
                        row[state] == failed
                        and row["creation_owner"] is None
                        and row["file_manifest"] is None
                    )
                    assert row["creation_fence"] == 1 and len(row["retired_creations"]) == 1
                    old_prefix = row["retired_creations"][0]["prefix"]
                    if table == "robot_library_assets":
                        assert old_prefix.startswith(
                            "robotic_workshop/robot_library/create/ops/"
                        )
                    else:
                        assert old_prefix.startswith("robotic_workshop/3d_workbench/create/")
                    assert await storage.list_creation_prefix(bucket, old_prefix)
                    await call(
                        route,
                        token=token,
                        files=f,
                        data={**payload, "name": "Different"},
                        code=409,
                    )
                    same = await call(route, token=token, files=f, data=payload)
                    saved = await row_for(table, payload["requestId"])
                    assert same["id"] == str(row["id"]) and saved["creation_fence"] == 2
                    assert saved["file_manifest"] and "/create/2/" in saved["model_key"]
                    # Early maintenance cannot remove a grace-period candidate.
                    await collect_asset_garbage(db, storage, limit=1)
                    assert await storage.list_creation_prefix(bucket, old_prefix)
                    await age_retirement(table, saved)
                    await collect_asset_garbage(db, storage, limit=1)
                    assert await storage.list_creation_prefix(bucket, old_prefix) == []
                    clean = await row_for(table, payload["requestId"])
                    assert (
                        clean["retired_creations"] == []
                        and clean["creation_cleanup_after"] is None
                    )
                    assert (await storage.get(bucket, clean["model_key"], 32 * 1024**2)).data

                # Same request concurrently: live owner is exclusive, conflicting
                # intent cannot get a second candidate while owner writes.
                concurrent = {**form, "name": "Concurrent", "requestId": str(uuid4())}
                entered = asyncio.Event()
                unblock = asyncio.Event()
                blocked = False

                async def slow_put(bucket_, key, data, mime):
                    nonlocal blocked
                    etag = await original_put(bucket_, key, data, mime)
                    if not blocked and "/create/" in key:
                        blocked = True
                        entered.set()
                        await unblock.wait()
                    return etag

                storage.put_bytes = slow_put
                task = asyncio.create_task(call("asset/import", files=f, data=concurrent))
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    await call("asset/import", files=f, data=concurrent, code=409)
                    await call(
                        "asset/import",
                        files=f,
                        data={**concurrent, "name": "Conflicting"},
                        code=409,
                    )
                    unblock.set()
                    concurrent_result = await task
                finally:
                    unblock.set()
                    storage.put_bytes = original_put
                    if not task.done():
                        task.cancel()
                assert (await row_for("assets", concurrent["requestId"]))["creation_fence"] == 1
                assert concurrent_result == await call("asset/import", files=f, data=concurrent)

                # Client cancellation after a real object write (before final PG CAS).
                canceled = {**form, "name": "Canceled", "requestId": str(uuid4())}
                entered = asyncio.Event()
                unblock = asyncio.Event()
                blocked = False
                storage.put_bytes = slow_put
                task = asyncio.create_task(call("asset/import", files=f, data=canceled))
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                finally:
                    unblock.set()
                    storage.put_bytes = original_put
                for _ in range(40):
                    canceled_row = await row_for("assets", canceled["requestId"])
                    if canceled_row["state"] == "discarded":
                        break
                    await asyncio.sleep(0.05)
                assert (
                    canceled_row["state"] == "discarded"
                    and canceled_row["creation_owner"] is None
                )
                cancel_prefix = canceled_row["retired_creations"][0]["prefix"]
                assert await storage.list_creation_prefix(bucket, cancel_prefix)
                assert (await call("asset/import", files=f, data=canceled))["id"] == str(
                    canceled_row["id"]
                )
                saved = await row_for("assets", canceled["requestId"])
                await age_retirement("assets", saved)
                await collect_asset_garbage(db, storage, limit=1)
                assert not await storage.list_creation_prefix(bucket, cancel_prefix)
                assert (await storage.get(bucket, saved["model_key"], 32 * 1024**2)).data

                # Explicit lease expiration forces a new fence. Old owner cannot
                # renew or finalize, even when its last native SDK write arrives.
                from workshop_api.platform.creation import (
                    assert_creation,
                    claim_creation,
                    fail_creation,
                    heartbeat_creation,
                )
                from workshop_api.platform.editor import ASSET_NS, _id
                from workshop_api.platform.identity import Principal
                from workshop_api.platform.metadata import jsonstr

                principal = Principal("alice", False, ids[0], ta, True, True, (ta,), ())
                rid = uuid4()
                label = "SINGLE-ExpiredOwner"
                identifier = _id(ASSET_NS, "team", str(ids[0]), "alice", str(rid))
                digest = hashlib.sha256(
                    jsonstr(["alice", str(ids[0]), label, "single", fp]).encode()
                ).hexdigest()
                claim_args = dict(
                    kind="team",
                    ident=identifier,
                    request_id=rid,
                    fingerprint=digest,
                    bucket=bucket,
                    name=label,
                    fmt="glb",
                    asset_kind="single",
                    source="upload",
                )
                old, _ = await claim_creation(db, principal, **claim_args)
                await original_put(bucket, old.prefix + "/model.glb", raw, "model/gltf-binary")
                async with db.transaction() as s:
                    await s.execute(
                        text(
                            "UPDATE workbench.assets SET creation_lease_until=clock_timestamp()-interval '1 second' WHERE id=:id"
                        ),
                        {"id": identifier},
                    )
                new, _ = await claim_creation(db, principal, **claim_args)
                assert new.fence == old.fence + 1 and new.prefix != old.prefix
                with pytest.raises(HTTPException) as ex:
                    await heartbeat_creation(db, old)
                assert ex.value.status_code == 409
                async with db.transaction() as s:
                    with pytest.raises(HTTPException):
                        await assert_creation(s, old)
                await original_put(bucket, old.prefix + "/late.glb", raw, "model/gltf-binary")
                await fail_creation(db, new)
                resumed = await call(
                    "asset/import",
                    files=f,
                    data={**form, "name": "ExpiredOwner", "requestId": str(rid)},
                )
                assert resumed["id"] == str(identifier)
                newest = await row_for("assets", str(rid))
                assert newest["creation_fence"] == 3 and len(newest["retired_creations"]) == 2
                await age_retirement("assets", newest)
                for _ in range(3):
                    await collect_asset_garbage(db, storage, limit=1)
                assert not await storage.list_creation_prefix(bucket, old.prefix)
                assert not await storage.list_creation_prefix(bucket, new.prefix)
                assert (await storage.get(bucket, newest["model_key"], 32 * 1024**2)).data

                # Hard input horizon does not allow a stale request to restart.
                # Periodic sweeper retires the last owner even without a retry.
                rid2 = uuid4()
                label2 = "SINGLE-HardExpiry"
                ident2 = _id(ASSET_NS, "team", str(ids[0]), "alice", str(rid2))
                fp2 = hashlib.sha256(
                    jsonstr(["alice", str(ids[0]), label2, "single", fp]).encode()
                ).hexdigest()
                hard_args = {
                    **claim_args,
                    "ident": ident2,
                    "request_id": rid2,
                    "name": label2,
                    "fingerprint": fp2,
                }
                hard, _ = await claim_creation(db, principal, **hard_args)
                await original_put(bucket, hard.prefix + "/model.glb", raw, "model/gltf-binary")
                async with db.transaction() as s:
                    await s.execute(
                        text(
                            "UPDATE workbench.assets SET creation_lease_until=clock_timestamp()-interval '2 hours',creation_expires_at=clock_timestamp()-interval '1 hour' WHERE id=:id"
                        ),
                        {"id": ident2},
                    )
                await call(
                    "asset/import",
                    files=f,
                    data={**form, "name": "HardExpiry", "requestId": str(rid2)},
                    code=410,
                )
                await collect_asset_garbage(db, storage, limit=1)
                hard_row = await row_for("assets", str(rid2))
                assert hard_row["state"] == "discarded" and hard_row["creation_owner"] is None
                assert await storage.list_creation_prefix(bucket, hard.prefix)
                await age_retirement("assets", hard_row)
                await collect_asset_garbage(db, storage, limit=1)
                assert not await storage.list_creation_prefix(bucket, hard.prefix)
                await call(
                    "asset/import",
                    files=f,
                    data={**form, "name": "HardExpiry", "requestId": str(rid2)},
                    code=410,
                )

                # Bounded retry inventory: a fence cannot be issued if no room
                # remains for its eventual retirement. Cleanup unlocks retries.
                rid3 = uuid4()
                label3 = "SINGLE-BoundedRetries"
                ident3 = _id(ASSET_NS, "team", str(ids[0]), "alice", str(rid3))
                fp3 = hashlib.sha256(
                    jsonstr(["alice", str(ids[0]), label3, "single", fp]).encode()
                ).hexdigest()
                cap_args = {
                    **claim_args,
                    "ident": ident3,
                    "request_id": rid3,
                    "name": label3,
                    "fingerprint": fp3,
                }
                for fence in range(1, 17):
                    c, _ = await claim_creation(db, principal, **cap_args)
                    assert c.fence == fence
                    await fail_creation(db, c)
                cap_row = await row_for("assets", str(rid3))
                assert len(cap_row["retired_creations"]) == 16
                with pytest.raises(HTTPException) as err:
                    await claim_creation(db, principal, **cap_args)
                assert err.value.status_code == 503
                await age_retirement("assets", cap_row)
                await collect_asset_garbage(db, storage, limit=1)
                c, _ = await claim_creation(db, principal, **cap_args)
                assert c.fence == 17
                await fail_creation(db, c)

                # Newly saved assembly uses the same initial-create fence,
                # including private copied dependencies rather than asset history.
                assembly_fault = {
                    "kind": "assembly",
                    "name": "AssemblyFault",
                    "requestId": str(uuid4()),
                    "scene": opened["scene"],
                }
                put_failure = False
                storage.put_bytes = lose_ack
                try:
                    await call("editor/save", assembly_fault, code=503)
                finally:
                    storage.put_bytes = original_put
                bad = await row_for("assets", assembly_fault["requestId"])
                assert bad["state"] == "discarded" and bad["file_manifest"] is None
                old_assembly_prefix = bad["retired_creations"][0]["prefix"]
                assert await storage.list_creation_prefix(bucket, old_assembly_prefix)
                final = await call("editor/save", assembly_fault)
                good = await row_for("assets", assembly_fault["requestId"])
                assert final["id"] == str(bad["id"]) and good["creation_fence"] == 2
                await age_retirement("assets", good)
                # The bounded cap test has older due retired prefixes too.
                for _ in range(4):
                    await collect_asset_garbage(db, storage, limit=8)
                assert not await storage.list_creation_prefix(bucket, old_assembly_prefix)
                assert (await storage.get(bucket, good["model_key"], 32 * 1024**2)).data

                # A real PG asset-save operation must release its lease if the
                # synchronous Render backend is temporarily busy, and preserve
                # the exact request ID/revision so retry can safely resume.
                native = b'<robot name="fixture"><link name="base"/><link name="tip"/></robot>'
                native_form = {
                    "name": "NativeRetry",
                    "kind": "single",
                    "requestId": str(uuid4()),
                    "mediaSha256": hashlib.sha256(native).hexdigest(),
                }
                native_asset = await call(
                    "asset/import",
                    files={"file": ("r.urdf", native, "application/xml")},
                    data=native_form,
                )
                native_open = await call("editor/open", {"assetId": native_asset["id"]})
                native_scene = native_open["scene"]
                native_scene["instances"][0]["joints"] = {"joint1": 0.25}
                native_save = {
                    "kind": "single",
                    "id": native_asset["id"],
                    "expectedRevision": native_asset["revision"],
                    "requestId": str(uuid4()),
                    "scene": native_scene,
                }
                real_call = render.call
                transient = True

                def busy_once(action, files=None, **opts):
                    nonlocal transient
                    if action == "export" and transient:
                        transient = False
                        raise HTTPException(
                            503, "Rendering capacity is busy.", headers={"Retry-After": "1"}
                        )
                    return real_call(action, files, **opts)

                render.call = busy_once
                try:
                    await call("editor/save", native_save, code=503)
                finally:
                    render.call = real_call
                async with db.transaction() as s:
                    op = (
                        (
                            await s.execute(
                                text(
                                    "SELECT state,lease_owner,lease_until FROM workbench.asset_write_ops WHERE asset_id=CAST(:id AS uuid) AND request_id=CAST(:rid AS uuid)"
                                ),
                                {"id": native_asset["id"], "rid": native_save["requestId"]},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    assert (
                        op["state"] == "needs_reconcile"
                        and op["lease_owner"] is None
                        and op["lease_until"] is None
                    )
                    assert (
                        await s.scalar(
                            text(
                                "SELECT revision FROM workbench.assets WHERE id=CAST(:id AS uuid)"
                            ),
                            {"id": native_asset["id"]},
                        )
                        == native_asset["revision"]
                    )
                saved_native = await call("editor/save", native_save)
                assert saved_native["revision"] == native_asset["revision"] + 1
                assert await call("editor/save", native_save) == saved_native
                async with db.transaction() as s:
                    assert (
                        await s.scalar(
                            text(
                                "SELECT count(*) FROM workbench.asset_write_ops WHERE asset_id=CAST(:id AS uuid) AND finished_at IS NULL"
                            ),
                            {"id": native_asset["id"]},
                        )
                        == 0
                    )

                # Both legal team IDs named like reserved path components retain
                # the actual asset UUID root when overwriting and retiring old bytes.
                bob = await call(
                    "asset/import",
                    token="bob",
                    files=f,
                    data={**form, "name": "BobOps", "requestId": str(uuid4())},
                )
                bs = (await call("editor/open", {"assetId": bob["id"]}, token="bob"))["scene"]
                bs["instances"][0]["dimensionsMm"] = [120, 80, 50]
                bob_saved = await call(
                    "editor/save",
                    {
                        "kind": "single",
                        "id": bob["id"],
                        "expectedRevision": bob["revision"],
                        "requestId": str(uuid4()),
                        "scene": bs,
                    },
                    token="bob",
                )
                async with db.transaction() as s:
                    bob_row = (
                        (
                            await s.execute(
                                text(
                                    "SELECT model_key FROM workbench.assets WHERE id=CAST(:id AS uuid)"
                                ),
                                {"id": bob["id"]},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    old_op = (
                        (
                            await s.execute(
                                text(
                                    "SELECT id,previous_manifest FROM workbench.asset_write_ops WHERE asset_id=CAST(:id AS uuid) AND state='done'"
                                ),
                                {"id": bob["id"]},
                            )
                        )
                        .mappings()
                        .one()
                    )
                    assert bob_row["model_key"].startswith("robotic_workshop/3d_workbench/ops/")
                    assert "/assets/" + bob["id"] + "/ops/" in bob_row["model_key"]
                    await s.execute(
                        text(
                            "UPDATE workbench.asset_write_ops SET finished_at=clock_timestamp()-interval '2 hours',gc_after=clock_timestamp()-interval '1 hour' WHERE id=:id"
                        ),
                        {"id": old_op["id"]},
                    )
                for _ in range(2):
                    await collect_asset_garbage(db, storage, limit=1)
                with pytest.raises(FileNotFoundError):
                    await storage.get(
                        bucket, old_op["previous_manifest"]["model"]["key"], 32 * 1024**2
                    )
                assert await call(
                    "asset/preview",
                    {
                        "assetId": bob["id"],
                        "expectedRevision": bob_saved["revision"],
                        "view": "front",
                    },
                    token="bob",
                )
                # Explicit cross-team admin can import, inspect, frame, rename,
                # save and delete models without impersonating target membership.
                denied = {**form, "name": "NoImplicitTarget", "requestId": str(uuid4())}
                await call("asset/import", token="admin", files=f, data=denied, code=403)
                # The official token remains valid, but its Admin claim is removed
                # after real MinIO I/O. No candidate may become visible or saved.
                revoked_form = {**form, "name": "RevokedImport", "requestId": str(uuid4())}
                await call(
                    "asset/import", token="revoked-writer", scope=ids[1],
                    files=f, data=revoked_form, code=403,
                )
                assert revoked_writer_calls == 2
                discarded = await row_for("assets", revoked_form["requestId"])
                assert discarded["workspace_id"] == ids[1]
                assert discarded["created_by"] == "revoked-writer"
                assert discarded["state"] == "discarded" and discarded["file_manifest"] is None
                assert discarded["creation_owner"] is None and discarded["retired_creations"]
                async with db.transaction() as s:
                    assert await s.scalar(text("""
                        SELECT count(*) FROM workbench.user_roles
                        WHERE nt='revoked-writer'
                    """)) == 0
                delegated = await call(
                    "asset/import", token="admin", scope=ids[1], files=f,
                    data={**form, "name": "AdminTarget", "requestId": str(uuid4())},
                )
                assert render.display_scopes[-1] == str(ids[1])
                await call("asset/detail", {"assetId": delegated["id"]}, token="admin", scope=ids[0], code=404)
                await call("asset/detail", {"assetId": delegated["id"]}, token="alice", code=404)
                opened = await call("editor/open", {"assetId": delegated["id"]}, token="admin", scope=ids[1])
                assert opened["editable"] is True
                await call("editor/frame", {"frameSeq": 1, "scene": opened["scene"], "view": "front"}, token="admin", scope=ids[1])
                rename = await call(
                    "asset/rename", {"assetId": delegated["id"], "name": "AdminRenamed",
                    "expectedRevision": 0, "requestId": str(uuid4())}, token="admin", scope=ids[1],
                )
                reopened = await call("editor/open", {"assetId": delegated["id"]}, token="admin", scope=ids[1])
                reopened["scene"]["instances"][0]["dimensionsMm"] = [120, 80, 50]
                revised = await call(
                    "editor/save", {"kind": "single", "id": delegated["id"],
                    "expectedRevision": rename["revision"], "requestId": str(uuid4()), "scene": reopened["scene"]},
                    token="admin", scope=ids[1],
                )
                await call(
                    "asset/delete", {"assetId": delegated["id"], "expectedRevision": revised["revision"], "requestId": str(uuid4())},
                    token="admin", scope=ids[1],
                )
                async with db.transaction() as s:
                    actual = (await s.execute(text("""
                        SELECT workspace_id,created_by,last_mutation_actor,deleted_at,model_key
                        FROM workbench.assets WHERE id=CAST(:id AS uuid)
                    """), {"id": delegated["id"]})).mappings().one()
                    assert actual["workspace_id"] == ids[1] and actual["created_by"] == "admin"
                    assert actual["last_mutation_actor"] == "admin" and actual["deleted_at"] is not None
                    assert actual["model_key"].startswith("robotic_workshop/3d_workbench/ops/")
                    assert await s.scalar(text("""
                        SELECT requested_by FROM workbench.asset_write_ops
                        WHERE asset_id=CAST(:id AS uuid) AND state='done'
                    """), {"id": delegated["id"]}) == "admin"
                    await s.execute(text("UPDATE workbench.team_workspaces SET members='[]'::jsonb WHERE id=:id"), {"id": ids[1]})
                assert (await call("access/context", {}, token="bob"))["activeWorkspaceId"] is None
                assert (await call("access/context", {}, token="admin", scope=ids[1]))["permissions"]["canRead"]
        finally:
            await storage.aclose()
            clean = sdk_client(**settings)
            for entry in clean.list_objects_v2(Bucket=bucket).get("Contents", []):
                clean.delete_object(Bucket=bucket, Key=entry["Key"])
            clean.delete_bucket(Bucket=bucket)
            clean.close()
            await db.dispose()

    asyncio.run(main())
