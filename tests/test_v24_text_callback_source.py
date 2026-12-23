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
from workshop_api.v23_app import V23Boundary
from workshop_api.v24_callback import CallbackNetwork, validate_event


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


def test_trusted_source_is_resolved_only_from_disjoint_peer():
    network = CallbackNetwork("127.0.0.1/32,fd00:1::/64", "127.0.0.2/32,fd00:2::/64")
    for peer, expected in [
        ("127.0.0.1", "image_video"),
        ("127.0.0.2", "text"),
        ("::ffff:127.0.0.2", "text"),
        ("fd00:1::1", "image_video"),
        ("fd00:2::1", "text"),
        ("127.0.0.3", None),
    ]:
        assert network.resolve({"client": (peer, 1234)}, Headers()) == expected
    for header in (
        "authorization",
        "x-forwarded-for",
        "x-provider-source",
        "x-workshop-callback-source",
    ):
        assert (
            network.resolve({"client": ("127.0.0.2", 1234)}, Headers({header: "image_video"}))
            is None
        )
    for a, b in [
        ("10.0.0.0/24", "10.0.0.5/32"),
        ("fd00:1::/64", "fd00:1::1/128"),
        ("127.0.0.1/32", "::ffff:127.0.0.1/128"),
        ("8.8.8.8/32", ""),
    ]:
        with pytest.raises(ValueError):
            CallbackNetwork(a, b)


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
            return {"provider_protocol": "callback_v24"}
        assert params["source"] == "text"
        assert "j.source_type='text'" in sql
        return None  # No attempt belonging to the actual Text caller.

    async def forbidden(*_args, **_kwargs):
        pytest.fail("Cross-source callback must not mutate PG.")

    monkeypatch.setattr(v24_callback, "row", fake_row)
    monkeypatch.setattr(v24_callback, "run", forbidden)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(v24_callback.apply_callback(DB(), event, source_scope="text"))
    assert exc.value.status_code == 409
    assert calls[1][1]["source"] == "text"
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
        V23Boundary,
        origin="http://public.example",
        identity=None,
        routes=[v24_callback.PATH],
        callback_network=CallbackNetwork("127.0.0.1/32", "127.0.0.2/32"),
    )
    event = terminal("application/zip")

    async def scenario():
        for ip, expected, headers in [
            ("127.0.0.1", 200, {}),
            ("127.0.0.2", 200, {}),
            ("127.0.0.3", 403, {}),
            ("127.0.0.2", 403, {"x-workshop-callback-source": "image_video"}),
            ("127.0.0.2", 403, {"authorization": "Bearer spoof"}),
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
