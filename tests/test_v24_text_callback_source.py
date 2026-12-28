"""Source-bound V2.4 callback regressions: no browser identity or MIME crossover."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.datastructures import Headers

from workshop_api import v24_callback, v24_reconcile
from workshop_api.app import WorkbenchBoundary
from workshop_api.v24_callback import CallbackKeys, validate_event


def terminal(model_mime):
    return {
        **{k: str(uuid4()) for k in ("requestId", "dispatchId", "executionId")},
        "event": "succeeded",
        "files": [
            {
                "key": f"output/{i}",
                "bytes": 100,
                "sha256": "a" * 64,
                "contentType": model_mime if i == 0 else "image/png",
            }
            for i in range(8)
        ],
    }


def test_trusted_source_is_resolved_only_from_verified_internal_key():
    key, browser = "i" * 32, "b" * 32
    network = CallbackKeys(key, mode="production")
    scope = {"client": ("203.0.113.7", 1234)}
    for supplied, source, expected in [
        (key, "image_video", "image_video"),
        (key, "text", "text"),
        (browser, "image_video", None),
        (browser, "text", None),
        ("wrong", "image_video", None),
        (key, "invalid", None),
    ]:
        assert (
            network.resolve(
                scope, Headers({"X-API-Key": supplied, "X-Provider-Source": source})
            )
            == expected
        )
    assert network.resolve(scope, Headers({"X-API-Key": key})) is None
    assert network.resolve(scope, Headers({"X-Provider-Source": "text"})) is None
    for header in ("authorization", "x-workshop-callback-source"):
        assert (
            network.resolve(
                scope, Headers({"X-API-Key": key, "X-Provider-Source": "text", header: "spoof"})
            )
            is None
        )
    assert (
        network.resolve(
            scope,
            Headers(
                raw=[
                    (b"x-api-key", key.encode()),
                    (b"x-provider-source", b"text"),
                    (b"x-provider-source", b"image_video"),
                ]
            ),
        )
        is None
    )
    with pytest.raises(ValueError):
        CallbackKeys("test-internal", mode="production")
    dev = CallbackKeys("test-internal", mode="development")
    assert (
        dev.resolve(scope, Headers({"X-API-Key": "test-internal", "X-Provider-Source": "text"}))
        == "text"
    )
    single = CallbackKeys(key, sources=("image_video",), mode="production")
    assert (
        single.resolve(scope, Headers({"X-API-Key": key, "X-Provider-Source": "text"})) is None
    )


def test_text_model_mime_wire_schema_is_source_specific():
    glb = terminal("model/gltf-binary")
    archive = terminal("application/zip")
    assert validate_event(glb, "image_video") == "succeeded"
    assert validate_event(glb, "text") == "succeeded"
    assert validate_event(archive, "text") == "succeeded"
    with pytest.raises(HTTPException) as denied:
        validate_event(archive, "image_video")
    assert denied.value.status_code == 422
    archive["files"][1]["contentType"] = "model/gltf-binary"
    with pytest.raises(HTTPException) as denied:
        validate_event(archive, "text")
    assert denied.value.status_code == 422


def test_cross_source_callback_cannot_reach_update(monkeypatch):
    calls = []
    event = terminal("application/zip")

    class DB:
        @asynccontextmanager
        async def transaction(self):
            yield None

    async def fake_row(_c, sql, **params):
        calls.append((sql, params))
        if "job_runtime_config" in sql:
            return {"scope": params.get("source", "global")}
        assert params["source"] == "text"
        assert "CASE WHEN j.source_type='text' THEN 'text' ELSE 'image_video' END" in sql
        return None  # No attempt belonging to the actual Text caller.

    async def forbidden(*_args, **_kwargs):
        pytest.fail("Cross-source callback must not mutate PG.")

    async def policy(_):
        return {}

    monkeypatch.setattr(v24_callback, "job_policy", policy)
    monkeypatch.setattr(v24_callback, "row", fake_row)
    monkeypatch.setattr(v24_callback, "run", forbidden)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(v24_callback.apply_callback(DB(), event, source_scope="text"))
    assert exc.value.status_code == 409
    assert calls[-1][1]["source"] == "text"
    calls.clear()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(v24_callback.apply_callback(DB(), event, source_scope="image_video"))
    assert exc.value.status_code == 422
    assert calls == []  # Image ZIP is wire-invalid, no permit release or DB lookup.


def test_http_boundary_passes_verified_source_not_client_assertion(monkeypatch):
    seen = []

    async def apply(db, data, *, source_scope):
        assert db == "fixture-db"
        seen.append(source_scope)
        return {"state": "succeeded", "applied": True}

    monkeypatch.setattr(v24_callback, "apply_callback", apply)
    app = FastAPI()
    app.include_router(v24_callback.create_callback_router(SimpleNamespace(db="fixture-db")))
    app.add_middleware(
        WorkbenchBoundary,
        origin="http://public.example",
        identity=None,
        routes=[v24_callback.PATH],
        callback_keys=CallbackKeys("i" * 32, mode="production"),
    )
    event = terminal("application/zip")

    async def scenario():
        for ip, expected, headers in [
            ("192.0.2.1", 200, {"X-API-Key": "i" * 32, "X-Provider-Source": "image_video"}),
            ("192.0.2.1", 200, {"X-API-Key": "i" * 32, "X-Provider-Source": "text"}),
            ("127.0.0.3", 403, {}),
            ("127.0.0.2", 403, {"X-API-Key": "b" * 32, "X-Provider-Source": "text"}),
            (
                "127.0.0.2",
                403,
                {
                    "X-API-Key": "i" * 32,
                    "X-Provider-Source": "text",
                    "authorization": "Bearer spoof",
                },
            ),
        ]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=(ip, 1234)),
                base_url="http://private.example",
            ) as c:
                response = await c.post(v24_callback.PATH, json=event, headers=headers)
                assert response.status_code == expected
                if expected == 200:
                    assert response.json()["code"] == 0

    asyncio.run(scenario())
    assert seen == ["image_video", "text"]


def test_manual_reconcile_source_mismatch_never_reads_private_receipt(monkeypatch):
    class DB:
        @asynccontextmanager
        async def transaction(self):
            yield None

    class Storage:
        async def get(self, *_args):
            pytest.fail("Wrong source operator query cannot read private receipt.")

    async def fake_row(_c, sql, **params):
        assert params["source"] == "text"
        assert "j.source_type='text'" in sql
        return None

    monkeypatch.setattr(v24_reconcile, "row", fake_row)
    with pytest.raises(ValueError, match="No matching authorized attempt"):
        asyncio.run(
            v24_reconcile.resolve(
                DB(),
                Storage(),
                uuid4(),
                uuid4(),
                uuid4(),
                operator="tester",
                evidence_id="incident-1",
                source_scope="text",
            )
        )
