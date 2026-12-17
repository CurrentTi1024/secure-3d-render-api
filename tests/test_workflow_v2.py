"""V2 public route tests using synthetic payloads and isolated SQLite storage."""

import base64
import hashlib
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image


def png():
    buffer = io.BytesIO()
    Image.new("RGBA", (16, 16), "#203044").save(buffer, "PNG")
    return buffer.getvalue()


def data(response, code=0):
    assert response.status_code == 200, response.text
    envelope = response.json()
    assert envelope["code"] == code, envelope
    return envelope["data"]


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api import main as api
    from workshop_api import store

    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setattr(store, "DSN", None)
    monkeypatch.setattr(store, "objects", None)
    return api, store


def test_six_previews_and_original_task_retry(isolated, monkeypatch):
    api, store = isolated
    from workshop_api import generation

    monkeypatch.setenv("AI_TOKEN", "test-private-token")
    monkeypatch.setenv("AI_URL", "https://example.invalid")
    app = api.create_app()
    key = "2027/test/preview"
    preview_calls = []
    requests = []

    def stored_asset(key, state, name, payload, kind):
        candidate = dict(
            id="a" * 32,
            name=name,
            source=kind,
            dimensions=[100] * 3,
            locked=False,
            version=1,
            calibrated=False,
        )
        store.put(api.path(key, candidate) + "model.glb", payload)
        return candidate

    def worker(op, files, **opts):
        assert op == "frame"
        preview_calls.append(opts["view"])
        return {"image": base64.b64encode(png()).decode()}

    generation.install(
        app, lambda: key, store.project, stored_asset, api.name_for, worker, api.path, api.node
    )

    @contextmanager
    def provider(method, address, **opts):
        req = httpx.Request(method, address)
        assert opts["headers"]["X-Project"] == key
        if address.endswith("/generate"):
            requests.append(opts["json"]["requestId"])
            payload = {"jobId": "attempt-" + str(len(requests))}
        elif address.endswith("/model"):
            yield httpx.Response(200, request=req, content=b"synthetic glb")
            return
        else:
            payload = {"status": "failed" if address.endswith("attempt-1") else "succeeded"}
        yield httpx.Response(200, request=req, json=payload)

    monkeypatch.setattr(generation.httpx, "stream", provider)
    with TestClient(app) as c:
        body = {
            "name": "Station gripper",
            "kind": "text",
            "prompt": "one gripper",
            "requestId": "same-submit",
        }
        job = data(c.post("/api/generate", json=body))["id"]
        assert data(c.post("/api/generate", json=body)) == {"id": job}
        data(c.post("/api/generate", json={**body, "prompt": "different"}), 409)
        assert len(requests) == 1
        endpoint = "/api/jobs/" + job
        assert data(c.post(endpoint + "/sync")) == {"status": "failed"}
        assert data(c.post(endpoint + "/retry")) == {"id": job}
        assert data(c.post(endpoint + "/retry")) == {"id": job}
        assert len(requests) == 2 and requests[0] != requests[1]
        assert data(c.post(endpoint + "/sync")) == {"status": "ready"}
        assert data(c.get("/api/tasks?status=ready"))["revision"] == 0
        assert [x["id"] for x in data(c.get("/api/jobs"))] == [job]
        for view in ("front", "back", "left", "right", "top", "bottom"):
            for _ in range(2):
                reply = c.get(endpoint + "/preview/" + view)
                assert reply.headers["content-type"] == "image/png"
                assert reply.content == png()
        assert preview_calls == ["iso", "front", "back", "left", "right", "top", "bottom"]
        assert c.get(endpoint + "/preview").content == png()
        response = data(
            c.post(
                endpoint + "/decide",
                json={"action": "save", "requestId": "save-ready", "expectedRevision": 0},
            )
        )
        assert response["assetId"] == "a" * 32
        data(c.get(endpoint + "/preview/bottom"), 404)
        assert data(c.get("/api/tasks?status=saved"))["total"] == 1
        assert not list(store.ROOT.rglob("pending*.png"))


def test_provider_call_does_not_hold_project_write_lock(isolated, monkeypatch):
    api, store = isolated
    from workshop_api import generation

    monkeypatch.setenv("AI_TOKEN", "test-private-token")
    monkeypatch.setenv("AI_URL", "https://example.invalid")
    app = api.create_app()
    key = "2027/test/lock"
    generation.install(
        app, lambda: key, store.project, api.asset, api.name_for, api.worker, api.path, api.node
    )
    started, resume = threading.Event(), threading.Event()

    @contextmanager
    def provider(method, address, **opts):
        started.set()
        assert resume.wait(7)
        yield httpx.Response(
            200, request=httpx.Request(method, address), json={"jobId": "test"}
        )

    monkeypatch.setattr(generation.httpx, "stream", provider)
    with TestClient(app) as c, ThreadPoolExecutor(max_workers=2) as pool:
        generate = pool.submit(
            c.post, "/api/generate", json={"name": "New", "kind": "text", "prompt": "fixture"}
        )
        try:
            assert started.wait(3)

            def update():
                with store.project(key, 0) as s:
                    s["marker"] = True

            pool.submit(update).result(timeout=3)
        finally:
            resume.set()
        data(generate.result(timeout=3))
    with store.project(key) as s:
        assert s["marker"] and s["revision"] == 1


def test_draft_replay_and_soft_deleted_source(isolated, monkeypatch):
    api, store = isolated
    key = "2027/test/assembly"
    from workshop_api.auth import identity

    api.app.dependency_overrides[identity] = lambda: (key, "editor")
    mutex = threading.Barrier(2)
    original = b"original fixture"
    src = dict(
        id="source",
        version=1,
        name="Fixture",
        source="upload",
        dimensions=[100] * 3,
        calibrated=True,
        locked=False,
        digest=hashlib.sha256(original).hexdigest(),
    )
    with store.project(key, 0) as s:
        s["assets"].append(src)
        store.put(api.path(key, src) + "model.glb", original)

    def worker(op, files=None, **opts):
        if op == "export":
            mutex.wait(timeout=7)
            return b"combined"
        if op == "frame":
            return {"image": base64.b64encode(png()).decode()}
        assert op == "inspect"
        return {"dimensions": [100] * 3}

    from workshop_api import assets
    from workshop_api.routes import drafts

    monkeypatch.setattr(drafts, "worker", worker)
    monkeypatch.setattr(assets, "worker", worker)
    scene = {
        "schemaVersion": 1,
        "instances": [{"id": "part", "assetId": src["id"], "assetVersion": 1}],
    }
    save = {
        "kind": "assembly",
        "expectedRevision": 1,
        "requestId": "same-key",
        "name": "Draft",
        "scene": scene,
    }
    try:
        with TestClient(api.app, headers={"X-Workshop": "1"}) as c:
            with ThreadPoolExecutor(2) as pool:
                first, second = [
                    pool.submit(c.post, "/api/drafts/save", json=save) for _ in range(2)
                ]
                one, two = data(first.result(timeout=10)), data(second.result(timeout=10))
            assert one == two and one["revision"] == 2
            assert len(list(store.ROOT.rglob("model.glb"))) == 2
            data(c.post("/api/drafts/save", json={**save, "name": "other"}), 409)
            endpoint = "/api/catalog/source/delete"
            deletion = {"expectedRevision": 2, "requestId": "delete-source"}
            assert data(c.post(endpoint, json=deletion)) == data(
                c.post(endpoint, json=deletion)
            )
            assert data(c.get("/api/catalog?scope=single"))["items"] == []
            data(c.get("/api/catalog/source"), 404)
            data(c.get("/api/preview/source/iso"), 404)
            assert store.get(api.path(key, src) + "model.glb") == original
            assert (
                data(c.get("/api/drafts/" + one["id"]))["scene"]["instances"][0]["assetId"]
                == "source"
            )
            frame = {"revision": 3, "frameSeq": 9, "scene": scene}
            data(c.post("/api/drafts/frame", json=frame), 404)
            assert (
                data(c.post("/api/drafts/frame", json={**frame, "draftId": one["id"]}))[
                    "frameSeq"
                ]
                == 9
            )
            api.app.dependency_overrides[identity] = lambda: ("2027/test/other", "editor")
            data(c.get("/api/drafts/" + one["id"]), 404)
    finally:
        api.app.dependency_overrides.clear()


def test_library_provision_is_atomic_and_repeatable(isolated, tmp_path, monkeypatch):
    _, store = isolated
    from workshop_api import assets, library

    payload = b"glTF synthetic"
    model = tmp_path / "arm.glb"
    model.write_bytes(payload)
    manifest = tmp_path / "library.json"
    entry = {
        "name": "Fixture arm",
        "category": "arm",
        "file": model.name,
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    key = "2027/test/library"
    monkeypatch.setattr(assets, "worker", lambda *a, **kw: {"dimensions": [100] * 3})
    manifest.write_text(json.dumps([entry, {**entry, "sha256": "0" * 64}]), encoding="utf8")
    with pytest.raises(ValueError, match="SHA-256"):
        library.provision(key, manifest)
    assert not list(tmp_path.rglob("model.glb"))
    manifest.write_text(json.dumps([entry]), encoding="utf8")
    assert library.provision(key, manifest) == 1
    assert library.provision(key, manifest) == 0
    with store.project(key) as state:
        item = state["assets"][0]
        assert state["revision"] == 1 and item["category"] == "arm" and item["locked"]
