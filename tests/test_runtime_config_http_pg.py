from contextlib import asynccontextmanager

from fastapi.testclient import TestClient
from test_postgresql_expand import alembic

from workshop_api.db import AsyncDatabase, DatabaseProfile
from workshop_api.routes.common_config import VerifiedConfigPrincipal
from workshop_api.routes.runtime_config import create_runtime_config_router

pytest_plugins = ("test_postgresql_expand",)


def test_worker_runtime_config_hot_tuning_and_guardrails(db_urls, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api.main import create_app

    _, url = db_urls
    alembic(url, "upgrade", "head")
    database = AsyncDatabase(url, DatabaseProfile(pool_size=1, max_overflow=0),
                             allow_local_plaintext=True)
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
    app.include_router(create_runtime_config_router(database, verified))
    with TestClient(app) as client:
        def post(action, body=None, code=0, status=200):
            response = client.post("/api/job-runtime/v1/" + action, json=body or {})
            assert response.status_code == status
            result = response.json()
            assert set(result) == {"code", "message", "data"}
            assert result["code"] == code
            return result["data"]

        post("read", code=401, status=401)
        identity = VerifiedConfigPrincipal("ordinary")
        post("read", code=403)
        post("update", {"admission_limit": 3}, code=403)
        identity = VerifiedConfigPrincipal("ops", True)
        initial = post("read")
        assert initial["worker_global_concurrency"] == 4
        assert initial["lease_seconds"] == 240
        for unsafe in ({}, {"lease_seconds": 10}, {"heartbeat_seconds": 5},
                       {"admission_limit": None}, {"admission_limit": True},
                       {"worker_concurrency": 0}, {"worker_global_concurrency": 1001}):
            post("update", unsafe, code=422)
        paused = post("update", {"admission_limit": 0, "worker_concurrency": 1})
        assert paused["worker_concurrency"] == 1 and paused["admission_limit"] == 0
        assert paused["updated_by"] == "ops"
        assert post("read") == paused
        final = post("update", {"admission_limit": 3, "admission_window_seconds": 120})
        assert final["worker_concurrency"] == 1 and final["worker_global_concurrency"] == 4
        assert final["admission_limit"] == 3 and final["admission_window_seconds"] == 120
        assert final["lease_seconds"] == 240
