"""Fail-closed official identity adapter. No browser role headers and no implicit demo identity."""

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

import httpx
from fastapi import HTTPException, Request
from sqlalchemy import text

from workshop_api.access_policy import global_read_only
from workshop_api.ap_paths import ACCESS_CONTEXT, GLOBAL_ADMIN_PATHS


@dataclass(frozen=True)
class OfficialClaims:
    nt: str
    user_id: str
    name: str | None = None
    department_id: str | None = None
    department_name: str | None = None


@dataclass(frozen=True)
class Principal:
    nt: str
    is_admin: bool
    team_id: str | None
    can_read: bool
    can_edit: bool
    own_team_ids: tuple[str, ...]
    workspaces: tuple[dict, ...]
    explicit_workspace: bool = False
    admin_role_create_time: datetime | None = None
    actor_name: str | None = None
    read_only: bool = False
    global_read_only: bool = False
    role: str | None = None
    actor_user_id: str | None = None
    actor_department_id: str | None = None
    actor_department_name: str | None = None
    priority: int | None = None

    @property
    def is_super_admin(self) -> bool:
        return self.is_admin is True and self.role == "admin" and self.priority == 0

    @property
    def owns_active_team(self) -> bool:
        return self.team_id is not None and self.team_id in self.own_team_ids

    @property
    def may_delegate_workspace(self) -> bool:
        return (
            self.is_admin is True
            and self.explicit_workspace
            and self.team_id is not None
        )

    @property
    def may_read_delegated_workspace(self) -> bool:
        return (
            self.is_admin is True
            and (self.explicit_workspace or not self.owns_active_team)
            and self.team_id is not None
        )

    @property
    def can_submit_registration(self) -> bool:
        # Registration is personal membership, not delegated workspace editing.
        return self.can_read and self.can_edit and self.owns_active_team


Verifier = Callable[[str], Awaitable[OfficialClaims | None]]


def require_workspace(p: Principal, *, write: bool = False):
    if not p.team_id:
        raise HTTPException(403, "Select an authorized workspace first.")
    if not p.can_read or (write and not p.can_edit):
        raise HTTPException(403, "This workspace operation is not permitted.")
    return p.team_id


def require_admin(p: Principal, *, write=False):
    if p.is_admin is not True or p.role != "admin" or p.priority not in (0, 1):
        raise HTTPException(403, "Administrator access is required.")
    return p


class OfficialIdentityAdapter:
    """Inject a verified website token resolver; never infer identity from the token itself."""

    def __init__(
        self,
        db,
        verifier: Verifier | None,
        *,
        verify_timeout=5.0,
        queue_timeout=1.0,
        max_inflight=32,
    ):
        if not (
            0 < verify_timeout <= 30 and 0 < queue_timeout <= 5 and 1 <= max_inflight <= 128
        ):
            raise ValueError("Invalid official identity verification limits.")
        self.db = db
        self.verifier = verifier
        self._verify_timeout = verify_timeout
        self._queue_timeout = queue_timeout
        self._verify_slots = asyncio.BoundedSemaphore(max_inflight)
        self._verify_tasks: set[asyncio.Task] = set()

    async def _verified_claims(self, token):
        # IdP outages or slow SDK calls must not exhaust the API's request capacity.
        # Keep the slot occupied until the real coroutine finishes, even if it
        # ignores cancellation. Never reuse a stale identity or authorize on timeout.
        try:
            async with asyncio.timeout(self._queue_timeout):
                await self._verify_slots.acquire()
        except TimeoutError:
            raise HTTPException(503, "Official identity verification is busy.") from None

        async def invoke():
            return await self.verifier(token)

        try:
            task = asyncio.create_task(invoke())
        except BaseException:
            self._verify_slots.release()
            raise

        self._verify_tasks.add(task)

        def finished(future):
            self._verify_tasks.discard(future)
            self._verify_slots.release()
            if not future.cancelled():
                future.exception()  # Consume failures from a detached timed-out call.

        task.add_done_callback(finished)
        try:
            done, _ = await asyncio.wait((task,), timeout=self._verify_timeout)
            if not done:
                task.cancel()
                raise HTTPException(
                    503, "Official identity service is temporarily unavailable."
                )
            return task.result()
        except asyncio.CancelledError:
            task.cancel()
            raise

    async def resolve(self, request: Request) -> Principal:
        return await self._resolve(request, use_cache=True)

    async def resolve_fresh(self, request: Request) -> Principal:
        return await self._resolve(request, use_cache=False)

    async def _resolve(self, request: Request, *, use_cache: bool) -> Principal:
        cached = getattr(request.state, "workbench_principal", None)
        if use_cache and isinstance(cached, Principal):
            return cached
        headers = request.headers.getlist("authorization")
        if len(headers) != 1:
            raise HTTPException(401, "Verified identity is required.")
        header = headers[0]
        if not header.startswith("Bearer ") or len(header) > 8192:
            raise HTTPException(401, "Verified identity is required.")
        token = header[7:]
        if not token or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
            raise HTTPException(401, "Verified identity is required.")
        selectors = request.headers.getlist("x-team-id")
        expected = request.headers.getlist("x-expected-team-id")
        if len(selectors) + len(expected) > 1:
            raise HTTPException(403, "Workspace selection is invalid.")

        def canonical_workspace(values):
            if not values:
                return None
            team = values[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", team) or team.lower()=="robot_library":
                raise HTTPException(403, "Team selection is invalid.")
            return team

        selected = canonical_workspace(selectors)
        expected_workspace = canonical_workspace(expected)

        if self.verifier is None:
            raise HTTPException(503, "Official identity service is not configured.")
        try:
            claims = await self._verified_claims(token)
        except HTTPException:
            raise
        except (OSError, TimeoutError, httpx.HTTPError):
            raise HTTPException(
                503, "Official identity service is temporarily unavailable."
            ) from None
        if (
            not isinstance(claims, OfficialClaims)
            or not isinstance(claims.user_id, str)
            or not 1 <= len(claims.user_id) <= 128
            or claims.user_id != claims.user_id.strip()
            or not claims.user_id.isprintable()
            or not isinstance(claims.nt, str)
            or not 1 <= len(claims.nt) <= 128
            or claims.nt != claims.nt.strip()
            or any(not c.isprintable() for c in claims.nt)
        ):
            raise HTTPException(401, "Verified identity is required.")

        # Presentation claims are never authorization keys.
        def optional(value, limit):
            if not isinstance(value, str):
                return None
            value = value.strip()
            return value if 1 <= len(value) <= limit and value.isprintable() else None
        actor_name = optional(claims.name, 256)
        actor_department_id = optional(claims.department_id, 128)
        actor_department_name = optional(claims.department_name, 256)

        async with self.db.transaction() as session:
            site_frozen = await global_read_only(session)
            role_row = (await session.execute(text(
                "SELECT role,priority,created_at FROM workbench.user_roles WHERE nt=lower(:nt)"
            ), {"nt": claims.nt.lower()})).mappings().one_or_none()
            effective_admin = bool(role_row and role_row["role"] == "admin" and role_row["priority"] in (0, 1))
            role = role_row["role"] if effective_admin else None
            priority = role_row["priority"] if effective_admin else None
            admin_role_create_time = role_row["created_at"] if effective_admin else None
            rows = [] if request.scope.get("path") in GLOBAL_ADMIN_PATHS else (
                (
                    await session.execute(
                        text("""
                SELECT team_id, team_name, members, read_only,
                       (members @> jsonb_build_array(jsonb_build_object('nt',lower(:nt)))) AS owns
                FROM workbench.team_workspaces
                WHERE (:admin OR members @> jsonb_build_array(jsonb_build_object('nt',lower(:nt))))
                ORDER BY team_id COLLATE "C"
            """),
                        {
                            "admin": effective_admin,
                            "nt": claims.nt.lower(),
                        },
                    )
                )
                .mappings()
                .all()
            )
        own = tuple(str(r["team_id"]) for r in rows if r["owns"])
        if request.scope.get("path") in GLOBAL_ADMIN_PATHS:
            row = None  # Global role administration is independent of team selection.
        elif selected is not None:
            row = next((r for r in rows if r["team_id"] == selected), None)
            if row is None and (rows or request.scope.get("path") != ACCESS_CONTEXT):
                raise HTTPException(403, "Workspace selection is not permitted.")
        else:
            owned = [r for r in rows if r["owns"]]
            # Only server-authorized rows are eligible; prefer personal membership.
            row = owned[0] if owned else (rows[0] if rows else None)
            if expected_workspace is not None and (
                row is None or row["team_id"] != expected_workspace
            ):
                raise HTTPException(409, "Workspace selection has changed. Refresh the workspace.")
        options = tuple(
            {
                "teamId": r["team_id"],
                "members": r["members"],
                "teamName": r["team_name"],
                "readOnly": bool(not effective_admin and (site_frozen or r["read_only"])),
                "role": {
                    "canRead": True,
                    "canEdit": bool(effective_admin or (r["owns"] and not (site_frozen or r["read_only"]))),
                    "canSubmitRegistration": bool(r["owns"] and (effective_admin or not (site_frozen or r["read_only"]))),
                },
            }
            for r in rows
        )
        return Principal(
            claims.nt.lower(),
            effective_admin,
            row["team_id"] if row else None,
            row is not None,
            bool((row["owns"] or (effective_admin and selected is not None))
                 and (effective_admin or not (site_frozen or row["read_only"]))) if row else False,
            own,
            options,
            selected is not None,
            admin_role_create_time,
            actor_name,
            bool(not effective_admin and (site_frozen or (row and row["read_only"]))),
            bool(not effective_admin and site_frozen),
            role, claims.user_id, actor_department_id, actor_department_name, priority,
        )


async def has_current_admin_role(
    session, nt: str, *, lock: bool = False, create_time: datetime | None = None
) -> bool:
    """Verify the exact local role incarnation; revoking/regranting invalidates old authority."""
    if create_time is None:
        return False
    sql = """SELECT nt FROM workbench.user_roles
        WHERE nt=lower(:nt) AND role='admin' AND priority IN (0,1) AND created_at=:created"""
    return await session.scalar(text(sql + (" FOR SHARE" if lock else "")),
                                {"nt": nt, "created": create_time}) is not None


async def recheck_admin(session, p: Principal, *, write=False):
    """Check the same actual grant after authorization, before resource locks."""
    require_admin(p, write=write)
    if write:
        await global_read_only(session, lock=True)  # Preserve policy-first lock order.
    if p.admin_role_create_time is None or not await has_current_admin_role(
        session, p.nt, lock=True, create_time=p.admin_role_create_time
    ):
        raise HTTPException(403, "Administrator authorization has changed.")
    return p


async def recheck_workspace(session, p: Principal, *, write=True):
    """Recheck live roster and delegated authority inside the operation transaction."""
    workspace = require_workspace(p, write=write)
    site_frozen = await global_read_only(session, lock=True) if write else False
    # Verified Admin bypasses freeze only with the same active grant. Keep
    # policy -> role -> roster lock order, including for an Admin's own team.
    admin_current = (
        p.is_admin is True and p.admin_role_create_time is not None
        and await has_current_admin_role(
            session, p.nt, lock=True, create_time=p.admin_role_create_time
        )
    )
    delegated = admin_current and (
        p.may_delegate_workspace if write else p.may_read_delegated_workspace
    )
    if write and site_frozen and not admin_current:
        raise HTTPException(403, "The workshop is read-only.")
    current = (
        (
            await session.execute(
                text("""SELECT members,read_only FROM workbench.team_workspaces
                    WHERE team_id=:team FOR SHARE"""),
                {"workspace": workspace, "team": p.team_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if current is None:
        raise HTTPException(403, "Workspace membership has changed.")
    if write and current["read_only"] and not admin_current:
        raise HTTPException(403, "This workspace is read-only.")
    if p.owns_active_team and any(member["nt"].lower() == p.nt.lower() for member in current["members"]):
        return workspace
    if delegated:
        return workspace
    raise HTTPException(403, "Workspace authorization has changed.")


async def fresh_identity(
    identity, request: Request, previous: Principal, *, admin=False, write=False
):
    """Reverify official token after slow IO, before any protected result or commit."""
    verifier = getattr(identity, "resolve_fresh", None)
    if verifier is None:
        raise HTTPException(503, "Official identity refresh is unavailable.")
    current = await verifier(request)
    if (
        current.nt != previous.nt
        or current.actor_user_id != previous.actor_user_id
        or current.team_id != previous.team_id
    ):
        raise HTTPException(403, "Workspace authorization has changed.")
    if admin:
        require_admin(current)
    if (admin or (previous.may_read_delegated_workspace and not previous.owns_active_team)) and (
        current.admin_role_create_time is None or current.admin_role_create_time != previous.admin_role_create_time
    ):
        raise HTTPException(403, "Administrator authorization has changed.")
    if write:
        require_workspace(current, write=True)
    return current
