"""Isolated contract checks; the PG/MinIO gate also exercises durable writes."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from workshop_api.generation_service import GenerationService, Scope
from workshop_api.platform.identity import (
    OfficialClaims,
    OfficialIdentityAdapter,
    fresh_identity,
    recheck_workspace,
)
from workshop_api.platform.metadata import create_metadata_router


class Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def one_or_none(self):
        assert len(self.rows) <= 1
        return self.rows[0] if self.rows else None


class RosterDB:
    """Faithful in-memory SQL boundary double, not a PostgreSQL concurrency test."""

    def __init__(self):
        self.a, self.b, self.disabled = "A", "B", "DISABLED"
        self.teams = [
            dict(
                team_id=self.a,
                team_name="A",
                members=[{"nt":"alice","username":"Alice"},{"nt":"dual","username":None}],
                read_only=False,
            ),
            dict(
                team_id=self.b,
                team_name="B",
                members=[{"nt":"bob","username":None}],
                read_only=False,
            ),
        ]
        self.roles = {}
        self.tick = datetime.now(timezone.utc)
        self.locked = []
        self.grant("operator")
        self.grant("dual")
        self.claims = {
            "alice": OfficialClaims('alice', "fixture:" + 'alice', name='Alice'),
            "admin": OfficialClaims('operator', "fixture:" + 'operator', name='Operator'),
            "dual": OfficialClaims('dual', "fixture:" + 'dual'),
            "judge": OfficialClaims('judge', "fixture:" + 'judge'),
            "stale": OfficialClaims('stale', "fixture:" + 'stale'),
        }

    @property
    def active_admins(self):
        return set(self.roles)

    def grant(self, nt):
        self.tick += timedelta(microseconds=1)
        self.roles[nt] = {"nt":nt, "role":"admin", "priority":1, "created_at":self.tick, "updated_at":self.tick}

    def revoke(self, nt):
        self.roles.pop(nt, None)

    async def verify(self, token):
        return self.claims.get(token)

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def scalar(self, stmt, values=None):
        sql = str(stmt)
        if "SELECT clock_timestamp()" in sql:
            self.tick += timedelta(microseconds=1)
            return self.tick
        if "FROM workbench.common_configs" in sql:
            return False
        if "FROM workbench.user_roles" in sql:
            if "FOR SHARE" in sql:
                self.locked.append(("role", values["nt"]))
            row = self.roles.get(values["nt"])
            if row is None or row["role"] != "admin" or row["priority"] not in (0, 1) or values.get("created", row["created_at"]) != row["created_at"]:
                return None
            return row["created_at"]
        raise AssertionError(sql)

    async def execute(self, stmt, values=None):
        sql = str(stmt)
        if "FROM workbench.common_configs" in sql and "image_max_mb" in sql:
            return Result([{"config_key":key,"config_value":value} for key,value in (
                ("image_max_mb",10),("video_max_mb",200),("video_max_seconds",180),
                ("multi_image_max_count",16),("image_file_types",["image/jpeg","image/png"]),("video_file_types",["video/mp4","video/webm"]),
            )])
        if "FROM workbench.common_configs" in sql and "config_key=ANY" in sql:
            policy = {"interactive_retry_base_seconds": 10, "surface_edit_enabled": True,
                      "multi_image_enabled": True, "prompt_check_timeout_seconds":300, "editor_frame_timeout_seconds":60, "editor_save_timeout_seconds":90}
            return Result([{"config_key": key, "config_value": policy[key]}
                           for key in values["keys"] if key in policy])
        if "FROM workbench.user_roles" in sql:
            row = self.roles.get(values["nt"])
            if "FOR SHARE" in sql:
                self.locked.append(("role",values["nt"]))
            return Result([row] if row else [])
        if "FROM workbench.team_workspaces" in sql:
            if " AS owns" in sql:
                result = []
                for team in self.teams:
                    owns = values["nt"].lower() in {m["nt"] for m in team["members"]}
                    if owns or values["admin"]:
                        result.append({**team, "owns": owns})
                return Result(result)
            selected = [t for t in self.teams if t["team_id"] == values["workspace"]]
            if "team_id=:team" in sql:
                selected = [
                    t
                    for t in selected
                    if t["team_id"] == values["team"]
                ]
            if "FOR SHARE" in sql:
                self.locked.append(("workspace", values["workspace"]))
            return Result(selected)
        raise AssertionError(sql)


def request(token, target=None, extra=None):
    headers = [(b"authorization", f"Bearer {token}".encode())]
    if target is not None:
        headers.append((b"x-team-id", str(target).encode()))
    headers.extend(extra or [])
    return Request({"type": "http", "headers": headers})


def test_admin_selects_active_target_without_impersonation_and_registration_is_independent():
    async def scenario():
        db = RosterDB()
        adapter = OfficialIdentityAdapter(db, db.verify)
        app = FastAPI()
        app.include_router(create_metadata_router(db, adapter))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def context(token, target=None):
                headers = {"Authorization": f"Bearer {token}"}
                if target:
                    headers["X-Team-Id"] = str(target)
                return await client.post("/api/workbench/v1/access/context", json={}, headers=headers)

            unset = (await context("admin")).json()["data"]
            assert unset["activeTeamId"] == str(db.a)
            assert unset["actorNt"] == "operator" and unset["libraryAdmin"]
            assert unset["actorName"] == "Operator"
            alice = (await context("alice")).json()["data"]
            assert alice["actorName"] == "Alice" and alice["activeTeamId"] == str(db.a)
            assert unset["permissions"] == dict(
                canRead=True, canEdit=False, canSubmitRegistration=False
            )
            assert all(
                x["role"] == dict(canRead=True, canEdit=True, canSubmitRegistration=False)
                for x in unset["workspaces"]
            )
            assert len(unset["workspaces"]) == 2
            target = (await context("admin", db.b)).json()["data"]
            assert target["actorNt"] == "operator" and target["activeTeamId"] == str(db.b)
            assert target["permissions"] == dict(
                canRead=True, canEdit=True, canSubmitRegistration=False
            )
            own = (await context("dual")).json()["data"]
            assert own["activeTeamId"] == str(db.a)
            assert own["permissions"] == dict(
                canRead=True, canEdit=True, canSubmitRegistration=True
            )
            foreign = (await context("dual", db.b)).json()["data"]
            assert foreign["permissions"] == dict(
                canRead=True, canEdit=True, canSubmitRegistration=False
            )
            assert (await context("alice", db.b)).status_code == 403
            assert (await context("admin", db.disabled)).status_code == 403
            assert (await context("admin", uuid4())).status_code == 403
            assert (await context("judge", db.a)).json()["data"]["activeTeamId"] is None
            assert (await context("stale", db.b)).json()["data"]["activeTeamId"] is None
            assert db.active_admins == {"operator", "dual"}
            # Duplicate observation must not create a duplicate grant. Request
            # spoofing cannot substitute an admin role or choose multiple teams.
            assert (await context("admin", db.b)).json()["code"] == 0
            assert db.active_admins == {"operator", "dual"}
            with pytest.raises(HTTPException, match="403"):
                await adapter.resolve(
                    request("alice", db.b, [(b"x-workshop-library-admin", b"1")])
                )
            with pytest.raises(HTTPException, match="403"):
                await adapter.resolve(
                    request("admin", db.b, [(b"x-team-id", str(db.a).encode())])
                )

    asyncio.run(scenario())


def test_mutation_rechecks_active_roster_role_and_explicit_scope():
    async def scenario():
        db = RosterDB()
        adapter = OfficialIdentityAdapter(db, db.verify)
        p = await adapter.resolve(request("admin", db.b))
        assert p.nt == "operator" and p.may_delegate_workspace and not p.can_submit_registration
        assert await recheck_workspace(db, p) == db.b
        assert ("workspace", db.b) in db.locked and ("role", "operator") in db.locked
        # An observed role revoke invalidates a principal that was resolved earlier.
        db.revoke("operator")
        await adapter.resolve(request("admin"))
        assert "operator" not in db.active_admins
        with pytest.raises(HTTPException, match="403"):
            await recheck_workspace(db, p)
        # Still cannot use an active audit role as authority absent an official admin claim.
        db.grant("operator")
        with pytest.raises(HTTPException, match="403"):
            await recheck_workspace(db, replace(p, is_admin=False))
        with pytest.raises(HTTPException, match="403"):
            await recheck_workspace(db, replace(p, explicit_workspace=False))
        db.teams.pop(1)
        with pytest.raises(HTTPException, match="403"):
            await recheck_workspace(db, p)
        # Even an official admin whose own implicit default roster changes must select deliberately.
        own = await adapter.resolve(request("dual"))
        assert own.owns_active_team and not own.explicit_workspace
        db.teams[0]["members"] = [m for m in db.teams[0]["members"] if m["nt"] != "dual"]
        with pytest.raises(HTTPException, match="403"):
            await recheck_workspace(db, own)
        fresh = await adapter.resolve(request("dual", db.a))
        assert fresh.can_edit and not fresh.can_submit_registration
        assert await recheck_workspace(db, fresh) == db.a

    asyncio.run(scenario())


def test_fresh_after_io_rejects_revoked_role_and_removed_target():
    async def scenario():
        db = RosterDB()
        adapter = OfficialIdentityAdapter(db, db.verify)
        req = request("admin", db.b)
        p = await adapter.resolve(req)
        req.state.workbench_principal = p
        # A prior request-local principal is not sufficient after slow IO.
        db.revoke("operator")
        assert (await adapter.resolve(req)).can_edit
        with pytest.raises(HTTPException, match="403"):
            await fresh_identity(adapter, req, p, write=True)
        db.grant("operator")
        db.teams.pop(1)
        with pytest.raises(HTTPException, match="403"):
            await fresh_identity(adapter, req, p, write=True)

    asyncio.run(scenario())


def test_generation_scope_delegation_and_stale_roster_isolation():
    async def scenario():
        db = RosterDB()
        adapter = OfficialIdentityAdapter(db, db.verify)
        svc = GenerationService(db, None)
        p = await adapter.resolve(request("admin", db.b))
        s = Scope(
            p.nt,
            p.team_id,
            p.can_edit,
            p.is_admin,
            p.explicit_workspace,
            p.owns_active_team,
            p.admin_role_create_time,
        )
        assert s.actor == "operator" and s.team_id == "B"
        await svc.check_scope(db, s, write=True)
        await svc.check_scope(db, s)
        for bad in (
            replace(s, explicit_workspace=False),
            replace(s, is_admin=False),
            replace(s, can_edit=False),
        ):
            with pytest.raises(HTTPException, match="403"):
                await svc.check_scope(db, bad, write=True)
        db.roles.clear()
        with pytest.raises(HTTPException, match="403"):
            await svc.check_scope(db, s, write=True)
        db.teams.pop(1)
        with pytest.raises(HTTPException, match="404"):
            await svc.check_scope(db, s)
        member = Scope("alice", db.a, True, member_verified=True)
        await svc.check_scope(db, member, write=True)
        db.teams[0]["members"] = [m for m in db.teams[0]["members"] if m["nt"] != "alice"]
        with pytest.raises(HTTPException, match="403"):
            await svc.check_scope(db, member, write=True)

    asyncio.run(scenario())


def test_expected_workspace_is_only_a_guard_and_rechecked_on_refresh():
    async def scenario():
        db = RosterDB()
        db.claims["alice"] = OfficialClaims('alice', "fixture:" + 'alice')
        adapter = OfficialIdentityAdapter(db, db.verify)

        def guarded(value, extra=None, target=None, token="alice"):
            return request(
                token, target=target,
                extra=[(b"x-expected-team-id", str(value).encode()), *(extra or [])],
            )

        req = guarded(db.a)
        principal = await adapter.resolve(req)
        assert principal.team_id == db.a and not principal.explicit_workspace
        assert principal.can_edit and principal.owns_active_team
        for invalid_req, code in (
            (guarded(db.b), 409),
            (guarded(uuid4()), 409),
            (guarded("bad/slash"), 403),
            (guarded("00000000-0000-0000-0000-000000000000"), 409),
            (guarded(db.a, extra=[(b"x-expected-team-id", str(db.a).encode())]), 403),
            (guarded(db.a, target=db.a), 403),
            (guarded(db.b, token="admin"), 409),
        ):
            with pytest.raises(HTTPException) as exc:
                await adapter.resolve(invalid_req)
            assert exc.value.status_code == code
        db.teams[1]["members"].append({"nt":"alice","username":None})
        # Both teams are authoritative; default is first by official ID, not token claims.
        multi = await adapter.resolve(request("alice"))
        assert multi.team_id == db.a and len(multi.workspaces) == 2
        assert multi.can_edit
        assert (await adapter.resolve(request("alice", db.b))).team_id == db.b
        assert (await adapter.resolve_fresh(req)).team_id == db.a
        db.teams[0]["members"] = [m for m in db.teams[0]["members"] if m["nt"] != "alice"]
        with pytest.raises(HTTPException) as exc:
            await adapter.resolve_fresh(req)
        assert exc.value.status_code == 409
        assert (await adapter.resolve(request("alice"))).team_id == db.b
        explicit = await adapter.resolve(request("admin", db.b))
        assert explicit.explicit_workspace and explicit.can_edit

    asyncio.run(scenario())


@pytest.mark.parametrize(("states", "expected_calls", "success"), [
    (["40001"], 2, True),
    (["40001", "40001"], 3, True),
    (["40001"] * 3, 4, True),
    (["40001"] * 5, 6, True),
    (["40001"] * 6, 6, False),
    (["40P01"], 1, False),   # deadlock is not a snapshot retry
    (["55P03"], 1, False),   # lock timeout is not a snapshot retry
    (["08006"], 1, False),   # lost connection is not a snapshot retry
])
def test_read_snapshot_retry_is_bounded_and_40001_only(states, expected_calls, success):
    from sqlalchemy.exc import DBAPIError

    from workshop_api.platform.metadata import _retry_read_snapshot

    class DriverError(Exception):
        def __init__(self, state):
            self.sqlstate = state
            super().__init__(state)

    calls = []
    principal = object()

    @_retry_read_snapshot
    async def read(p):
        assert p is principal
        index = len(calls)
        calls.append(index)
        if index < len(states):
            raise DBAPIError("read-only", {}, DriverError(states[index]))
        return "consistent"

    async def scenario():
        if success:
            assert await read(principal) == "consistent"
        else:
            with pytest.raises(DBAPIError):
                await read(principal)
        assert len(calls) == expected_calls

    asyncio.run(scenario())


def test_read_snapshot_retry_rechecks_original_principal_and_does_not_retry_denial():
    from fastapi import HTTPException
    from sqlalchemy.exc import DBAPIError

    from workshop_api.platform.metadata import _retry_read_snapshot

    class DriverError(Exception):
        pgcode = "40001"

    calls = []
    principal = object()

    @_retry_read_snapshot
    async def read(p):
        assert p is principal
        calls.append(p)
        if len(calls) == 1:
            raise DBAPIError("read-only", {}, DriverError("serialization failure"))
        raise HTTPException(403, "Administrator authorization has changed.")

    async def scenario():
        with pytest.raises(HTTPException) as exc:
            await read(principal)
        assert exc.value.status_code == 403
        assert calls == [principal, principal]

    asyncio.run(scenario())
