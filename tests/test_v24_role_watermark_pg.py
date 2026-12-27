"""Stage4 identity ordering against isolated real PostgreSQL, no official IdP."""

import asyncio
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException
from sqlalchemy import text
from starlette.requests import Request
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn  # disposable loopback fixture

from workshop_api.db import V23Database
from workshop_api.generation_service import GenerationV23Service, Scope
from workshop_api.platform.identity import (
    OfficialClaims,
    OfficialIdentityAdapter,
    recheck_admin,
    recheck_workspace,
)


def request(token, workspace=None):
    headers = [(b"authorization", b"Bearer " + token.encode())]
    if workspace is not None:
        headers.append((b"x-workspace-id", str(workspace).encode()))
    return Request({"type": "http", "headers": headers})


def test_admin_observation_order_and_grant_fence(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        first = V23Database(dsn, allow_local_plaintext=True)
        actor, workspace = "watermark-actor", uuid4()
        started, release = asyncio.Event(), asyncio.Event()

        async def verify(token):
            if token == "delayed":
                started.set()
                await release.wait()
            return OfficialClaims(actor, "fixture:"+actor)

        adapter = OfficialIdentityAdapter(first,verify)
        try:
            async with first.transaction() as s:
                await s.execute(text("INSERT INTO workbench.team_workspaces(update_nt,id,official_team_id,team_name,members) VALUES('fixture',:w,'foreign','foreign',jsonb_build_array(jsonb_build_object('nt','other','username',NULL)))"),{"w":workspace})
            pending = asyncio.create_task(adapter.resolve(request("delayed",workspace)))
            await asyncio.wait_for(started.wait(),5)
            async with first.transaction() as s:
                await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(:nt,1,'fixture')"),{"nt":actor})
            release.set()
            old=await pending
            assert old.is_admin and old.admin_role_create_time
            scope=Scope(workspace,actor,"foreign",True,True,True,False,old.admin_role_create_time)
            service=GenerationV23Service(first,None)
            async with first.transaction() as s:
                await recheck_admin(s,old)
                await recheck_workspace(s,old)
                await service.check_scope(s,scope,write=True)
                await s.execute(text("DELETE FROM workbench.user_roles WHERE nt=:nt"),{"nt":actor})
            async with first.transaction() as s:
                await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(:nt,1,'fixture')"),{"nt":actor})
            new=await adapter.resolve(request("true",workspace))
            assert new.admin_role_create_time != old.admin_role_create_time
            for check in (lambda s: recheck_admin(s,old),lambda s: recheck_workspace(s,old),lambda s: service.check_scope(s,scope)):
                async with first.transaction() as s:
                    with pytest.raises(HTTPException) as exc:
                        await check(s)
                    assert exc.value.status_code == 403
            async with first.transaction() as s:
                await recheck_admin(s,new)
                await recheck_workspace(s,new)
        finally:
            release.set()
            await first.dispose()
    asyncio.run(scenario())
    result=alembic(dsn,"downgrade","0006_text_callback_scope",ok=False)
    assert "Team roster cutover is irreversible" in (result.stdout+result.stderr)


def test_watermark_backfill_and_pristine_downgrade(dsn):
    alembic(dsn, "upgrade", "0006_text_callback_scope")
    with psycopg.connect(dsn) as conn:
        conn.execute("""INSERT INTO workshop.workspace_role_grants
            (nt,role,granted_by,granted_at,revoked_by,revoked_at)
            VALUES ('old','admin','test','2020-01-01T00:00:00Z','test','2020-01-02T00:00:00Z')""")
    alembic(dsn, "upgrade", "0007_v24_role_watermark")
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT observed_at=revoked_at FROM workshop.workspace_role_grants"
        ).fetchone() == (True,)
    alembic(dsn, "downgrade", "0006_text_callback_scope")
    # Independently verify Stage2's older scope downgrade guard without losing
    # Stage4 role evidence from an actual runtime database.
    with psycopg.connect(dsn) as conn:
        conn.execute("""UPDATE workshop.job_runtime_config SET provider_protocol='callback_v24'
            WHERE scope='text'""")
    result = alembic(dsn, "downgrade", "0005_v24_iso_views", ok=False)
    assert "Cannot downgrade while Text callback evidence or gate exists" in (
        result.stdout + result.stderr
    )


def test_expected_workspace_guard_across_real_replicas(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        first = V23Database(dsn, allow_local_plaintext=True)
        second = V23Database(dsn, allow_local_plaintext=True)
        actor = "guard-member"
        a_id, b_id = uuid4(), uuid4()

        async def verify(token):
            if token == "guard-admin":
                return OfficialClaims('guard-admin', "fixture:" + 'guard-admin')
            return OfficialClaims(actor, "fixture:" + actor, name='Guard member')

        def expected(ident, token="guard-member"):
            return Request({"type": "http", "headers": [
                (b"authorization", b"Bearer " + token.encode()),
                (b"x-expected-workspace-id", str(ident).encode()),
            ]})

        a = OfficialIdentityAdapter(first, verify)
        b = OfficialIdentityAdapter(second, verify)
        try:
            async with first.transaction() as session:
                await session.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES('guard-admin',1,'fixture')"))
                for ident, team in ((a_id, "A"), (b_id, "B")):
                    await session.execute(
                        text("""INSERT INTO workbench.team_workspaces
                        (update_nt,id,official_team_id,team_name,members)
                        VALUES('fixture',:id,:team,:team,(SELECT coalesce(jsonb_agg(jsonb_build_object('nt',member,'username',NULL) ORDER BY member),'[]'::jsonb) FROM unnest(CAST(:members AS text[])) AS member))"""),
                        {"id": ident, "team": team, "members": [actor] if team == "A" else []},
                    )
            original = expected(a_id)
            principal = await a.resolve(original)
            assert principal.workspace_id == a_id and not principal.explicit_workspace
            assert principal.actor_name == "Guard member"
            # An additional later-sorted membership preserves the current deterministic default.
            async with second.transaction() as session:
                await session.execute(text("UPDATE workbench.team_workspaces SET members=jsonb_build_array(jsonb_build_object('nt',CAST(:actor AS text),'username',NULL)) WHERE id=:id"), {"actor": actor, "id": b_id})
            assert (await a.resolve(request("guard-member"))).workspace_id == a_id
            assert (await a.resolve_fresh(original)).workspace_id == a_id
            async with first.transaction() as session:
                await session.execute(text("UPDATE workbench.team_workspaces SET members='[]'::jsonb WHERE id=:id"), {"id": a_id})
            assert (await b.resolve(expected(b_id))).workspace_id == b_id
            with pytest.raises(HTTPException) as denied:
                await b.resolve(expected(a_id))
            assert denied.value.status_code == 409
            implicit_admin = await b.resolve(expected(a_id, token="guard-admin"))
            assert implicit_admin.can_read and not implicit_admin.can_edit
            # Explicit administrator delegation can choose any active team.
            admin = await b.resolve(request("guard-admin", a_id))
            assert admin.is_admin and admin.explicit_workspace and admin.can_edit
        finally:
            await first.dispose()
            await second.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("role_change", ["refresh", "revoke", "regrant"])
def test_admin_read_snapshot_retry_preserves_grant_fence(dsn, role_change):
    """Real PostgreSQL 40001 on four concurrent ASGI list/count/facet transactions.

    Pin each read's actual REPEATABLE READ snapshot immediately before the
    actual role SELECT FOR SHARE. Another connection commits a role UPDATE.
    The old snapshots fail with real SQLSTATE 40001; the route must repeat the
    *whole* read transaction with the same verified grant, never a newer one.
    """
    from contextlib import asynccontextmanager

    import httpx
    from sqlalchemy.exc import DBAPIError

    from workshop_api.app import create_v23_app
    from workshop_api.platform.metadata import create_metadata_router

    alembic(dsn, "upgrade", "head")

    async def scenario():
        first = V23Database(dsn, allow_local_plaintext=True)
        second = V23Database(dsn, allow_local_plaintext=True)
        workspace, actor = uuid4(), "concurrent-read-admin"
        requests = [
            ("/api/workbench/v1/asset/list", {"scope": "single"}),
            ("/api/workbench/v1/asset/list", {"scope": "assembly"}),
            ("/api/workbench/v1/asset/list", {"scope": "library", "includeUnlisted": True}),
            ("/api/workbench/v1/config/query", {"group": "vendor", "includeInactive": True}),
        ]
        rounds = 3 if role_change == "refresh" else 1
        arrived = [asyncio.Event() for _ in range(rounds)]
        release = [asyncio.Event() for _ in range(rounds)]
        snapshots, guard_attempts, failures = [], [], []
        tasks = []

        async def verify(token):
            return OfficialClaims(actor, "fixture:" + actor)

        try:
            async with first.transaction() as s:
                await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(:nt,1,'fixture')"),{"nt":actor})
                await s.execute(
                    text("""INSERT INTO workbench.team_workspaces
                        (update_nt,id,official_team_id,team_name,members)
                        VALUES('fixture',:w,'foreign','foreign',jsonb_build_array(jsonb_build_object('nt','other','username',NULL)))"""),
                    {"w": workspace},
                )
            writer = OfficialIdentityAdapter(second, verify)
            principal = await writer.resolve(request("admin", workspace))
            assert principal.is_admin and principal.admin_role_create_time
            assert principal.explicit_workspace and not principal.owns_active_team

            class VerifiedIdentity:
                # The original Principal has already been verified above against
                # actual PG; hold it through the forced transaction race.
                async def resolve(self, req: Request):
                    return principal

            class GuardSession:
                def __init__(self, session):
                    self.session = session

                def __getattr__(self, name):
                    return getattr(self.session, name)

                async def scalar(self, stmt, values=None, **kwargs):
                    query = str(stmt)
                    if "FROM workbench.user_roles" in query and "FOR SHARE" in query:
                        assert values["created"] == principal.admin_role_create_time
                        guard_attempts.append(values["created"])
                        round_index = (len(guard_attempts) - 1) // len(requests)
                        if round_index < rounds:
                            # Establish the same database snapshot that the guard
                            # will use, but do not lock the role row yet.
                            snapshots.append(await self.session.scalar(
                                text("SELECT pg_current_snapshot()::text")
                            ))
                            if len(snapshots) == (round_index + 1) * len(requests):
                                arrived[round_index].set()
                            await asyncio.wait_for(release[round_index].wait(), 10)
                        try:
                            return await self.session.scalar(stmt, values, **kwargs)
                        except DBAPIError as error:
                            failures.append(getattr(error.orig, "sqlstate", None))
                            raise
                    return await self.session.scalar(stmt, values, **kwargs)

            class ReadDB:
                @asynccontextmanager
                async def transaction(self):
                    async with first.transaction() as s:
                        yield GuardSession(s)

                async def check_schema(self):
                    await first.check_schema()

                async def dispose(self):
                    pass

            db, identity = ReadDB(), VerifiedIdentity()
            router = create_metadata_router(db, identity)
            app = create_v23_app(db, origin="http://127.0.0.1", identity=identity, routers=[router])
            headers = {"Authorization": "Bearer admin", "X-Workspace-Id": str(workspace)}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1") as client:
                tasks.extend(asyncio.create_task(client.post(path, json=body, headers=headers))
                             for path, body in requests)
                for round_index in range(rounds):
                    try:
                        await asyncio.wait_for(arrived[round_index].wait(), 10)
                    except TimeoutError:
                        early = [t.result().json() for t in tasks if t.done() and not t.cancelled()
                                 and t.exception() is None]
                        raise AssertionError((len(snapshots), len(guard_attempts), early)) from None
                    if role_change == "refresh":
                        async with second.transaction() as s:
                            await s.execute(text("UPDATE workbench.user_roles SET update_time=clock_timestamp() WHERE nt=:nt"),{"nt":actor})
                        renewed = await writer.resolve(request("admin", workspace))
                        assert renewed.admin_role_create_time == principal.admin_role_create_time
                    else:
                        async with second.transaction() as s:
                            await s.execute(text("DELETE FROM workbench.user_roles WHERE nt=:nt"),{"nt":actor})
                        denied = await writer.resolve(request("deny"))
                        assert not denied.is_admin
                        if role_change == "regrant":
                            async with second.transaction() as s:
                                await s.execute(text("INSERT INTO workbench.user_roles(nt,role,update_nt) VALUES(:nt,1,'fixture')"),{"nt":actor})
                            renewed = await writer.resolve(request("admin", workspace))
                            assert renewed.admin_role_create_time != principal.admin_role_create_time
                    release[round_index].set()
                results = await asyncio.wait_for(asyncio.gather(*tasks), 15)

            # Each wave forces four actual SQLSTATE 40001s; every fresh transaction
            # must preserve the original verified grant.
            assert len(snapshots) == rounds * len(requests)
            assert failures == ["40001"] * (rounds * len(requests))
            assert guard_attempts == [principal.admin_role_create_time] * ((rounds + 1) * len(requests))
            for result in results:
                assert result.status_code == 200, result.text
                if role_change == "refresh":
                    assert result.json()["code"] == 0, result.text
                    assert isinstance(result.json()["data"]["items"], list)
                    assert result.json()["data"]["total"] >= 0
                else:
                    assert result.json()["code"] == 403, result.text
                    assert result.json()["data"] is None

            if role_change == "refresh":
                # Exercise normal middleware/official-verifier path with
                # genuinely concurrent requests as well. A stale official
                # positive remains intentionally fail-closed (code 403);
                # a database snapshot race must no longer surface HTTP 503.
                live_identity = OfficialIdentityAdapter(first, verify)
                live_app = create_v23_app(
                    first, origin="http://127.0.0.1", identity=live_identity,
                    routers=[create_metadata_router(first, live_identity)],
                )
                succeeded = 0
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=live_app),
                                             base_url="http://127.0.0.1") as client:
                    for _ in range(6):
                        results = await asyncio.wait_for(asyncio.gather(*(
                            client.post(path, json=body, headers=headers)
                            for path, body in requests
                        )), 15)
                        for result in results:
                            assert result.status_code == 200, result.text
                            assert result.json()["code"] in (0, 403), result.text
                            if result.json()["code"] == 0:
                                succeeded += 1
                            else:
                                assert result.json()["data"] is None
                assert succeeded > 0
        finally:
            for event in release:
                event.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await first.dispose()
            await second.dispose()

    asyncio.run(scenario())
