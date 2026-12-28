"""Compose-specific opt-ins must never broaden the normal production transport policy."""

import asyncio
import runpy
from pathlib import Path

import httpx
import pytest

from workshop_api.app import create_workbench_app
from workshop_api.bootstrap import compose_fixture
from workshop_api.db import API_PROFILE, connection_options
from workshop_api.object_store import S3Limits, WorkbenchObjectStore, sdk_client
from workshop_api.v24_generation_worker import (
    Image2CADCallbackProvider,
    Text2CADCallbackProvider,
)
from workshop_api.v24_prompt_check import PromptChecker

ROOT = Path(__file__).resolve().parents[1]


def test_postgres_compose_only_exact_storage():
    _, opts = connection_options(
        "postgresql://workshop:test@postgres:5432/robotic-3d-workbench",
        API_PROFILE,
        allow_compose_local=True,
    )
    assert opts["ssl"] is False
    for dsn in (
        "postgresql://workshop:test@192.168.1.10/robotic-3d-workbench",
        "postgresql://workshop:test@postgres/company",
        "postgresql://workshop:test@postgres:6543/robotic-3d-workbench",
    ):
        with pytest.raises(ValueError):
            connection_options(dsn, API_PROFILE, allow_compose_local=True)
    _, opts = connection_options(
        "postgresql://user:secret@corp.example.invalid/robotic-3d-workbench", API_PROFILE
    )
    assert opts["ssl"].check_hostname and opts["ssl"].verify_mode != 0


def test_minio_compose_only_exact_endpoint_and_bucket():
    options = dict(access_key="test-access", secret_key="test-secret", region="us-east-1")
    client = sdk_client(
        endpoint="http://minio:9000", limits=S3Limits(), allow_compose_local=True, **options
    )
    assert client.meta.endpoint_url == "http://minio:9000"
    client.close()
    for endpoint in ("http://minio:9000", "http://minio.example.invalid:9000"):
        with pytest.raises(ValueError):
            sdk_client(endpoint=endpoint, limits=S3Limits(), **options)
    for endpoint in ("http://minio:9001", "http://192.168.1.10:9000"):
        with pytest.raises(ValueError):
            sdk_client(
                endpoint=endpoint, limits=S3Limits(), allow_compose_local=True, **options
            )
    with pytest.raises(ValueError):
        WorkbenchObjectStore.configure(
            endpoint="http://minio:9000",
            bucket="production-private",
            allow_compose_local=True,
            **options,
        )


def test_provider_compose_only_exact_scope_and_port():
    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200))
        ) as client:
            Image2CADCallbackProvider(
                "http://image-fixture:8080", allow_compose_fixture=True, client=client
            )
            Text2CADCallbackProvider(
                "http://text-fixture:8080", allow_compose_fixture=True, client=client
            )
            PromptChecker("http://text-fixture:8080", allow_compose_fixture=True, client=client)
            for factory in (Image2CADCallbackProvider, Text2CADCallbackProvider, PromptChecker):
                for host in (
                    "http://image-fixture:8080",
                    "http://text-fixture:8080",
                    "http://192.168.1.20:8080",
                ):
                    with pytest.raises(ValueError):
                        factory(host, client=client)
            for factory, origin in (
                (Image2CADCallbackProvider, "http://text-fixture:8080"),
                (Text2CADCallbackProvider, "http://image-fixture:8080"),
                (PromptChecker, "http://text-fixture:8081"),
            ):
                with pytest.raises(ValueError):
                    factory(origin, allow_compose_fixture=True, client=client)

    asyncio.run(exercise())


def test_fixture_mode_requires_local_storage_and_synthetic_identity(monkeypatch):
    monkeypatch.setenv("WORKSHOP_FIXTURE_MODE", "1")
    monkeypatch.setenv("WORKSHOP_COMPOSE_LOCAL_STORAGE", "0")
    monkeypatch.setenv("WORKSHOP_IDENTITY_FACTORY", "workshop_fixture_identity:factory")
    with pytest.raises(RuntimeError):
        compose_fixture()
    monkeypatch.setenv("WORKSHOP_COMPOSE_LOCAL_STORAGE", "1")
    monkeypatch.setenv("WORKSHOP_IDENTITY_FACTORY", "company:factory")
    with pytest.raises(RuntimeError):
        compose_fixture()
    monkeypatch.setenv("WORKSHOP_IDENTITY_FACTORY", "workshop_fixture_identity:factory")
    monkeypatch.setenv("IMAGE_CAD_URL", "http://image-fixture:8080")
    monkeypatch.setenv("TEXT_CAD_URL", "http://text-fixture:8080")
    monkeypatch.setenv("TEXT_CAD_PROMPT_CHECK_URL", "https://official.example.invalid")
    with pytest.raises(RuntimeError):
        compose_fixture()
    monkeypatch.setenv("TEXT_CAD_PROMPT_CHECK_URL", "http://text-fixture:8080")
    assert compose_fixture() is True
    monkeypatch.setenv("WORKSHOP_FIXTURE_MODE", "0")
    assert compose_fixture() is False


def test_lan_http_only_explicit_fixture_private_ipv4():
    kwargs = dict(db=object(), identity=object(), routers=[])
    assert create_workbench_app(origin="https://workbench.example.invalid", **kwargs)
    assert create_workbench_app(
        origin="http://192.168.1.10:8080", allow_fixture_lan_http=True, **kwargs
    )
    with pytest.raises(ValueError):
        create_workbench_app(origin="http://192.168.1.10:8080", **kwargs)
    for origin in (
        "http://8.8.8.8:8080",
        "http://public.example.invalid",
        "http://192.0.2.10:8080",
        "http://192.168.1.10:8080/path",
    ):
        with pytest.raises(ValueError):
            create_workbench_app(origin=origin, allow_fixture_lan_http=True, **kwargs)


def test_fixture_identity_never_auto_admin_or_guessed_token(monkeypatch):
    factory = runpy.run_path(str(ROOT / "tests/compose/workshop_fixture_identity.py"))[
        "factory"
    ]
    monkeypatch.setenv("WORKSHOP_FIXTURE_MODE", "0")
    monkeypatch.setenv("WORKSHOP_COMPOSE_LOCAL_STORAGE", "1")
    with pytest.raises(RuntimeError):
        factory()
    monkeypatch.setenv("WORKSHOP_FIXTURE_MODE", "1")
    monkeypatch.setenv("WORKSHOP_FIXTURE_TOKEN", "REPLACE_WITH_RANDOM_32_PLUS_CHAR_TOKEN")
    with pytest.raises(RuntimeError):
        factory()
    monkeypatch.setenv("WORKSHOP_FIXTURE_TOKEN", "abcd" * 12)
    verify = factory()
    assert asyncio.run(verify("wrong")) is None
    claims = asyncio.run(verify("abcd" * 12))
    assert claims.nt == "local-fixture-member" and claims.user_id == "fixture:local-fixture-member"


def test_init_local_compose_refuses_overwrite_and_public_network(tmp_path):
    prepare = runpy.run_path(str(ROOT / "scripts/init-local-compose.py"))["prepare"]
    (tmp_path / ".env.local.example").write_text(
        (ROOT / ".env.local.example").read_text(encoding="utf-8"), encoding="utf-8"
    )
    for host in ("127.0.0.1", "8.8.8.8", "0.0.0.0"):
        with pytest.raises(ValueError):
            prepare(tmp_path, host, 8080)
    assert prepare(tmp_path, "192.168.1.10", 8090) == "http://192.168.1.10:8090"
    payload = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "REPLACE_" not in payload and "WORKSHOP_ORIGIN=http://192.168.1.10:8090" in payload
    assert "HOST_BIND_IP=0.0.0.0" in payload
    assert (
        "LOCAL_MINIO_ACCESS_KEY=" in payload
        and "MINIO_ACCESS_KEY=${LOCAL_MINIO_ACCESS_KEY}" in payload
    )
    assert "WORKSHOP_FIXTURE_TOKEN=" in payload
    with pytest.raises(FileExistsError):
        prepare(tmp_path, "192.168.1.11", 8080)
    assert (tmp_path / ".env").read_text(encoding="utf-8") == payload
