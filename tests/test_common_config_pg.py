import asyncio

import pytest
from test_postgresql_expand import alembic

from workshop_api.common_config import (
    CATEGORY,
    VENDOR,
    CommonConfigService,
    ConfigConflict,
    ConfigNotFound,
    VerifiedConfigAdmin,
    validate_robot_taxonomy,
)
from workshop_api.db import AsyncDatabase, DatabaseProfile

pytest_plugins = ("test_postgresql_expand",)


def test_common_config_lifecycle_and_literal_search(db_urls):
    _, url = db_urls
    alembic(url, "upgrade", "head")

    async def exercise():
        db = AsyncDatabase(url, DatabaseProfile(pool_size=2, max_overflow=0), allow_local_plaintext=True)
        svc = CommonConfigService(db)
        admin = VerifiedConfigAdmin("test-admin")
        try:
            for denied in (None, True, {"role": "admin"}):
                with pytest.raises(PermissionError):
                    await svc.create(denied, VENDOR, key="fanuc", display_name="FANUC")
            with pytest.raises(PermissionError):
                await svc.search(VENDOR, include_hidden=True)
            with pytest.raises(ValueError):
                await svc.search("runtime.secret")
            with pytest.raises(ValueError):
                await svc.create(admin, VENDOR, key="中文", display_name="X")
            vendor = await svc.create(admin, VENDOR, key="fanuc", display_name="發那科 100%")
            await svc.create(admin, VENDOR, key="other", display_name="Other")
            category = await svc.create(admin, CATEGORY, key="fanuc", display_name="機械臂")
            assert (await svc.search(VENDOR, query="100%"))[0][0]["id"] == vendor
            assert await svc.search(VENDOR, query="_") == ([], False)
            assert (await svc.search(VENDOR, limit=1))[1]
            async with db.engine.begin() as conn:
                await validate_robot_taxonomy(conn, vendor=vendor, category=category)
                with pytest.raises(ValueError):
                    await validate_robot_taxonomy(conn, vendor=category, category=vendor)
            await svc.edit(admin, VENDOR, vendor, display_name="FANUC", sort_order=9, active=False)
            assert not (await svc.search(VENDOR, query="fanuc"))[0]
            with pytest.raises(ConfigNotFound):
                await svc.delete(admin, CATEGORY, vendor)
            await svc.delete(admin, VENDOR, vendor)
            async with db.engine.begin() as conn:
                with pytest.raises(ValueError):
                    await validate_robot_taxonomy(conn, vendor=vendor, category=category)
            with pytest.raises(ConfigConflict):
                await svc.create(admin, VENDOR, key="fanuc", display_name="duplicate")
            await svc.restore(admin, VENDOR, vendor)
            row = (await svc.search(VENDOR, query="fanuc", admin=admin, include_hidden=True))[0][0]
            assert (row["id"], row["config_key"], row["display_name"]) == (vendor, "fanuc", "FANUC")
            assert row["deleted_at"] is None and row["is_active"] is False
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_duplicate_slug_has_one_winner(db_urls):
    _, url = db_urls
    alembic(url, "upgrade", "head")

    async def exercise():
        db = AsyncDatabase(url, DatabaseProfile(pool_size=4, max_overflow=0), allow_local_plaintext=True)
        svc = CommonConfigService(db)
        admin = VerifiedConfigAdmin("test-admin")
        try:
            results = await asyncio.gather(*[
                svc.create(admin, CATEGORY, key="arm", display_name="機械臂") for _ in range(6)
            ], return_exceptions=True)
            assert sum(isinstance(result, ConfigConflict) for result in results) == 5
            rows, _ = await svc.search(CATEGORY)
            assert len(rows) == 1
        finally:
            await db.dispose()

    asyncio.run(exercise())


def test_taxonomy_validation_locks_until_asset_transaction_ends(db_urls):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    _, url = db_urls
    alembic(url, "upgrade", "head")

    async def exercise():
        db = AsyncDatabase(url, DatabaseProfile(pool_size=2, max_overflow=0), allow_local_plaintext=True)
        svc = CommonConfigService(db)
        admin = VerifiedConfigAdmin("test-admin")
        try:
            vendor = await svc.create(admin, VENDOR, key="vendor", display_name="Vendor")
            category = await svc.create(admin, CATEGORY, key="arm", display_name="Arm")
            async with db.engine.begin() as asset_tx:
                await validate_robot_taxonomy(asset_tx, vendor=vendor, category=category)
                with pytest.raises(DBAPIError) as got:
                    async with db.engine.begin() as edit_tx:
                        await edit_tx.execute(text("SET LOCAL lock_timeout = '150ms'"))
                        await edit_tx.execute(
                            text("UPDATE common_configs SET is_active=false WHERE id=:id"), {"id": vendor})
                assert got.value.orig.sqlstate == "55P03"
            await svc.delete(admin, VENDOR, vendor)
            assert await svc.search(VENDOR) == ([], False)
        finally:
            await db.dispose()

    asyncio.run(exercise())
