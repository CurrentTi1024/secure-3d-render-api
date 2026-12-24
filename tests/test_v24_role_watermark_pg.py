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
from workshop_api.v23_generation import GenerationV23Service, Scope
from workshop_api.v23_platform.identity import (
    OfficialClaims,
    OfficialIdentityAdapter,
    recheck_admin,
    recheck_workspace,
)
from workshop_api.v23_roster_sync import audit_official_admin_observation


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
            # Parallel positive: the earlier completion arriving after the newer
            # start is stale, but there is still only one active actual grant.
            old_started.clear()
            release_old.clear()
            task = asyncio.create_task(a.resolve(request("old-true")))
            await asyncio.wait_for(old_started.wait(), 5)
            newest = await b.resolve(request("true", workspace))
            release_old.set()
            assert not (await task).is_admin
            assert newest.admin_grant_id == regranted.admin_grant_id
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
        state = {"default": "A"}

        async def verify(token):
            if token == "guard-admin":
                return OfficialClaims("guard-admin", True, (), None)
            return OfficialClaims(actor, False, ("A", "B"), state["default"])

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
                        VALUES(:id,:team,:team,ARRAY[CAST(:nt AS text)],1)"""),
                        {"id": ident, "team": team, "nt": actor},
                    )
            original = expected(a_id)
            principal = await a.resolve(original)
            assert principal.workspace_id == a_id and not principal.explicit_workspace
            state["default"] = "B"
            for verify_again in (lambda: a.resolve_fresh(original), lambda: b.resolve(expected(a_id))):
                with pytest.raises(HTTPException) as caught:
                    await verify_again()
                assert caught.value.status_code == 409
            assert (await b.resolve(expected(b_id))).workspace_id == b_id
            with pytest.raises(HTTPException) as denied:
                await b.resolve(expected(a_id, token="guard-admin"))
            assert denied.value.status_code == 409
            # Explicit administrator delegation still requires the real selector.
            admin = await b.resolve(request("guard-admin", a_id))
            assert admin.is_admin and admin.explicit_workspace and admin.can_edit
        finally:
            await first.dispose()
            await second.dispose()

    asyncio.run(scenario())
