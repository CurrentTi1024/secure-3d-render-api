from contextlib import asynccontextmanager

from fastapi.testclient import TestClient
from test_postgresql_expand import alembic

from workshop_api.common_config import VENDOR, CommonConfigService
from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.routes.common_config import (
    VerifiedConfigPrincipal,
    create_common_config_router,
)

pytest_plugins = ("test_postgresql_expand",)


def test_post_config_remote_search_and_admin_lifecycle(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    _, url = db_urls
    alembic(url, "upgrade", "head")
    database = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0),
                             allow_local_plaintext=True)
    svc = CommonConfigService(database)
    identity = None

    def verified():
        return identity

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            await database.dispose()

    app = create_app()
    app.router.lifespan_context = lifespan
    app.include_router(create_common_config_router(svc, verified))
    base = "/api/common-config/v1/"
    with TestClient(app) as client:
        def call(action, body, code=0, status=200):
            result = client.post(base + action, json=body)
            assert result.status_code == status
            body = result.json()
            assert set(body) == {"code", "message", "data"}
            assert body["code"] == code and isinstance(body["message"], str) and body["message"]
            if code:
                assert body["data"] is None
            return body["data"]

        create = {"group": VENDOR, "key": "fanuc", "display_name": "發那科"}
        call("list", {"group": VENDOR}, 401, 401)
        identity = VerifiedConfigPrincipal("member")
        assert call("list", {"group": VENDOR})["items"] == []
        call("create", create, 403)
        call("list", {"group": VENDOR, "include_hidden": True}, 403)
        # Caller-supplied fields and admin headers cannot change verified identity.
        response = client.post(base + "create", json=create, headers={"x-workshop-library-admin": "1"})
        assert response.json()["code"] == 403
        identity = VerifiedConfigPrincipal("admin", True)
        ident = call("create", create)["id"]
        call("create", create, 409)
        call("list", {"group": "runtime.secret"}, 422)
        call("list", {"group": VENDOR, "limit": "1"}, 422)
        assert client.get(base + "list").status_code == 405
        result = call("list", {"group": VENDOR, "query": "發那"})
        assert result["items"][0]["id"] == ident and result["next_offset"] is None
        address = {"group": VENDOR, "id": ident}
        update = {**address, "display_name": "FANUC", "sort_order": 10, "active": True}
        call("update", {**update, "key": "new"}, 422)
        call("update", update)
        call("delete", address)
        assert call("list", {"group": VENDOR})["items"] == []
        hidden = call("list", {"group": VENDOR, "include_hidden": True})["items"][0]
        assert hidden["config_key"] == "fanuc" and hidden["deleted_at"] is not None
        call("restore", address)
        assert call("list", {"group": VENDOR})["items"][0]["display_name"] == "FANUC"
        call("delete", {**address, "group": "robot_library.category"}, 404)
