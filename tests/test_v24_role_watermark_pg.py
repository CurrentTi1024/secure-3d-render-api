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
from workshop_api.roster_sync import audit_official_admin_observation


def request(token, workspace=None):
    headers = [(b"authorization", b"Bearer " + token.encode())]
    if workspace is not None:
        headers.append((b"x-workspace-id", str(workspace).encode()))
    return Request({"type": "http", "headers": headers})


def test_admin_observation_order_and_grant_fence(dsn):
    alembic(dsn, "upgrade", "head")

    async def scenario():
        first = V23Database(dsn, allow_local_plaintext=True)
        second = V23Database(dsn, allow_local_plaintext=True)
        workspace, own_workspace = uuid4(), uuid4()
        actor = "watermark-actor"
        old_started = asyncio.Event()
        release_old = asyncio.Event()
        stale_false_started = asyncio.Event()
        release_false = asyncio.Event()

        async def verify(token):
            if token == "old-true":
                old_started.set()
                await release_old.wait()
            elif token == "old-false":
                stale_false_started.set()
                await release_false.wait()
            return OfficialClaims(actor, token not in {"false", "old-false"}, ("own",), "own")

        a = OfficialIdentityAdapter(first, verify)
        b = OfficialIdentityAdapter(second, verify)

        async def check_rows():
            async with first.transaction() as session:
                rows = (
                    (
                        await session.execute(
                            text("""SELECT id,granted_by,granted_at,revoked_at,observed_at
                        FROM workshop.workspace_role_grants WHERE nt=:nt ORDER BY observed_at"""),
                            {"nt": actor},
                        )
                    )
                    .mappings()
                    .all()
                )
                return rows

        try:
            async with first.transaction() as s:
                for ident, team, member in (
                    (workspace, "foreign", "other"),
                    (own_workspace, "own", actor),
                ):
                    await s.execute(
                        text("""INSERT INTO workshop.team_workspaces
                        (id,official_team_id,team_name,member_nt,roster_revision)
                        VALUES(:id,:team,:team,ARRAY[CAST(:nt AS text)],1)"""),
                        {"id": ident, "team": team, "nt": member},
                    )
            # Old grant result in flight, later actual deny with no historical grant.
            task = asyncio.create_task(a.resolve(request("old-true")))
            await asyncio.wait_for(old_started.wait(), 5)
            denied = await b.resolve(request("false"))
            assert not denied.is_admin and denied.workspace_id == own_workspace
            release_old.set()
            old = await task
            assert not old.is_admin and old.admin_grant_id is None
            assert [w["id"] for w in old.workspaces] == [str(own_workspace)]
            records = await check_rows()
            assert len(records) == 1
            assert records[0]["granted_by"] == "official-identity-deny-observation"
            assert records[0]["granted_at"] == records[0]["revoked_at"]
            await b.resolve(request("false"))
            assert len(await check_rows()) == 1

            # New legitimate positive: grant ID bound to both platform and jobs.
            p = await b.resolve(request("true", workspace))
            assert p.is_admin and p.admin_grant_id and not p.can_submit_registration
            scope = Scope(
                workspace, actor, "foreign", True, True, True, False, p.admin_grant_id
            )
            service = GenerationV23Service(first, None)
            async with first.transaction() as s:
                await recheck_admin(s, p)
                await recheck_workspace(s, p, write=False)
                await service.check_scope(s, scope, write=True)

            # A delayed negative must not revoke newer genuine positive.
            task = asyncio.create_task(a.resolve(request("old-false")))
            await asyncio.wait_for(stale_false_started.wait(), 5)
            renewed = await b.resolve(request("true", workspace))
            assert renewed.admin_grant_id == p.admin_grant_id
            release_false.set()
            assert not (await task).is_admin
            async with first.transaction() as s:
                await recheck_admin(s, renewed)

            # Revoke then regrant: old already issued identity is not a new grant.
            await b.resolve(request("false"))
            regranted = await b.resolve(request("true", workspace))
            assert regranted.admin_grant_id != p.admin_grant_id
            # Repeat the positive race around a revoke/regrant to prove the
            # delayed response cannot borrow either the retired or new grant.
            old_started.clear()
            release_old.clear()
            task = asyncio.create_task(a.resolve(request("old-true")))
            await asyncio.wait_for(old_started.wait(), 5)
            await b.resolve(request("false"))
            newest = await b.resolve(request("true", workspace))
            release_old.set()
            assert not (await task).is_admin
            assert newest.admin_grant_id != regranted.admin_grant_id
            regranted = newest
            # Parallel positives within the same uninterrupted, already-issued
            # grant may finish in reverse order, without borrowing a new grant
            # or moving the newest observation watermark backward.
            old_started.clear()
            release_old.clear()
            task = asyncio.create_task(a.resolve(request("old-true")))
            await asyncio.wait_for(old_started.wait(), 5)
            newest = await b.resolve(request("true", workspace))
            watermark_before = (await check_rows())[-1]["observed_at"]
            release_old.set()
            delayed = await task
            assert delayed.is_admin and delayed.admin_grant_id == regranted.admin_grant_id
            assert newest.admin_grant_id == regranted.admin_grant_id
            assert (await check_rows())[-1]["observed_at"] == watermark_before
            for check in (
                lambda c: recheck_admin(c, p),
                lambda c: recheck_workspace(c, p),
                lambda c: service.check_scope(c, scope),
            ):
                async with first.transaction() as s:
                    with pytest.raises(HTTPException) as exc:
                        await check(s)
                    assert exc.value.status_code == 403
            async with first.transaction() as s:
                await recheck_admin(s, regranted)
                await recheck_workspace(s, regranted)
                # DB-time equality cannot be used to elevate a caller.
                watermark = await s.scalar(
                    text("""SELECT observed_at FROM workshop.workspace_role_grants
                    WHERE id=:id"""),
                    {"id": regranted.admin_grant_id},
                )
            async with second.transaction() as s:
                effective, ident = await audit_official_admin_observation(
                    s, actor, True, observed_at=watermark
                )
                assert not effective and ident is None
            assert (
                len(await check_rows()) == 4
            )  # tombstone + two revoked grants + current grant
        finally:
            release_old.set()
            release_false.set()
            await first.dispose()
            await second.dispose()

    asyncio.run(scenario())
    result = alembic(dsn, "downgrade", "0006_text_callback_scope", ok=False)
    assert "official role observation watermark evidence exists" in (
        result.stdout + result.stderr
    )


def test_watermark_backfill_and_pristine_downgrade(dsn):
    alembic(dsn, "upgrade", "0006_text_callback_scope")
    with psycopg.connect(dsn) as conn:
        conn.execute("""INSERT INTO workshop.workspace_role_grants
            (nt,role,granted_by,granted_at,revoked_by,revoked_at)
            VALUES ('old','admin','test','2020-01-01T00:00:00Z','test','2020-01-02T00:00:00Z')""")
    alembic(dsn, "upgrade", "head")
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
                return OfficialClaims("guard-admin", True, (), None)
            return OfficialClaims(actor, False, ("B",), "B", name="Guard member")

        def expected(ident, token="guard-member"):
            return Request({"type": "http", "headers": [
                (b"authorization", b"Bearer " + token.encode()),
                (b"x-expected-workspace-id", str(ident).encode()),
            ]})

        a = OfficialIdentityAdapter(first, verify)
        b = OfficialIdentityAdapter(second, verify)
        try:
            async with first.transaction() as session:
                for ident, team in ((a_id, "A"), (b_id, "B")):
                    await session.execute(
                        text("""INSERT INTO workshop.team_workspaces
                        (id,official_team_id,team_name,member_nt,roster_revision)
                        VALUES(:id,:team,:team,CAST(:members AS text[]),1)"""),
                        {"id": ident, "team": team, "members": [actor] if team == "A" else []},
                    )
            original = expected(a_id)
            principal = await a.resolve(original)
            assert principal.workspace_id == a_id and not principal.explicit_workspace
            assert principal.actor_name == "Guard member"
            # An additional later-sorted membership preserves the current deterministic default.
            async with second.transaction() as session:
                await session.execute(text("UPDATE workshop.team_workspaces SET member_nt=ARRAY[:actor]::text[] WHERE id=:id"), {"actor": actor, "id": b_id})
            assert (await a.resolve(request("guard-member"))).workspace_id == a_id
            assert (await a.resolve_fresh(original)).workspace_id == a_id
            async with first.transaction() as session:
                await session.execute(text("UPDATE workshop.team_workspaces SET member_nt=ARRAY[]::text[] WHERE id=:id"), {"id": a_id})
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
            ("/api/v1/asset/list", {"scope": "single"}),
            ("/api/v1/asset/list", {"scope": "assembly"}),
            ("/api/v1/asset/list", {"scope": "library", "includeUnlisted": True}),
            ("/api/v1/config/query", {"group": "vendor", "includeInactive": True}),
        ]
        rounds = 3 if role_change == "refresh" else 1
        arrived = [asyncio.Event() for _ in range(rounds)]
        release = [asyncio.Event() for _ in range(rounds)]
        snapshots, guard_attempts, failures = [], [], []
        tasks = []

        async def verify(token):
            return OfficialClaims(actor, token != "deny", (), None)

        try:
            async with first.transaction() as s:
                await s.execute(
                    text("""INSERT INTO workshop.team_workspaces
                        (id,official_team_id,team_name,member_nt,roster_revision)
                        VALUES(:w,'foreign','foreign',ARRAY['other'],1)"""),
                    {"w": workspace},
                )
            writer = OfficialIdentityAdapter(second, verify)
            principal = await writer.resolve(request("admin", workspace))
            assert principal.is_admin and principal.admin_grant_id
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
                    if "FROM workshop.workspace_role_grants" in query and "FOR SHARE" in query:
                        assert values["grant"] == principal.admin_grant_id
                        guard_attempts.append(values["grant"])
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
                        renewed = await writer.resolve(request("admin", workspace))
                        assert renewed.admin_grant_id == principal.admin_grant_id
                    else:
                        denied = await writer.resolve(request("deny"))
                        assert not denied.is_admin
                        if role_change == "regrant":
                            renewed = await writer.resolve(request("admin", workspace))
                            assert renewed.admin_grant_id != principal.admin_grant_id
                    release[round_index].set()
                results = await asyncio.wait_for(asyncio.gather(*tasks), 15)

            # Each wave forces four actual SQLSTATE 40001s; every fresh transaction
            # must preserve the original verified grant.
            assert len(snapshots) == rounds * len(requests)
            assert failures == ["40001"] * (rounds * len(requests))
            assert guard_attempts == [principal.admin_grant_id] * ((rounds + 1) * len(requests))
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
