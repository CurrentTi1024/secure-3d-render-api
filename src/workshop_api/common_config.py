"""Shared frontend settings; verified identity is supplied by the application."""
import re
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import common_configs as configs

VENDOR = "robot_library.vendor"
CATEGORY = "robot_library.category"
PUBLIC_GROUPS = frozenset({VENDOR, CATEGORY})
_KEY = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.ASCII)


@dataclass(frozen=True)
class VerifiedConfigAdmin:
    """Construct only after validating the caller's admin authorization."""

    subject: str

    def __post_init__(self):
        if not isinstance(self.subject, str) or not self.subject.strip() or len(self.subject) > 256:
            raise ValueError("Invalid administrator identity.")


class ConfigConflict(Exception):
    pass


class ConfigNotFound(Exception):
    pass


def _authorize(admin):
    if not isinstance(admin, VerifiedConfigAdmin):
        raise PermissionError("Administrator access is required.")


def _group(group):
    if group not in PUBLIC_GROUPS:
        raise ValueError("Unsupported configuration group.")


def _edit_values(display_name, sort_order, active):
    if not isinstance(display_name, str) or not 1 <= len(display_name.strip()) <= 120:
        raise ValueError("Display name must have 1 to 120 characters.")
    if any(ord(c) < 32 or ord(c) == 127 for c in display_name):
        raise ValueError("Display name cannot contain control characters.")
    if type(sort_order) is not int or not -10000 <= sort_order <= 10000:
        raise ValueError("Invalid sort order.")
    if type(active) is not bool:
        raise ValueError("Invalid active flag.")
    return {"value_json": {"display_name": display_name.strip()},
            "sort_order": sort_order, "is_active": active}


async def validate_robot_taxonomy(conn: AsyncConnection, *, vendor: UUID, category: UUID) -> None:
    """Call inside the transaction that creates or publishes an asset.

    PostgreSQL locks both rows in ID order until the caller commits so a
    concurrent deactivation cannot race past this verification.
    """
    if vendor == category:
        raise ValueError("Vendor and category must be different.")
    rows = (await conn.execute(
        select(configs.c.id, configs.c.config_group)
        .where(configs.c.id.in_([vendor, category]), configs.c.is_active,
               configs.c.deleted_at.is_(None))
        .order_by(configs.c.id).with_for_update(read=True)
    )).all()
    if {row.id: row.config_group for row in rows} != {vendor: VENDOR, category: CATEGORY}:
        raise ValueError("Select an active vendor and category.")


class CommonConfigService:
    def __init__(self, database: AsyncDatabase):
        self.db = database

    async def search(self, group, *, query="", offset=0, limit=25, admin=None, include_hidden=False):
        _group(group)
        if include_hidden:
            _authorize(admin)
        if (type(offset) is not int or not 0 <= offset <= 10000
                or type(limit) is not int or not 1 <= limit <= 100
                or not isinstance(query, str) or len(query) > 120 or "\x00" in query):
            raise ValueError("Invalid search parameters.")
        cols = [configs.c.id, configs.c.config_key, configs.c.sort_order,
                configs.c.value_json["display_name"].astext.label("display_name")]
        if include_hidden:
            cols += [configs.c.is_active, configs.c.deleted_at]
        stmt = select(*cols).where(configs.c.config_group == group)
        if not include_hidden:
            stmt = stmt.where(configs.c.is_active, configs.c.deleted_at.is_(None))
        query = query.strip()
        if query:
            stmt = stmt.where(configs.c.config_key.icontains(query, autoescape=True)
                              | configs.c.value_json["display_name"].astext.icontains(query, autoescape=True))
        stmt = stmt.order_by(configs.c.sort_order, configs.c.config_key).offset(offset).limit(limit + 1)
        async with self.db.engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [dict(row) for row in rows[:limit]], len(rows) > limit

    async def create(self, admin, group, *, key, display_name, sort_order=0, active=True):
        _authorize(admin)
        _group(group)
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError("Configuration key must be a stable ASCII slug.")
        values = _edit_values(display_name, sort_order, active)
        ident = uuid4()
        try:
            async with self.db.engine.begin() as conn:
                await conn.execute(insert(configs).values(
                    id=ident, config_group=group, config_key=key,
                    created_at=func.now(), updated_at=func.now(), updated_by=admin.subject, **values))
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            raise ConfigConflict("This configuration key already exists; restore it if deleted.") from exc
        return ident

    async def edit(self, admin, group, ident, *, display_name, sort_order, active):
        await self._change(admin, group, ident, deleted=False,
                           **_edit_values(display_name, sort_order, active))

    async def delete(self, admin, group, ident):
        await self._change(admin, group, ident, deleted=False, deleted_at=func.now())

    async def restore(self, admin, group, ident):
        # Restore the previous enabled flag rather than enabling an inactive option.
        await self._change(admin, group, ident, deleted=True, deleted_at=None)

    async def _change(self, admin, group, ident, *, deleted, **values):
        _authorize(admin)
        _group(group)
        archived = configs.c.deleted_at.is_not(None) if deleted else configs.c.deleted_at.is_(None)
        stmt = (update(configs).where(configs.c.id == ident, configs.c.config_group == group, archived)
                .values(updated_by=admin.subject, updated_at=func.now(), **values)
                .returning(configs.c.id))
        async with self.db.engine.begin() as conn:
            if (await conn.execute(stmt)).scalar_one_or_none() is None:
                raise ConfigNotFound("Configuration does not exist in this group or state.")
