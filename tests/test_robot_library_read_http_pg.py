from contextlib import asynccontextmanager
from uuid import UUID

import psycopg
from fastapi.testclient import TestClient
from test_postgresql_expand import alembic

from workshop_api.common_config import CATEGORY, VENDOR
from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.robot_library_read import RobotLibraryReader
from workshop_api.routes.common_config import VerifiedConfigPrincipal
from workshop_api.routes.robot_library_read import create_robot_library_read_router

pytest_plugins = ("test_postgresql_expand",)


def seed(dsn):
    vendor1, vendor2, category1, category2 = ids = [UUID(int=i) for i in range(101, 105)]
    with psycopg.connect(dsn) as pg:
        for ident, group, key, label in (
            (vendor1, VENDOR, "fanuc", "發那科"), (vendor2, VENDOR, "other", "Other"),
            (category1, CATEGORY, "arm", "機械臂"), (category2, CATEGORY, "gripper", "夾爪"),
        ):
            pg.execute(
                "INSERT INTO common_configs "
                "(id,config_group,config_key,value_json,created_at,updated_at,updated_by) "
                "VALUES (%s,%s,%s,jsonb_build_object('display_name',%s::text),now(),now(),'ops')",
                (ident, group, key, label),
            )
        for n, vendor, category, model, status, ref in (
            (1, vendor1, category1, "Arm 100%", "published", "https://example.test/arm"),
            (2, vendor2, category2, "Gripper 2", "published", "javascript:alert(1)"),
            (3, vendor1, category1, "Arm secret", "draft", None),
            (4, vendor1, category2, "Other secret", "unlisted", None),
            (5, category2, category1, "Wrong taxonomy", "published", None),
        ):
            pg.execute(
                "INSERT INTO robot_library_assets "
                "(id,vendor_config_id,category_config_id,model_name,reference_url,status,uploaded_by,"
                "bucket,model_key,format,size_bytes,checksum,preview_keys,created_at,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,'private-user','private-bucket',%s,'glb',10,'private-hash',"
                "'{\"front\":\"private-preview\"}',now(),now())",
                (UUID(int=n), vendor, category, model, ref, status, f"private-model-{n}"),
            )
        # Existing published assets can still be found under a historical label.
        pg.execute("UPDATE common_configs SET deleted_at=now() WHERE id=%s", (vendor1,))
    return tuple(str(ident) for ident in ids)


def test_catalog_linked_facets_stable_paging_and_projection(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    dsn, url = db_urls
    alembic(url, "upgrade", "head")
    vendor1, vendor2, category1, category2 = seed(dsn)
    db = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0), allow_local_plaintext=True)
    identity = None

    def verified():
        return identity

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            await db.dispose()

    app = create_app()
    app.router.lifespan_context = lifespan
    app.include_router(create_robot_library_read_router(RobotLibraryReader(db), verified))
    path = "/api/robot-library/v1/list"
    with TestClient(app) as client:
        def search(**filters):
            result = client.post(path, json=filters)
            assert result.status_code == 200
            result = result.json()
            assert set(result) == {"code", "message", "data"} and result["code"] == 0
            return result["data"]

        assert client.post(path, json={}).status_code == 401
        identity = VerifiedConfigPrincipal("member")
        page = search(limit=1)
        assert len(page["items"]) == 1 and page["next_after"] == str(UUID(int=1))
        assert page["items"][0]["vendor"]["display_name"] == "發那科"
        assert page["items"][0]["reference_url"] == "https://example.test/arm"
        second = search(limit=1, after=page["next_after"])
        assert second["items"][0]["reference_url"] is None and second["next_after"] is None
        assert page["vendors"] == second["vendors"] and len(page["vendors"]) == 2
        assert page["categories"] == second["categories"] and len(page["categories"]) == 2
        assert "private-" not in str(page)
        assert [v["id"] for v in search(category_id=category1)["vendors"]] == [vendor1]
        assert [c["id"] for c in search(vendor_ids=[vendor2])["categories"]] == [category2]
        assert len(search(vendor_ids=[vendor1, vendor2])["items"]) == 2
        assert len(search(query="100%")["items"]) == 1
        assert len(search(query="__%")["items"]) == 0
        assert len(search(query="發那")["items"]) == 1
        assert search(category_id=category2, vendor_ids=[vendor1])["items"] == []
        assert client.post(path, json={"query": "\x00"}).json()["code"] == 422
        assert client.post(path, json={"vendor_ids": [vendor1] * 33}).json()["code"] == 422
        assert client.get(path).status_code == 405
        identity = VerifiedConfigPrincipal("ops", True)
        assert len(search()["items"]) == 2
