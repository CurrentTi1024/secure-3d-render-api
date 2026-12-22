"""Read the normalized robot catalog without exposing its private object storage."""

from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import and_, or_, select, text

from workshop_api.common_config import CATEGORY, VENDOR
from workshop_api.db import AsyncDatabase
from workshop_api.db_schema import (
    common_configs,
    robot_library_assets,
)

_assets = robot_library_assets
_vendor = common_configs.alias("vendor")
_category = common_configs.alias("category")
_catalog = _assets.join(
    _vendor, and_(_assets.c.vendor_config_id == _vendor.c.id, _vendor.c.config_group == VENDOR),
).join(
    _category, and_(_assets.c.category_config_id == _category.c.id, _category.c.config_group == CATEGORY),
)


def _display_name(table):
    return table.c.value_json["display_name"].astext


def _tax_columns(table):
    return (table.c.id, table.c.config_key.label("slug"), _display_name(table).label("display_name"))


def _reference(value):
    if not value or len(value) > 2048 or any(ord(c) <= 32 or c == "\\" for c in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() in {"http", "https"} and parts.hostname and not (
            parts.username is not None or parts.password is not None
        ):
            _ = parts.port
            return value
    except ValueError:
        pass
    return None


class RobotLibraryReader:
    def __init__(self, database: AsyncDatabase):
        self.db = database

    async def list_published(
        self, *, query: str, category_id: UUID | None, vendor_ids: list[UUID],
        after: UUID | None, limit: int,
    ):
        query = query.strip()
        conditions = [_assets.c.status == "published"]
        if query:
            conditions.append(or_(
                _assets.c.model_name.icontains(query, autoescape=True),
                _assets.c.model_number.icontains(query, autoescape=True),
                _display_name(_vendor).icontains(query, autoescape=True),
            ))
        category_filter = [_category.c.id == category_id] if category_id else []
        vendor_filter = [_vendor.c.id.in_(vendor_ids)] if vendor_ids else []
        cursor_filter = [_assets.c.id > after] if after else []

        items = (select(
            _assets.c.id, _assets.c.model_name, _assets.c.model_number, _assets.c.format,
            _assets.c.reference_url, _vendor.c.id.label("vendor_id"),
            _vendor.c.config_key.label("vendor_slug"), _display_name(_vendor).label("vendor_name"),
            _category.c.id.label("category_id"), _category.c.config_key.label("category_slug"),
            _display_name(_category).label("category_name"),
        ).select_from(_catalog)
            .where(*conditions, *category_filter, *vendor_filter, *cursor_filter)
            .order_by(_assets.c.id).limit(limit + 1))

        def facets(table, filters):
            return (select(*_tax_columns(table)).select_from(_catalog)
                    .where(*conditions, *filters).distinct()
                    .order_by(table.c.config_key, table.c.id))

        async with self.db.engine.begin() as conn:
            # Both facet sets and page must reflect a single committed snapshot.
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            rows = (await conn.execute(items)).mappings().all()
            vendors = (await conn.execute(facets(_vendor, category_filter))).mappings().all()
            categories = (await conn.execute(facets(_category, vendor_filter))).mappings().all()
        page = []
        for row in rows[:limit]:
            page.append({
                "id": row.id,
                "model_name": row.model_name,
                "model_number": row.model_number,
                "format": row.format,
                "reference_url": _reference(row.reference_url),
                "vendor": {"id": row.vendor_id, "slug": row.vendor_slug, "display_name": row.vendor_name},
                "category": {"id": row.category_id, "slug": row.category_slug,
                             "display_name": row.category_name},
            })
        return {
            "items": page,
            "next_after": page[-1]["id"] if len(rows) > limit else None,
            "vendors": [dict(row) for row in vendors],
            "categories": [dict(row) for row in categories],
        }
