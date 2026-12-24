"""Fail-closed official identity adapter. No browser role headers and no implicit demo identity."""

import asyncio
import re
from dataclasses import dataclass
from typing import Awaitable, Callable
from uuid import UUID

import httpx
from fastapi import HTTPException, Request
from sqlalchemy import text

from workshop_api.v23_roster_sync import audit_official_admin_observation


@dataclass(frozen=True)
class OfficialClaims:
    nt: str
    is_admin: bool
    team_ids: tuple[str, ...]
    default_team_id: str | None = None


@dataclass(frozen=True)
class Principal:
    nt: str
    is_admin: bool
    workspace_id: UUID | None
    team_id: str | None
    can_read: bool
    can_edit: bool
    own_team_ids: tuple[str, ...]
    workspaces: tuple[dict, ...]
    explicit_workspace: bool = False
    admin_grant_id: UUID | None = None

    @property
    def owns_active_team(self) -> bool:
        return self.team_id is not None and self.team_id in self.own_team_ids

    @property
    def may_delegate_workspace(self) -> bool:
        return (
            self.is_admin is True and self.explicit_workspace and self.workspace_id is not None
        )

    @property
    def can_submit_registration(self) -> bool:
        # Registration is personal membership, not delegated workspace editing.
        return self.can_read and self.can_edit and self.owns_active_team


Verifier = Callable[[str], Awaitable[OfficialClaims | None]]


def require_workspace(p: Principal, *, write: bool = False):
    if not p.workspace_id:
        raise HTTPException(403, "Select an authorized workspace first.")
    if not p.can_read or (write and not p.can_edit):
        raise HTTPException(403, "This workspace operation is not permitted.")
    return p.workspace_id


def require_admin(p: Principal):
    if p.is_admin is not True:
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
            # Use the same database clock across replicas before external
            # verification. Do not hold a database transaction across network IO.
            async with self.db.transaction() as session:
                started_at = await session.scalar(text("SELECT clock_timestamp()"))
            return await self.verifier(token), started_at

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
        cached = getattr(request.state, "v23_principal", None)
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
        selectors = request.headers.getlist("x-workspace-id")
        expected = request.headers.getlist("x-expected-workspace-id")
        if len(selectors) + len(expected) > 1:
            raise HTTPException(403, "Workspace selection is invalid.")

        def canonical_workspace(values):
            if not values:
                return None
            try:
                workspace = UUID(values[0])
                if workspace.int == 0 or str(workspace) != values[0]:
                    raise ValueError
                return workspace
            except (ValueError, AttributeError):
                raise HTTPException(403, "Workspace selection is invalid.") from None

        selected = canonical_workspace(selectors)
        expected_workspace = canonical_workspace(expected)

        if self.verifier is None:
            raise HTTPException(503, "Official identity service is not configured.")
        try:
            claims, observed_at = await self._verified_claims(token)
        except HTTPException:
            raise
        except (OSError, TimeoutError, httpx.HTTPError):
            raise HTTPException(
                503, "Official identity service is temporarily unavailable."
            ) from None
        if (
            not isinstance(claims, OfficialClaims)
            or type(claims.is_admin) is not bool
            or not isinstance(claims.nt, str)
            or not 1 <= len(claims.nt) <= 128
            or claims.nt != claims.nt.strip()
            or any(not c.isprintable() for c in claims.nt)
            or not isinstance(claims.team_ids, tuple)
            or len(claims.team_ids) > 1000
            or not all(
                isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", x)
                for x in claims.team_ids
            )
            or len(set(claims.team_ids)) != len(claims.team_ids)
            or (
                claims.default_team_id is not None
                and claims.default_team_id not in claims.team_ids
            )
        ):
            raise HTTPException(401, "Verified identity is required.")

        async with self.db.transaction() as session:
            effective_admin, admin_grant_id = await audit_official_admin_observation(
                session, claims.nt, claims.is_admin, observed_at=observed_at
            )
            rows = (
                (
                    await session.execute(
                        text("""
                SELECT id, official_team_id, team_name,
                       (:nt = ANY(member_nt) AND official_team_id = ANY(CAST(:teams AS text[]))) AS owns
                FROM workshop.team_workspaces
                WHERE is_active AND (:admin OR
                   (:nt = ANY(member_nt) AND official_team_id = ANY(CAST(:teams AS text[]))))
                ORDER BY team_name, id
            """),
                        {
                            "nt": claims.nt,
                            "teams": list(claims.team_ids),
                            "admin": effective_admin,
                        },
                    )
                )
                .mappings()
                .all()
            )
        own = tuple(str(r["official_team_id"]) for r in rows if r["owns"])
        if selected is not None:
            row = next((r for r in rows if r["id"] == selected), None)
            if row is None:
                raise HTTPException(403, "Workspace selection is not permitted.")
        else:
            owned = [r for r in rows if r["owns"]]
            row = next(
                (r for r in owned if r["official_team_id"] == claims.default_team_id), None
            )
            if row is None and len(owned) == 1:
                row = owned[0]
            if expected_workspace is not None and (
                row is None or row["id"] != expected_workspace
            ):
                raise HTTPException(409, "Workspace selection has changed. Refresh the workspace.")
        options = tuple(
            {
                "id": str(r["id"]),
                "teamName": r["team_name"],
                "role": {
                    "canRead": True,
                    "canEdit": bool(r["owns"] or effective_admin),
                    "canSubmitRegistration": bool(r["owns"]),
                },
            }
            for r in rows
        )
        return Principal(
            claims.nt,
            effective_admin,
            row["id"] if row else None,
            row["official_team_id"] if row else None,
            row is not None,
            bool(row["owns"] or (effective_admin and selected is not None)) if row else False,
            own,
            options,
            selected is not None,
            admin_grant_id,
        )


async def has_current_admin_observation(
    session, nt: str, *, lock: bool = False, grant_id: UUID | None = None
) -> bool:
    """Negative guard only; current official role is asserted by the Principal."""
    sql = """SELECT id FROM workshop.workspace_role_grants
        WHERE nt=:nt AND role='admin' AND revoked_at IS NULL"""
    params = {"nt": nt}
    if grant_id is not None:
        sql += " AND id=:grant"
        params["grant"] = grant_id
    return await session.scalar(text(sql + (" FOR SHARE" if lock else "")), params) is not None


async def recheck_admin(session, p: Principal):
    """Check the same actual grant after authorization, before resource locks."""
    require_admin(p)
    if p.admin_grant_id is None or not await has_current_admin_observation(
        session, p.nt, lock=True, grant_id=p.admin_grant_id
    ):
        raise HTTPException(403, "Administrator authorization has changed.")
    return p


async def recheck_workspace(session, p: Principal, *, write=True):
    """Recheck live roster and delegated authority inside the operation transaction."""
    workspace = require_workspace(p, write=write)
    # Acquire role lock before roster if delegation might be needed. Own-team
    # membership remains independent even if a former admin grant was revoked.
    delegated = (
        p.may_delegate_workspace
        and p.admin_grant_id is not None
        and await has_current_admin_observation(
            session, p.nt, lock=True, grant_id=p.admin_grant_id
        )
    )
    current = (
        (
            await session.execute(
                text("""SELECT member_nt FROM workshop.team_workspaces
                    WHERE id=:workspace AND official_team_id=:team AND is_active FOR SHARE"""),
                {"workspace": workspace, "team": p.team_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if current is None:
        raise HTTPException(403, "Workspace membership has changed.")
    if p.owns_active_team and p.nt in current["member_nt"]:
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
        or current.workspace_id != previous.workspace_id
        or current.team_id != previous.team_id
    ):
        raise HTTPException(403, "Workspace authorization has changed.")
    if admin:
        require_admin(current)
    if (admin or (previous.may_delegate_workspace and not previous.owns_active_team)) and (
        current.admin_grant_id is None or current.admin_grant_id != previous.admin_grant_id
    ):
        raise HTTPException(403, "Administrator authorization has changed.")
    if write:
        require_workspace(current, write=True)
    return current
