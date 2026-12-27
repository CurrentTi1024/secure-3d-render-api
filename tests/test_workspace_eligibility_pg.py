"""Production API middleware + authoritative PG roster eligibility."""
import asyncio
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from sqlalchemy import text
from starlette.requests import Request
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn

from workshop_api.app import create_v23_app, identity_dependency
from workshop_api.db import V23Database
from workshop_api.generation_routes import generation_v23_router
from workshop_api.generation_service import GenerationV23Service, Scope
from workshop_api.platform.identity import (
    OfficialClaims,
    OfficialIdentityAdapter,
    recheck_workspace,
)
from workshop_api.platform.metadata import create_metadata_router
from workshop_api.v24_callback import apply_callback
from workshop_api.v24_generation_worker import GenerationV24Worker


def test_real_pg_default_eligibility_and_direct_api_gate(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        a, b, c, inactive = [uuid4() for _ in range(4)]
        claims = {
            "member": OfficialClaims('member', "fixture:" + 'member'),
            "no-team": OfficialClaims('no-team', "fixture:" + 'no-team'),
            "inactive": OfficialClaims('inactive', "fixture:" + 'inactive'),
            "admin": OfficialClaims('admin', "fixture:" + 'admin'),
            "own-admin": OfficialClaims('own-admin', "fixture:" + 'own-admin'),
        }

        async def verify(token):
            return claims.get(token)

        identity = OfficialIdentityAdapter(db, verify)
        routes = [create_metadata_router(db, identity),
                  generation_v23_router(None, identity_dependency(identity))]
        app = create_v23_app(db, origin="http://127.0.0.1", identity=identity, routers=routes)
        try:
            async with db.transaction() as s:
                await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES ('admin',1,'fixture'),('own-admin',1,'fixture')"))
                for wid, tid, name, members in (
                    (b, "B", "First display", ["member", "own-admin"]),
                    (a, "A", "Last display", ["member"]),
                    (c, "C", "Private", []),
                ):
                    await s.execute(
                        text("""INSERT INTO workbench.team_workspaces
                        (update_nt,id,official_team_id,team_name,members)
                        VALUES('fixture',:id,:tid,:name,(SELECT coalesce(jsonb_agg(jsonb_build_object('nt',member,'username',NULL) ORDER BY member),'[]'::jsonb) FROM unnest(CAST(:members AS text[])) AS member))"""),
                        dict(id=wid, tid=tid, name=name, members=members),
                    )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as client:
                async def post(path, actor, body=None, selection=None, expected=None, code=0):
                    headers = {"Authorization": "Bearer " + actor}
                    if selection:
                        headers["X-Workspace-Id"] = str(selection)
                    if expected:
                        headers["X-Expected-Workspace-Id"] = str(expected)
                    res = await client.post("/api/workbench/v1/" + path, json=body or {}, headers=headers)
                    assert res.status_code == 200 and res.json()["code"] == code, (path, res.text[:250])
                    return res.json()["data"]

                member = await post("access/context", "member")
                assert member["activeWorkspaceId"] == str(a)
                assert [r["id"] for r in member["workspaces"]] == [str(a), str(b)]
                assert (await post("access/context", "member", selection=b))["activeWorkspaceId"] == str(b)
                await post("access/context", "member", selection=c, code=403)
                await post("access/context", "member", selection=inactive, code=403)
                implicit_admin = await post("access/context", "admin")
                assert implicit_admin["activeWorkspaceId"] == str(a)
                assert not implicit_admin["permissions"]["canEdit"] and not implicit_admin["readOnly"]
                assert (await post("asset/list", "admin", {"scope":"library"}))["items"] == []
                await post("editor/save", "admin", code=403)
                assert (await post("access/context", "own-admin"))["activeWorkspaceId"] == str(b)
                admin = await post("access/context", "admin", selection=c)
                assert admin["permissions"] == dict(canRead=True, canEdit=True, canSubmitRegistration=False)
                assert len(admin["workspaces"]) == 3
                assert (await post("asset/list", "member", {"scope":"library"}))["items"] == []
                assert (await post("config/query", "member", {"group":"vendor"}))["items"] is not None
                for actor in ("no-team", "inactive"):
                    context = await post("access/context", actor)
                    assert context["workspaces"] == [] and context["activeWorkspaceId"] is None
                    assert await post("access/context", actor, selection=a) == context
                    assert context["permissions"] == dict(canRead=False, canEdit=False, canSubmitRegistration=False)
                    assert not context["libraryAdmin"] and not context["features"]["surfaceCut"]
                    for path, body in (
                        ("asset/list", {"scope":"library"}),
                        ("asset/list", {"scope":"single"}),
                        ("asset/detail", {"assetId":str(a),"source":"library"}),
                        ("asset/preview", {"assetId":str(a),"source":"library","view":"iso"}),
                        ("config/query", {"group":"vendor"}),
                        ("job/list", {}),
                        ("job/text-create", {}),
                        ("editor/frame", {}),
                        ("asset/import", {}),
                        ("library/upload", {}),
                    ):
                        await post(path, actor, body, code=403)
                async with db.transaction() as s:
                    await s.execute(text("UPDATE workbench.team_workspaces SET read_only=true WHERE id=:a"), {"a": a})
                for actor in ("member",):
                    context = await post("access/context", actor, selection=a)
                    assert context["readOnly"] and context["permissions"] == dict(canRead=True, canEdit=False, canSubmitRegistration=False)
                    assert context["workspaces"][0]["readOnly"]
                    assert not context["workspaces"][1]["readOnly"]
                    assert (await post("asset/list", actor, {"scope":"library"}, selection=a))["items"] == []
                    for path in ("job/create", "job/text-create", "job/retry", "job/decide",
                                 "asset/import", "asset/rename", "asset/delete", "editor/save",
                                 "editor/open", "editor/frame",
                                 "editor/surface-cut-source", "editor/surface-cut-preview",
                                 "editor/surface-cut-cancel", "editor/surface-cut-apply"):
                        await post(path, actor, selection=a, code=403)
                    assert (await post("access/context", actor, selection=b))["permissions"]["canEdit"]
                admin_frozen = await post("access/context", "admin", selection=a)
                assert admin_frozen["libraryAdmin"] and not admin_frozen["readOnly"]
                assert admin_frozen["permissions"] == dict(canRead=True, canEdit=True, canSubmitRegistration=False)
                assert all(not w["readOnly"] for w in admin_frozen["workspaces"])
                assert (await post("access/context", "admin"))["permissions"]["canEdit"] is False
                await post("editor/save", "admin", code=403)  # explicit foreign selection still required
                async with db.transaction() as s:
                    await s.execute(text("""UPDATE workbench.common_configs
                        SET value_json=jsonb_build_object('readOnly',true) WHERE config_group='workshop_policy'"""))
                context = await post("access/context", "admin", selection=b)
                assert not context["readOnly"] and context["libraryAdmin"]
                assert context["permissions"] == dict(canRead=True, canEdit=True, canSubmitRegistration=False)
                assert all(not w["readOnly"] for w in context["workspaces"])
                own_admin = await post("access/context", "own-admin")
                assert own_admin["permissions"] == dict(canRead=True, canEdit=True, canSubmitRegistration=True)
                assert (await post("asset/list", "admin", {"scope":"library"}, selection=b))["items"] == []
                cfg = await post("config/upsert", "admin", {
                    "requestId": str(uuid4()), "group":"vendor", "key":"admin-frozen-vendor",
                    "displayName":"Admin frozen vendor", "value": {},
                }, selection=b)
                assert cfg["id"]
                member_context = await post("access/context", "member", selection=b)
                assert member_context["readOnly"] and not member_context["permissions"]["canEdit"]
                for path in ("job/text-create", "editor/frame", "asset/import", "config/upsert"):
                    await post(path, "member", selection=b, code=403)
                await post("config/query", "admin", {"group":"workshop_policy"}, selection=b, code=403)
                async with db.transaction() as s:
                    await s.execute(text("""UPDATE workbench.common_configs
                        SET value_json=jsonb_build_object('readOnly',false) WHERE config_group='workshop_policy'"""))
                assert not (await post("access/context", "member", selection=b))["readOnly"]
                assert (await post("access/context", "member", selection=a))["readOnly"]
                async with db.transaction() as s:
                    policy_id = await s.scalar(text("SELECT id FROM workbench.common_configs WHERE config_group='workshop_policy'"))
                await post("config/upsert", "admin", {"requestId":str(uuid4()), "group":"workshop_policy", "key":"read_only", "displayName":"Freeze", "value":{"readOnly":True}}, selection=b, code=403)
                await post("config/delete", "admin", {"requestId":str(uuid4()), "id":str(policy_id), "expectedRevision":0}, selection=b, code=403)
                # When current default is removed, guarded pending operations must
                # fail instead of silently targeting the newly chosen team.
                async with db.transaction() as s:
                    await s.execute(text("UPDATE workbench.team_workspaces SET members='[]'::jsonb WHERE id=:id"), {"id": a})
                await post("access/context", "member", expected=a, code=409)
                assert (await post("access/context", "member"))["activeWorkspaceId"] == str(b)
                async with db.transaction() as s:
                    await s.execute(text("DELETE FROM workbench.team_workspaces"))
                context = await post("access/context", "admin")
                assert not context["permissions"]["canRead"] and not context["libraryAdmin"]
                await post("asset/list", "admin", {"scope":"library"}, code=403)
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_read_only_fences_stale_writes_pauses_admission_and_allows_callback(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        a, b = uuid4(), uuid4()
        class Storage:
            bucket = "workshop-private"

        service = GenerationV23Service(db, Storage(), text_enabled=True, text_callback_enabled=True)
        worker = GenerationV24Worker(service, None, scope="text")
        async def verify(_):
            return OfficialClaims('member', "fixture:" + 'member')

        identity = OfficialIdentityAdapter(db, verify)
        try:
            async with db.transaction() as s:
                for wid, team in ((a,"A"), (b,"B")):
                    await s.execute(text("""INSERT INTO workbench.team_workspaces
                        (update_nt,id,official_team_id,team_name,members)
                        VALUES('fixture',:id,:team,:team,jsonb_build_array(jsonb_build_object('nt','member','username',NULL)))"""), {"id":wid,"team":team})
                await s.execute(text("""UPDATE workbench.job_runtime_config SET max_active=10,
                     max_starts=100,worker_max_active=10,rate_paused_until=NULL,admission_timestamps='[]'::jsonb"""))
                await s.execute(text("""UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24',
                    admission_open=true WHERE scope='text'"""))
            scope_a = Scope(a, "member", "A", True, member_verified=True)
            scope_b = Scope(b, "member", "B", True, member_verified=True)
            await service.create_text(scope_a, uuid4(), "First", "Make a hinge")
            await service.create_text(scope_b, uuid4(), "Second", "Make a bracket")
            request = Request({"type":"http","headers":[(b"authorization",b"Bearer member")]})
            p = await identity.resolve(request)
            # Freeze and authorized writes share the same team row lock. A write
            # already admitted may commit first; the freeze then fences stale requests.
            started = asyncio.Event()

            async def freeze_team():
                async with db.transaction() as s:
                    started.set()
                    await s.execute(text("UPDATE workbench.team_workspaces SET read_only=true WHERE id=:a"), {"a":a})

            async with db.transaction() as s:
                await recheck_workspace(s, p)
                freeze = asyncio.create_task(freeze_team())
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.sleep(0.05)
                assert not freeze.done()
            await asyncio.wait_for(freeze, 2)
            async with db.transaction() as s:
                with pytest.raises(HTTPException) as exc:
                    await recheck_workspace(s, p)
                assert exc.value.status_code == 403
                assert await recheck_workspace(s, p, write=False) == a
            with pytest.raises(HTTPException) as exc:
                await service.create_text(scope_a, uuid4(), "Forbidden", "Make a bracket")
            assert exc.value.status_code == 403
            # Frozen earlier job must not block the later eligible team.
            claimed = await worker.claim()
            assert claimed.values["workspace_id"] == b
            payload = worker.payload(claimed)
            assert await worker.mark_sent(claimed, payload)
            async with db.transaction() as s:
                await s.execute(text("""UPDATE workbench.common_configs
                     SET value_json=jsonb_build_object('readOnly',true) WHERE config_group='workshop_policy'"""))
            assert await worker.claim() is None
            from workshop_api.generation_input import digest
            ids = dict(requestId=str(claimed.id), dispatchId=payload["dispatchId"], executionId=str(uuid4()))
            ack = await apply_callback(db, {**ids, "event":"claim", "requestSha256":digest({k:v for k,v in payload.items() if k!="dispatchId"})}, source_scope="text")
            assert ack["granted"]
            await apply_callback(db, {**ids,"event":"failed","errorCode":"TEST_FAIL","errorMessage":"Confirmed failed."}, source_scope="text")
            async with db.transaction() as s:
                assert await s.scalar(text("SELECT count(*) FROM workbench.job_execute_log WHERE state='queued'")) == 1
                assert await s.scalar(text("SELECT count(*) FROM workbench.job_execute_log WHERE state='failed'")) == 1
                await s.execute(text("""UPDATE workbench.common_configs
                    SET value_json=jsonb_build_object('readOnly',false) WHERE config_group='workshop_policy'"""))
            assert await worker.claim() is None  # team A remains frozen
            async with db.transaction() as s:
                await s.execute(text("UPDATE workbench.team_workspaces SET read_only=false WHERE id=:a"), {"a":a})
            assert (await worker.claim()).values["workspace_id"] == a
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_migration_rollback_refuses_active_freeze(dsn):
    alembic(dsn, "upgrade", "0011_admin_readonly_bypass")
    with psycopg.connect(dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("""UPDATE workshop.common_configs SET value_json=jsonb_build_object('readOnly','true')
                            WHERE config_group='workshop_policy'""")
        conn.execute("""UPDATE workshop.common_configs SET value_json=jsonb_build_object('readOnly',true)
                        WHERE config_group='workshop_policy'""")
    failed = alembic(dsn, "downgrade", "0009_prompt_check_conversations", ok=False)
    assert "Cannot downgrade while the workshop is read-only" in failed.stderr
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("""UPDATE workshop.common_configs SET value_json=jsonb_build_object('readOnly',false)
                        WHERE config_group='workshop_policy'""")
    alembic(dsn, "downgrade", "0009_prompt_check_conversations")
    alembic(dsn, "upgrade", "head")

def test_admin_readonly_override_queues_only_exact_active_grant(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        db = V23Database(dsn, allow_local_plaintext=True)
        a = uuid4()

        class Storage:
            bucket = "workshop-private"

        async def verify(token):
            return OfficialClaims('admin', "fixture:" + 'admin') if token == "admin" else OfficialClaims('member', "fixture:" + 'member')

        identity = OfficialIdentityAdapter(db, verify)
        service = GenerationV23Service(db, Storage(), text_enabled=True, text_callback_enabled=True)
        worker = GenerationV24Worker(service, None, scope="text")
        def request(token):
            return Request({"type":"http","headers":[(b"authorization",f"Bearer {token}".encode()),
                                                    (b"x-workspace-id",str(a).encode())]})
        async def admin_scope():
            p = await identity.resolve(request("admin"))
            return Scope(a, p.nt, "A", p.can_edit, p.is_admin, p.explicit_workspace,
                         p.owns_active_team, p.admin_role_create_time)

        try:
            async with db.transaction() as s:
                await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('admin',1,'fixture')"))
                await s.execute(text("""INSERT INTO workbench.team_workspaces
                    (update_nt,id,official_team_id,team_name,members)
                    VALUES('fixture',:id,'A','A',jsonb_build_array(jsonb_build_object('nt','member','username',NULL)))"""), {"id":a})
                await s.execute(text("""UPDATE workbench.job_runtime_config SET max_active=10,
                     max_starts=100,worker_max_active=10,rate_paused_until=NULL,admission_timestamps='[]'::jsonb"""))
                await s.execute(text("""UPDATE workbench.job_runtime_config SET provider_protocol='callback_v24',
                    admission_open=true WHERE scope='text'"""))
            member_scope = Scope(a, "member", "A", True, member_verified=True)
            await service.create_text(member_scope, uuid4(), "Member first", "Make a hinge")
            async with db.transaction() as s:
                await s.execute(text("UPDATE workbench.team_workspaces SET read_only=true WHERE id=:a"), {"a":a})
                await s.execute(text("""UPDATE workbench.common_configs
                    SET value_json=jsonb_build_object('readOnly',true) WHERE config_group='workshop_policy'"""))
            first = await admin_scope()
            assert first.can_edit and first.admin_role_create_time
            await service.create_text(first, uuid4(), "Revoked admin", "Make a clamp")
            async with db.transaction() as s:
                await s.execute(text("DELETE FROM workbench.user_roles WHERE nt='admin'"))
            with pytest.raises(HTTPException):
                await identity.resolve(request("admin"))
            assert await worker.claim() is None
            with pytest.raises(HTTPException) as exc:
                await service.create_text(first, uuid4(), "Stale admin", "Make a clamp")
            assert exc.value.status_code == 403
            async with db.transaction() as s:
                await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('admin',1,'fixture')"))
            new = await admin_scope()
            assert new.admin_role_create_time != first.admin_role_create_time
            await service.create_text(new, uuid4(), "Current admin", "Make a clamp")
            # Worker must not wait on a concurrently held grant while holding
            # the runtime lock; skip the contested permit and retry later.
            async with db.transaction() as s:
                await s.execute(text("SELECT create_time FROM workbench.user_roles WHERE create_time=:id FOR UPDATE"),
                                {"id":new.admin_role_create_time})
                assert await asyncio.wait_for(worker.claim(), 2) is None
            claimed = await worker.claim()
            assert claimed.values["requested_by"] == "admin"
            assert claimed.values["readonly_bypass_role_create_time"] == new.admin_role_create_time
            assert await worker.claim() is None
            async with db.transaction() as s:
                records = (await s.execute(text("""SELECT requested_by,state,readonly_bypass_role_create_time
                    FROM workbench.job_execute_log ORDER BY attempt_no,id"""))).mappings().all()
                assert len(records) == 3
                assert any(r["requested_by"]=="member" and r["state"]=="queued" and r["readonly_bypass_role_create_time"] is None for r in records)
                assert any(r["readonly_bypass_role_create_time"]==first.admin_role_create_time and r["state"]=="queued" for r in records)
        finally:
            await db.dispose()
    asyncio.run(scenario())
