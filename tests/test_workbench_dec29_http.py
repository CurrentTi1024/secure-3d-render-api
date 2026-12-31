"""Dec 29 authorization, operator links, and ISO presentation; disposable PG only."""

import asyncio
import hashlib
import json
import struct
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from workbench_fixtures import alembic
from workbench_fixtures import dsn as dsn

from workshop_api.app import create_workbench_app
from workshop_api.db import WorkbenchDatabase
from workshop_api.generation_input import name_suffix
from workshop_api.generation_service import GenerationService, Scope, row, run
from workshop_api.platform.editor import create_editor_router
from workshop_api.platform.identity import OfficialClaims, OfficialIdentityAdapter
from workshop_api.platform.metadata import (
    assert_name_available,
    create_metadata_router,
    normalized_name,
    resource_link,
    resource_links,
)
from workshop_api.platform.roles import create_role_router
from workshop_api.platform.teams import create_team_router
from workshop_api.preview_views import PREVIEW_VIEWS
from workshop_api.v24_generation_worker import GenerationV24Worker


@pytest.mark.parametrize("url", ["javascript:alert(1)", "https://u:p@example.com/", "http://",
                                  "https://example.com\\bad", "https://example.com/\n"])
def test_resource_link_rejects_unsafe_url(url):
    row = {"id": uuid4(), "config_key": "test", "config_value": {"label": "Robot", "url": url}}
    assert resource_link(row) is None


def test_resource_links_array_preserves_ids_and_skips_invalid_entries():
    uid = str(uuid4())
    entries = [
        {"id": uid, "key": "one", "label": "First", "url": "https://example.com/"},
        {"key": "new", "label": "New", "url": "https://example.com/new"},
        {"key": "invalid", "label": "Invalid", "url": "https://u:p@example.com/"},
        {"key": "hidden", "label": "Hidden", "url": "https://example.com/", "is_active": False},
        {"key": "new", "label": "Duplicate", "url": "https://example.com/"},
        None,
    ]
    result = resource_links(entries)
    assert [x["key"] for x in result] == ["one", "new"]
    assert result[0]["id"] == uid
    assert result == resource_links(entries)


def test_consolidate_live_vendor_directory_without_losing_operator_edits(dsn):
    import psycopg

    alembic(dsn, "upgrade", "0021_media_file_types")
    with psycopg.connect(dsn) as conn:
        conn.execute("""UPDATE workbench.common_configs SET sort_order=-1,
            config_value='{"label":"Custom","url":"https://example.com/custom"}'
            WHERE config_group='robot_library_link' AND config_key='fanuc'""")
        conn.execute("""UPDATE workbench.common_configs SET is_active=false
            WHERE config_group='robot_library_link' AND config_key='abb'""")
        conn.execute("""INSERT INTO workbench.common_configs
            (id,config_group,config_key,config_value,updated_by)
            VALUES(gen_random_uuid(),'robot_library_link','links',
            '{"label":"Existing links","url":"https://example.com/"}','fixture')""")
        original = conn.execute("""SELECT id::text,config_key,config_value,is_active
            FROM workbench.common_configs WHERE config_group='robot_library_link'
            ORDER BY sort_order,config_key,id""").fetchall()
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("""SELECT config_key,config_value FROM workbench.common_configs
            WHERE config_group='robot_library_link'""").fetchall()
        assert len(rows) == 1 and rows[0][0] == "links"
        assert rows[0][1] == [
            {"id": ident, "key": key, **value, "is_active": active}
            for ident, key, value, active in original
        ]


def test_links_permissions_and_case_insensitive_roles(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        vendor, category = uuid4(), uuid4()
        published, unlisted, environment = uuid4(), uuid4(), uuid4()
        objects = {}

        def desc(key, data, typ):
            objects[key] = SimpleNamespace(data=data, content_type=typ)
            return dict(key=key, bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
                        contentType=typ, etag="fixture")

        def manifest(asset):
            return {"model": desc(f"fixture/{asset}/model.glb", b"fixture-glb",
                                  "model/gltf-binary"),
                    "views": {v: desc(f"fixture/{asset}/{v}.png", v.encode(), "image/png")
                              for v in PREVIEW_VIEWS}, "extras": [], "dependencies": []}

        class Storage:
            bucket = "fixture-bucket"
            async def get(self, bucket, key, limit):
                assert bucket == self.bucket and len(objects[key].data) <= limit
                return objects[key]

        async def verify(token):
            return OfficialClaims(token, "fixture:" + token) if token.lower() in (
                "member", "operator", "ordinaryadmin"
            ) else None

        try:
            async with db.transaction() as tx:
                await tx.execute(text("""INSERT INTO workbench.team_workspaces
                    (team_id,team_name,members,updated_by)
                    VALUES('TEAM','Team','[{"nt":"member","username":"Member"}]','seed')"""))
                await tx.execute(text("""INSERT INTO workbench.user_roles(nt,role,priority,updated_by)
                    VALUES('operator','admin',0,'seed'),('ordinaryadmin','admin',1,'seed')"""))
                for id_, group in ((vendor, "vendor"), (category, "category")):
                    await tx.execute(text("""INSERT INTO workbench.common_configs
                        (id,config_group,config_key,config_value,updated_by)
                        VALUES(:id,:group,'regression','"Test"','seed')"""),
                        {"id": id_, "group": group})
                for asset, status, asset_type in ((published,"published","robot"), (unlisted,"unlisted","robot"), (environment,"published","fab_static")):
                    await tx.execute(text("""INSERT INTO workbench.robot_library_assets
                        (id,vendor_id,category_id,name,format,bucket,file_manifest,status,created_by,updated_by,asset_type)
                        VALUES(:id,:vendor,:category,:name,'glb','fixture-bucket',CAST(:manifest AS jsonb),
                               :status,'seed','seed',:asset_type)"""),
                        {"id": asset, "vendor": vendor, "category": category, "name": status + (" Fab" if asset_type == "fab_static" else ""),
                         "manifest": json.dumps(manifest(asset)), "status": status, "asset_type": asset_type})
                # DBA updates the one ordered directory without a UI release.
                entries = (await tx.execute(text("""SELECT config_value FROM workbench.common_configs
                    WHERE config_group='robot_library_link' AND config_key='links'"""))).scalar_one()
                by_key = {entry["key"]: entry for entry in entries}
                fanuc = by_key.pop("fanuc")
                fanuc.update(label="FANUC updated", url="https://example.com/fanuc")
                by_key["abb"]["is_active"] = False
                by_key["denso"]["url"] = "https://u:p@example.com/"
                entries = [fanuc, *by_key.values()]
                await tx.execute(text("""UPDATE workbench.common_configs
                    SET config_value=CAST(:entries AS jsonb)
                    WHERE config_group='robot_library_link' AND config_key='links'"""),
                    {"entries": json.dumps(entries)})

            # Direct DB entry cannot create duplicate grants by case.
            with pytest.raises(IntegrityError):
                async with db.transaction() as tx:
                    await tx.execute(text("""INSERT INTO workbench.user_roles(nt,role,priority,updated_by)
                        VALUES('OPERATOR','admin',1,'seed')"""))

            identity = OfficialIdentityAdapter(db, verify)
            app = create_workbench_app(db, origin="https://workbench.invalid", identity=identity,
                routers=[create_metadata_router(db,identity,Storage()),
                         create_role_router(db,identity),
                         create_team_router(db,identity)])
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                        base_url="https://workbench.invalid") as client:
                    async def call(actor, path, body):
                        return await client.post("/api/workbench/v1/"+path,json=body,
                            headers={"Authorization":"Bearer "+actor})

                    async def data(actor, path, body, expected=0):
                        r = await call(actor,path,body)
                        assert r.status_code == 200
                        result = r.json()
                        assert result["code"] == expected, result
                        return result["data"]

                    member = await data("MEMBER", "access/context", {})
                    assert member["activeTeamId"] == "TEAM" and not member["isAdmin"]
                    assert member["editorLimits"] == {"maxSceneInstances":48}
                    assert member["features"] == {"surfaceCut":False, "multiImageGeneration":True,
                        "multiImageMaxImages":16, "multiImageMaxBytes":104857600}
                    operator = await data("OpErAtOr", "access/context", {})
                    assert operator["isAdmin"] and operator["isSuperAdmin"]
                    assert operator["features"] == {"surfaceCut":False, "multiImageGeneration":False}
                    for actor in ("MEMBER","operator","ORDINARYADMIN"):
                        result = await data(actor, "asset/list", {"scope":"library"})
                        assert [item["id"] for item in result["items"]] == [str(published)]
                        assert result["items"][0]["availableViews"] == list(PREVIEW_VIEWS)
                        assert result["items"][0]["assetType"] == "robot"
                        assert result["items"][0]["locked"] and not result["items"][0]["instanceResizeAllowed"]
                        fab = await data(actor, "asset/list", {"scope":"library","assetType":"fab_static"})
                        assert fab["total"] == 1 and [x["id"] for x in fab["items"]] == [str(environment)]
                        assert fab["items"][0]["assetType"] == "fab_static"
                        assert fab["items"][0]["instanceResizeAllowed"] and fab["items"][0]["locked"]
                        assert not fab["items"][0]["editable"]
                        assert next(v for v in fab["vendors"] if v["id"] == str(vendor))["count"] == 1
                        assert result["resourceLinks"][0]["label"] == "FANUC updated"
                        assert result["resourceLinks"][0]["url"] == "https://example.com/fanuc"
                        assert not ({"abb", "denso"} & {item["key"] for item in result["resourceLinks"]})
                    await data("MEMBER","asset/list",{"scope":"library","includeUnlisted":True},403)
                    await data("MEMBER","asset/list",{"scope":"single","assetType":"fab_static"},422)
                    await data("MEMBER","asset/download",{"assetId":str(published),"source":"library",
                                                        "expectedRevision":0},403)
                    delete = {"assetId":str(unlisted),"expectedRevision":0,"requestId":str(uuid4())}
                    await data("MEMBER","library/delete",delete,403)
                    await data("operator","config/query",{"group":"robot_library_link"},403)
                    roster = await data("operator","team/list",{"keyword":"MEMBER"})
                    assert roster["total"] == 1
                    await data("operator","role/create",{"nt":"ORDINARYADMIN"},409)
                    assert (await call("ORDINARYADMIN","asset/download",
                        {"assetId":str(published),"source":"library","expectedRevision":0}
                    )).headers["content-type"] == "application/zip"
                    hidden = await data("ORDINARYADMIN","asset/list",
                                        {"scope":"library","includeUnlisted":True})
                    assert hidden["total"] == 2
                    await data("ORDINARYADMIN","library/delete",delete)
                    assert (await data("operator","asset/list",
                                       {"scope":"library","includeUnlisted":True}))["total"] == 1
        finally:
            await db.dispose()

    asyncio.run(scenario())



def test_worker_admits_multi_image_and_single_in_fifo_and_reconciles(dsn,monkeypatch):
    monkeypatch.setenv("WORKSHOP_MULTI_IMAGE_ENABLED","0")
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = WorkbenchDatabase(dsn, allow_local_plaintext=True)
        store = SimpleNamespace(bucket="fixture-bucket")
        scope = Scope("member","TEAM",True,member_verified=True)
        disabled_service = GenerationService(db,store,callback_enabled=True)
        enabled_service = GenerationService(db,store,callback_enabled=True)

        class NoDispatch:
            async def execute(self, payload, source_type):
                raise AssertionError("Disabled Worker sent ZIP to provider.")

        disabled = GenerationV24Worker(disabled_service, NoDispatch())
        enabled = GenerationV24Worker(enabled_service, NoDispatch())

        async def seed(tx, multi):
            jid, rid = uuid4(), uuid4()
            key = f"fixture/{jid}/source." + ("zip" if multi else "png")
            payload = {"bucket": store.bucket,"mediaKey":key,
                       "selectionKey":f"fixture/{jid}/selection.json",
                       "mediaSha256":"a"*64,"selectionSha256":"b"*64,
                       "mediaContentType":"application/zip" if multi else "image/png"}
            name = "SINGLE-multi" if multi else "SINGLE-single"
            created = await row(tx, """INSERT INTO workbench.generation_jobs(
                    id,team_id,request_id,request_fingerprint,source_type,name,input_payload,
                    input_state,created_by,updated_by)
                    VALUES(:id,'TEAM',:rid,:fp,'image',:name,CAST(:payload AS jsonb),
                    'ready','member','member') RETURNING created_at""",
                    id=jid,rid=rid,fp="c"*64,name=name,payload=json.dumps(payload))
            await enabled_service.enqueue_attempt(tx,scope,jid,1,rid,"c"*64,"glb",
                                                   created["created_at"],name)
            return jid

        try:
            async with db.transaction() as tx:
                await run(tx, """INSERT INTO workbench.team_workspaces
                    (team_id,team_name,members,updated_by)
                    VALUES('TEAM','Team','[{"nt":"member","username":"Member"}]','seed')""")
                await run(tx, "UPDATE workbench.job_runtime_config SET max_active=4,admission_open=true")
                await run(tx, "UPDATE workbench.job_runtime_config SET worker_max_active=4 WHERE scope='image_video'")
                multi = await seed(tx, True)
                single = await seed(tx, False)
                await run(tx, """UPDATE workbench.job_execute_log SET due_at=clock_timestamp()-interval '5 seconds'
                    WHERE job_id=:job""",job=multi)
            dispatch = await enabled.claim()
            assert dispatch.values["job_id"] == multi
            assert enabled.payload(dispatch)["input"]["mediaKey"].endswith("source.zip")
            selected = await disabled.claim()
            assert selected.values["job_id"] == single
            # A process crash after admission still follows the same bounded
            # ungranted-expiry retry mechanism, independent of source format.
            async with db.transaction() as tx:
                await run(tx, """UPDATE workbench.job_execute_log SET due_at=clock_timestamp(),
                    lease_until=clock_timestamp()-interval '1 second',
                    dispatch_deadline=clock_timestamp()-interval '1 second' WHERE id=:id""",id=dispatch.id)
            assert await disabled.tick()
            async with db.transaction() as tx:
                q = await row(tx,"SELECT * FROM workbench.job_execute_log WHERE id=:id",id=dispatch.id)
                assert q["state"] == "queued" and q["admitted_at"] is None and q["dispatch_id"] is None
                assert q["dispatch_retry_count"] == dispatch.values["dispatch_retry_count"]+1
                await run(tx,"UPDATE workbench.job_execute_log SET due_at=clock_timestamp() WHERE id=:id",id=dispatch.id)
            resumed = await enabled.claim()
            assert resumed.id == dispatch.id and resumed.values["dispatch_id"] != dispatch.values["dispatch_id"]
            # Already-granted work remains eligible for reconciliation.
            async with db.transaction() as tx:
                await run(tx, """UPDATE workbench.job_execute_log SET state='running',
                    execution_id=:execution,claimed_at=clock_timestamp(),due_at=clock_timestamp(),
                    lease_until=clock_timestamp()-interval '1 second' WHERE id=:id""",id=resumed.id,
                    execution=uuid4())
            reconcile = await disabled.claim()
            assert reconcile.id == resumed.id and reconcile.values["state"] == "running"
            assert reconcile.values["released_at"] is None
        finally:
            await db.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["", "  ", "SINGLE-X", "ＡＳＳＥＭＢＬＹ-X", "a\nb", "a\x00b", "a\u200bb", "x"*129])
def test_all_workspace_name_inputs_reject_same_invalid_suffix(value):
    for validate in (name_suffix,lambda x:normalized_name(x,suffix=True)):
        with pytest.raises(HTTPException) as err:
            validate(value)
        assert err.value.status_code==422


@pytest.mark.parametrize("value", ["a/b", "a:b", 'a"b', "a?b", "name<>", "標準臂 (R/L)"])
def test_all_workspace_name_inputs_accept_printable_display_punctuation(value):
    for validate in (name_suffix, lambda x: normalized_name(x,suffix=True)):
        assert validate(value) == value


def test_workspace_name_lock_rejects_concurrent_generation_and_cross_flow_import(dsn):
    alembic(dsn,"upgrade","head")

    async def scenario():
        db=WorkbenchDatabase(dsn,allow_local_plaintext=True)
        storage=SimpleNamespace(bucket="fixture-bucket")
        service=GenerationService(db,storage,text_enabled=True,callback_enabled=True,text_callback_enabled=True)
        async def verify(token):
            return OfficialClaims("member","fixture-member") if token=="member" else None
        identity=OfficialIdentityAdapter(db,verify)
        app=create_workbench_app(db,origin="https://workbench.invalid",identity=identity,
            routers=[create_editor_router(db,identity,storage,None,seven_views=True)])
        try:
            async with db.transaction() as tx:
                await run(tx,"""INSERT INTO workbench.team_workspaces(team_id,team_name,members,updated_by)
                    VALUES('TEAM','Team','[{"nt":"member","username":"Member"}]','seed')""")
            scope=Scope("member","TEAM",True,member_verified=True)
            result=await asyncio.gather(
                service.create_text(scope,uuid4()," Ｆｏｏ  Bar ","A first fixture",{"format":"urdf"}),
                service.create_text(scope,uuid4(),"foo bar","A second fixture",{"format":"urdf"}),
                return_exceptions=True,
            )
            assert sum(isinstance(x,dict) for x in result)==1,result
            rejected=[x for x in result if isinstance(x,HTTPException)]
            assert len(rejected)==1 and rejected[0].status_code==409
            assert rejected[0].detail=="This model name is already in use in the workspace."
            # Exact same displayed name is reserved by the queued generation;
            # even a separate import request must be rejected before Render.
            payload=b'{}  '
            glb=struct.pack("<4sII",b"glTF",2,20+len(payload))+struct.pack("<I4s",len(payload),b"JSON")+payload
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="https://workbench.invalid",headers={"Authorization":"Bearer member", "X-Team-Id":"TEAM"}) as client:
                imported=await client.post("/api/workbench/v1/asset/import",data={
                    "name":" FOO BAR ","kind":"single","requestId":str(uuid4()),
                    "mediaSha256":hashlib.sha256(glb).hexdigest()},files={"file":("model.glb",glb,"model/gltf-binary")})
                assert imported.json()["code"]==409,imported.text
                assert imported.json()["message"]=="This model name is already in use in the workspace."
            async with db.transaction() as tx:
                assert (await row(tx,"SELECT count(*) n FROM workbench.generation_jobs WHERE team_id='TEAM'"))["n"]==1
                asset_rows=await row(tx,"""SELECT count(*) n,count(*) FILTER (WHERE a.source='ai' AND a.state='staging') generated
                    FROM workbench.team_assets ta JOIN workbench.assets a ON a.id=ta.asset_id WHERE ta.team_id='TEAM'""")
                # A queued generation legitimately reserves one staging asset;
                # the rejected import must not introduce any second asset.
                assert asset_rows["n"]==asset_rows["generated"]==1
                # Distinct full displayed type prefix is a distinct name.
                await assert_name_available(tx,"TEAM","ASSEMBLY-Foo Bar")
        finally:
            await db.dispose()
    asyncio.run(scenario())
