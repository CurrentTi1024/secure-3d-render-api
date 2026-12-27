"""V2 public route tests using synthetic payloads and isolated SQLite storage."""

import base64
import hashlib
import io
import json
import os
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
    if not os.getenv("WORKSHOP_INTERNAL_API_KEY"):
        monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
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
    malformed = iter(([], {"status": []}))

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
        image = base64.b64encode(png()).decode()
        if op == "preview-six":
            preview_calls.append("preview-six")
            return {"views": {view: image for view in generation.ORTHOGONAL}}
        assert op == "frame"
        preview_calls.append(opts["view"])
        return {"image": image}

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
            payload = next(
                malformed,
                {
                    "status": "failed" if address.endswith("attempt-1") else "succeeded",
                },
            )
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
        for _ in range(2):
            data(c.post(endpoint + "/sync"), 502)
        assert data(c.get("/api/tasks?status=pending"))["total"] == 1
        assert data(c.post(endpoint + "/sync")) == {"status": "failed"}
        assert data(c.post(endpoint + "/retry")) == {"id": job}
        assert data(c.post(endpoint + "/retry")) == {"id": job}
        assert len(requests) == 2 and requests[0] != requests[1]
        assert data(c.post(endpoint + "/sync")) == {"status": "ready"}
        ready = data(c.get("/api/tasks?status=ready"))
        assert ready["revision"] == 0
        assert "previewAssetId" not in ready["items"][0]
        filtered = data(c.get("/api/tasks?status=failed"))
        assert filtered["items"] == [] and filtered["total"] == 0
        assert filtered["counts"] == {
            "": 1,
            "pending": 0,
            "queued": 0,
            "running": 0,
            "ready": 1,
            "saved": 0,
            "discarded": 0,
            "failed": 0,
        }
        assert [x["id"] for x in data(c.get("/api/jobs"))] == [job]
        for view in ("front", "back", "left", "right", "top", "bottom"):
            for _ in range(2):
                reply = c.get(endpoint + "/preview/" + view)
                assert reply.headers["content-type"] == "image/png"
                assert reply.content == png()
        assert preview_calls == ["preview-six", "iso"]
        assert c.get(endpoint + "/preview").content == png()
        response = data(
            c.post(
                endpoint + "/decide",
                json={"action": "save", "requestId": "save-ready", "expectedRevision": 0},
            )
        )
        assert response["assetId"] == "a" * 32
        data(c.get(endpoint + "/preview/bottom"), 404)
        def saved_row():
            tasks = data(c.get("/api/tasks?status=saved"))
            assert tasks["total"] == 1
            return tasks["items"][0]

        assert saved_row()["previewAssetId"] == response["assetId"]
        assert saved_row()["previewAssetVersion"] == 1
        with store.project(key, generation_only=True) as state:
            state["assets"][0]["version"] = 2
        assert saved_row()["previewAssetVersion"] == 2
        for flag in ("componentOnly", "deleted"):
            with store.project(key, generation_only=True) as state:
                state["assets"][0]["componentOnly"] = False
                state["assets"][0][flag] = True
            row = saved_row()
            assert "previewAssetId" not in row and "previewAssetVersion" not in row
        assert not list(store.ROOT.rglob("pending*.png"))



def test_task_filters_and_active_polling_stay_project_scoped(isolated, monkeypatch):
    api, store = isolated
    from workshop_api import auth

    token = "synthetic-workshop-trusted-gateway-token"
    monkeypatch.setattr(auth, "DEMO", False)
    monkeypatch.setenv("GATEWAY_TOKEN", token)
    alpha, beta = "2027/team-a/task-filter", "2027/team-b/task-filter"

    with store.project(alpha, generation_only=True) as state:
        state["assets"].extend([
            {"id": "public", "version": 2, "name": "Final Fixture", "source": "text"},
            {"id": "hidden", "version": 1, "name": "Internal Label", "source": "text",
             "componentOnly": True},
            {"id": "deleted", "version": 1, "name": "Retired Label", "source": "text",
             "deleted": True},
        ])
        state["jobs"] = {
            f"pic-{i}": dict(
                name=f"Cell A Photo {i}", kind="image", status="pending",
                stage="running" if i % 3 == 0 else "queued",
            )
            for i in range(12)
        }
        state["jobs"].update(
            text_pending=dict(name="Cell A Text", kind="text", status="pending", stage="queued"),
            other_img=dict(name="Cell B", kind="image", status="pending", stage="running"),
            requested=dict(name="Requested Design", kind="text", status="succeeded", asset="public"),
            hidden=dict(name="Usual request", kind="text", status="saved", asset="hidden"),
            retired=dict(name="Old request", kind="text", status="saved", asset="deleted"),
        )
    with store.project(beta, generation_only=True) as state:
        state["jobs"] = {
            "other-team": dict(name="Cell A Photo", kind="image", status="pending", stage="queued"),
        }

    def headers(project=alpha, role="editor"):
        return {
            "X-Gateway-Token": token, "X-Workshop-Project": project, "X-Workshop-Role": role,
        }

    with TestClient(api.app) as c:
        def tasks(project=alpha, **query):
            return data(c.get("/api/tasks", headers=headers(project), params=query))

        first = tasks(source="image", query=" ＣＥＬＬ a ", status="pending")
        second = tasks(source="image", query="cell a", status="pending", page=2)
        assert len(first["items"]) == 9 and len(second["items"]) == 3
        assert first["total"] == second["total"] == 12
        assert first["activeTotal"] == second["activeTotal"] == 14
        assert [x["id"] for x in first["items"] + second["items"]] == [
            f"pic-{i}" for i in reversed(range(12))
        ]
        running = tasks(source="image", query="cell a", status="running")
        assert running["total"] == 4 and running["counts"] == first["counts"]
        assert running["counts"] == {
            "": 12, "pending": 12, "queued": 8, "running": 4,
            "ready": 0, "saved": 0, "discarded": 0, "failed": 0,
        }
        text = tasks(source="text", query="cell a")
        assert [x["id"] for x in text["items"]] == ["text_pending"]
        assert text["activeTotal"] == 14 and text["counts"]["queued"] == 1
        saved = tasks(source="text", query="final ﬁxture", status="saved")
        assert saved["total"] == 1 and saved["activeTotal"] == 14
        row, = saved["items"]
        assert row["name"] == "Requested Design" and row["modelName"] == "Final Fixture"
        assert row["previewAssetId"] == "public" and row["previewAssetVersion"] == 2
        assert tasks(source="text", query="requested")["total"] == 1
        for query in ("internal label", "retired label", "   no match "):
            empty = tasks(source="text", query=query)
            assert not empty["items"] and empty["total"] == 0 and empty["activeTotal"] == 14
        other = tasks(beta, source="image", query="cell a", status="pending")
        assert other["total"] == other["activeTotal"] == 1
        assert [row["id"] for row in other["items"]] == ["other-team"]
        assert all(
            row["id"] != "other-team"
            for row in data(c.get("/api/jobs", headers=headers()))
        )
        jobs = data(c.get("/api/jobs", headers=headers()))
        assert sum(row["status"] == "pending" for row in jobs) == 14
        assert c.get("/api/tasks", headers=headers(role="judge")).status_code == 401
        data(c.get("/api/tasks?source=video", headers=headers()), 422)
        data(c.get("/api/tasks", headers=headers(), params={"query": "x" * 129}), 422)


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
            return {"image": base64.b64encode(png()).decode(), "proxy": "internal only"}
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
            assert "proxy" not in data(
                c.post(
                    "/api/drafts/frame",
                    json={**frame, "draftId": one["id"]},
                )
            )
            cloned = {
                **scene,
                "instances": scene["instances"]
                + [{**scene["instances"][0], "id": "duplicate"}],
            }
            data(
                c.post(
                    "/api/drafts/frame",
                    json={
                        **frame,
                        "draftId": one["id"],
                        "scene": cloned,
                    },
                ),
                404,
            )
            data(
                c.post(
                    "/api/drafts/save",
                    json={
                        **save,
                        "id": one["id"],
                        "scene": cloned,
                        "expectedRevision": 3,
                        "requestId": "copy-hidden-instance",
                    },
                ),
                404,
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


def test_gateway_projects_judges_and_mutation_origin(isolated, monkeypatch):
    api, store = isolated
    from workshop_api import auth

    token = "local-regression-gateway-only"
    monkeypatch.setenv("GATEWAY_TOKEN", token)
    monkeypatch.setattr(auth, "DEMO", False)
    key = "2027/test/gateway"
    with store.project(key, 0) as state:
        for ident, source, extra in (
            ("single", "upload", {}),
            ("draft", "assembly", {"manifest": {}}),
            ("final", "assembly", {}),
        ):
            state["assets"].append(
                dict(id=ident, name=ident, source=source, version=1, **extra)
            )

    def headers(role, project=key):
        return {
            "X-Gateway-Token": token,
            "X-Workshop-Project": project,
            "X-Workshop-Role": role,
            "X-Workshop": "1",
        }

    with TestClient(api.app) as c:
        assert c.get("/api/catalog?scope=published").status_code == 401
        apps = data(c.get("/api/catalog?scope=published", headers=headers("judge")))
        assert [x["id"] for x in apps["items"]] == ["final"]
        assert c.get("/api/catalog?scope=single", headers=headers("judge")).status_code == 401
        data(c.get("/api/preview/draft/iso", headers=headers("judge")), 404)
        data(c.get("/api/catalog/single", headers=headers("editor", "2027/test/other")), 404)
        denied = c.post(
            "/api/catalog/single/delete",
            json={
                "expectedRevision": 1,
                "requestId": "review-denied",
            },
            headers={**headers("editor"), "Sec-Fetch-Site": "cross-site"},
        )
        assert denied.status_code == 401



def test_stock_admin_taxonomy_with_trusted_gateway(isolated, monkeypatch):
    api, store = isolated
    from workshop_api import auth

    token = "isolated-gateway-credential-for-taxonomy"
    project = "2027/team-a/taxonomy"
    other = "2027/team-b/taxonomy"
    admin_path = "/api/library-admin/taxonomy"
    public_path = "/api/library/taxonomy"
    monkeypatch.setenv("GATEWAY_TOKEN", token)
    entity = {
        "X-Workshop": "1",
        "X-Gateway-Token": token,
        "X-Workshop-Project": project,
        "X-Workshop-Role": "editor",
    }
    admin = {**entity, "X-Workshop-Library-Admin": "1"}
    with TestClient(api.app) as c:
        monkeypatch.setattr(auth, "DEMO", True)
        data(c.get(admin_path + "?kind=vendor", headers=admin), 403)
        data(c.post(admin_path, headers=admin, json={"kind": "vendor", "name": "Denied"}), 403)

        monkeypatch.setattr(auth, "DEMO", False)
        assert c.get(admin_path + "?kind=vendor", headers={"X-Workshop-Library-Admin": "1"}).status_code == 401
        data(c.get(admin_path + "?kind=vendor", headers=entity), 403)
        data(c.post(admin_path, headers=entity, json={"kind": "vendor", "name": "Denied"}), 403)
        judge = {**admin, "X-Workshop-Role": "judge"}
        assert c.get(admin_path + "?kind=vendor", headers=judge).status_code == 401
        assert c.get(public_path, headers=judge).status_code == 401
        duplicate_header = list(admin.items()) + [("X-Workshop-Library-Admin", "1")]
        data(c.get(admin_path + "?kind=vendor", headers=duplicate_header), 403)

        def create(kind, name, headers=admin):
            return data(c.post(admin_path, headers=headers, json={"kind": kind, "name": name}))

        before = data(c.get(public_path, headers=entity))
        assert [x["id"] for x in before["categories"]][-1] == "unclassified"
        assert before["vendors"] == []
        with ThreadPoolExecutor(max_workers=2) as pool:
            duplicate_creates = list(pool.map(
                lambda label: create("category", label), [" Ｖｉｓｉｏｎ  Kits ", "vision kits"]
            ))
        assert duplicate_creates[0] == duplicate_creates[1]
        custom = duplicate_creates[0]
        assert custom["id"] == "custom-vision-kits"
        vendor = create("vendor", "Vendor Ａ")
        assert vendor == {"id": "vendor-a", "name": "Vendor A"}
        assert create("vendor", " vendor a ") == vendor
        accented = create("vendor", "Café")
        plain = create("vendor", "Cafe")
        assert accented["id"] != plain["id"]
        chinese = create("category", "視覺檢測")
        assert chinese["id"].startswith("custom-") and len(chinese["id"]) <= 64
        assert create("category", " 視覺檢測 ") == chinese
        assert create("category", "arm") == {"id": "arm", "name": "Robot arms"}
        data(c.post(admin_path, headers=admin, json={"kind": "category", "name": "未分類"}), 422)
        data(c.post(admin_path, headers=admin, json={"kind": "vendor", "name": "Unspecified"}), 422)

        def search(kind, query, headers=admin):
            return data(c.get(admin_path, headers=headers, params={"kind": kind, "query": query}))["items"]

        assert search("vendor", " ｖＥＮＤＯＲ ") == [vendor]
        assert search("category", "視覺") == [chinese]
        assert not search("category", "unclassified")
        options = data(c.get(public_path, headers=entity))
        assert {row["id"] for row in options["vendors"]} == {
            accented["id"], plain["id"], vendor["id"]
        }
        page = data(c.get("/api/catalog", headers=entity, params={
            "scope": "library", "category": custom["id"], "query": "nothing", "page": 9
        }))
        assert page["total"] == 0 and page["items"] == [] and page["revision"] == 0
        assert custom in page["categories"] and chinese in page["categories"]
        assert vendor in page["vendors"]

        foreign = {**admin, "X-Workshop-Project": other}
        assert not search("vendor", "vendor-a", headers=foreign)
        assert not search("category", "vision", headers=foreign)
        data(c.get("/api/catalog", headers=foreign, params={
            "scope": "library", "category": custom["id"]
        }), 422)
        outside_categories = data(c.get(public_path, headers=foreign))["categories"]
        assert custom not in outside_categories and chinese not in outside_categories


def test_thumbnail_miss_is_pinned_to_requested_version(isolated, monkeypatch):
    api, store = isolated
    from workshop_api.auth import identity
    from workshop_api.routes import catalog

    key = "2027/test/thumbnail"
    old = dict(id="fixture", source="upload", name="Old", version=1)
    new = {**old, "version": 2, "name": "New", "objectId": "fixture-v2"}
    with store.project(key, 0) as state:
        state["assets"].append(old)
        store.put(api.path(key, old) + "model.glb", b"first")
        store.put(api.path(key, new) + "model.glb", b"second")

    def get(path):
        if path.endswith("1-thumb.png"):
            with store.project(key, 1) as state:
                state["assets"] = [new]
        return store.get(path)

    def worker(op, files, **opts):
        assert op == "frame" and list(files.values()) == [b"first"]
        return {"image": base64.b64encode(png()).decode()}

    monkeypatch.setattr(catalog, "get", get)
    monkeypatch.setattr(catalog, "worker", worker)
    monkeypatch.setitem(api.app.dependency_overrides, identity, lambda: (key, "editor"))
    with TestClient(api.app) as c:
        response = c.get("/api/thumb/fixture?v=1")
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "private, no-store"
        data(c.get("/api/thumb/fixture?v=1"), 409)


@pytest.mark.parametrize(
    ("instances", "message"),
    [
        ([{"id": "same"}, {"id": "same"}], "Duplicate instance"),
        (
            [
                {"id": "a", "parentId": "b", "linkId": "mount"},
                {"id": "b", "parentId": "a", "linkId": "mount"},
            ],
            "cycle",
        ),
        ([{"id": "a", "parentId": "missing", "linkId": "mount"}], "not in this scene"),
        ([{"id": "a", "parentId": "b"}], "needs a parent and a link"),
    ],
)
def test_invalid_attachment_graph_is_rejected_before_storage(isolated, instances, message):
    api, _ = isolated
    from workshop_api.auth import identity

    key = "2027/test/graph"
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(api.app.dependency_overrides, identity, lambda: (key, "editor"))
        with TestClient(api.app, headers={"X-Workshop": "1"}) as c:
            response = c.post(
                "/api/drafts/frame",
                json={
                    "revision": 0,
                    "frameSeq": 1,
                    "scene": {
                        "schemaVersion": 1,
                        "instances": [
                            {**node, "assetId": "missing", "assetVersion": 1}
                            for node in instances
                        ],
                    },
                },
            )
            data(response, 422)
            assert message in response.json()["message"]


def test_postgres_schema_initializes_once_and_recovers_after_failure(isolated, monkeypatch):
    _, store = isolated
    monkeypatch.setattr(store, "_PG_SCHEMA_READY", set())
    calls = []
    attempted = 0
    table = False

    @contextmanager
    def connect(dsn, *, autocommit):
        assert dsn == "test-postgres" and autocommit
        nonlocal attempted
        attempted += 1
        yield Connection()

    class Connection:
        def execute(self, sql, params=None):
            nonlocal table
            calls.append(sql)
            if attempted == 1:
                raise OSError("Temporary database unavailability")
            if sql.startswith("SELECT pg_advisory_lock"):
                assert params == (store._PG_ADVISORY_KEY,)
            elif sql == store._SCHEMA:
                table = True
            return self

        def fetchone(self):
            return ("projects" if table else None,)

    with pytest.raises(OSError):
        store.ensure_postgres_schema("test-postgres", connect)
    with ThreadPoolExecutor(8) as pool:
        list(
            pool.map(
                lambda _: store.ensure_postgres_schema("test-postgres", connect), range(16)
            )
        )
    assert attempted == 2
    assert calls.count(store._SCHEMA) == 1
    store.invalidate_postgres_schema("test-postgres")
    store.ensure_postgres_schema("test-postgres", connect)
    assert attempted == 3
    assert calls.count(store._SCHEMA) == 1


def test_streamed_json_body_is_bounded_without_content_length(isolated, monkeypatch):
    api, _ = isolated
    monkeypatch.setattr(api, "MAX_BODY_BYTES", 128)
    from workshop_api.auth import identity

    async def request(chunks):
        import httpx

        async def upload():
            for chunk in chunks:
                yield chunk

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://localhost"
        ) as client:
            return await client.post(
                "/api/edit",
                content=upload(),
                headers={
                    "X-Workshop": "1",
                    "Content-Type": "application/json",
                },
            )

    import asyncio

    monkeypatch.setitem(
        api.app.dependency_overrides, identity, lambda: ("2027/test/limiter", "editor")
    )
    small = asyncio.run(request([b'{"action":"undo",', b'"revision":0}']))
    assert "content-length" not in small.request.headers
    data(small, 409)
    large = asyncio.run(request([b'{"action":', b" " * 80, b" " * 80, b'"undo","revision":0}']))
    assert "content-length" not in large.request.headers
    data(large, 413)
    assert large.headers["cache-control"] == "private, no-store"



def test_stock_admin_multipart_body_is_bounded_without_content_length(isolated, monkeypatch):
    import asyncio

    api, _ = isolated
    from workshop_api import auth

    monkeypatch.setattr(auth, "DEMO", False)
    monkeypatch.setattr(api, "MAX_BODY_BYTES", 256)
    monkeypatch.setenv("GATEWAY_TOKEN", "trusted-test-stock-multipart-token")
    headers = {
        "X-Workshop": "1",
        "X-Gateway-Token": "trusted-test-stock-multipart-token",
        "X-Workshop-Project": "2027/test/admin-body",
        "X-Workshop-Role": "editor",
        "X-Workshop-Library-Admin": "1",
        "Content-Type": "multipart/form-data; boundary=example-boundary",
    }

    async def run():
        async def body():
            yield (
                b"--example-boundary\r\n"
                b'Content-Disposition: form-data; name="file"; filename="ordinary.glb"\r\n'
                b"Content-Type: application/octet-stream\r\n\r\n"
            )
            yield b"x" * 150
            yield b"y" * 150
            yield b"\r\n--example-boundary--\r\n"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://localhost"
        ) as c:
            return await c.post("/api/library-admin/assets", content=body(), headers=headers)

    response = asyncio.run(run())
    assert "content-length" not in response.request.headers
    data(response, 413)
    assert response.headers["cache-control"] == "private, no-store"

@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (httpx.Response(200, text="not JSON"), 502),
        (httpx.Response(200, json=[]), 502),
        (httpx.Response(200, json={"dimensions": "not a vector"}), 502),
        (httpx.Response(422, text="unstructured input rejection"), 422),
        (httpx.Response(503, headers={"Retry-After": "1"}), 503),
        (httpx.Response(500, text="private diagnostics"), 503),
    ],
)
def test_renderer_invalid_responses_keep_public_envelope(isolated, monkeypatch, reply, code):
    api, store = isolated
    from workshop_api import render_client
    from workshop_api.auth import identity

    key = "2027/test/render-envelope"
    monkeypatch.setitem(api.app.dependency_overrides, identity, lambda: (key, "editor"))
    monkeypatch.setattr(render_client.client, "post", lambda *a, **kw: reply)
    with TestClient(api.app, headers={"X-Workshop": "1"}) as c:
        response = c.post(
            "/api/upload",
            data={"name": "fixture", "revision": 0},
            files={"file": ("fixture.glb", b"glTF dummy")},
        )
        data(response, code)
        assert "diagnostics" not in response.text
        if reply.headers.get("Retry-After"):
            assert response.headers["Retry-After"] == "1"
    with store.project(key) as state:
        assert state["revision"] == 0 and not state["assets"]


def test_database_unavailable_has_safe_public_response(isolated, monkeypatch):
    api, store = isolated
    psycopg = pytest.importorskip("psycopg")
    monkeypatch.setattr(store, "DSN", "isolated-test-dsn")
    monkeypatch.setattr(store, "_PG_SCHEMA_READY", set())

    def offline(*a, **kw):
        raise psycopg.OperationalError("Private connection details")

    monkeypatch.setattr(psycopg, "connect", offline)
    with TestClient(api.app) as c:
        result = c.get("/api/state")
        data(result, 503)
        assert "Private" not in result.text


def test_private_object_storage_outage_does_not_publish_asset(isolated, monkeypatch):
    api, store = isolated
    pytest.importorskip("minio")
    from urllib3.exceptions import HTTPError

    from workshop_api import assets

    class Offline:
        def put_object(self, *a, **kw):
            raise HTTPError("Private storage network details")

        def remove_object(self, *a, **kw):
            raise HTTPError("Private storage network details")

    monkeypatch.setattr(store, "objects", Offline())
    monkeypatch.setattr(assets, "worker", lambda *a, **kw: {"dimensions": [10] * 3})
    with TestClient(api.app, headers={"X-Workshop": "1"}) as c:
        result = c.post(
            "/api/upload",
            data={"name": "sample", "revision": 0},
            files={"file": ("sample.glb", b"glTF sample")},
        )
        data(result, 503)
        assert "Private" not in result.text
        assert data(c.get("/api/state"))["assets"] == []


def test_canonical_job_detail_matches_listing_and_project_visibility(isolated, monkeypatch):
    api, store = isolated
    from workshop_api.auth import identity

    project = "2027/test/task-lookup"
    current = [project, "editor"]
    monkeypatch.setitem(api.app.dependency_overrides, identity, lambda: tuple(current))
    with store.project(project, 0) as state:
        state["jobs"] = {
            "saved-job": {
                "name": "Generated tool",
                "status": "succeeded",
                "kind": "text",
                "asset": "asset-one",
                "remote": "private-provider-id",
            }
        }
        state["assets"].append({"id": "asset-one", "name": "Renamed", "version": 2})
    with TestClient(api.app) as client:
        path = "/api/jobs/saved-job"
        listing = data(client.get("/api/tasks"))
        detail = data(client.get(path))
        assert detail == {**listing["items"][0], "revision": listing["revision"]}
        assert detail["status"] == "saved" and detail["previewAssetVersion"] == 2
        assert "remote" not in detail
        with store.project(project, 1) as state:
            state["assets"][0]["deleted"] = True
        hidden = data(client.get(path))
        assert hidden["status"] == "saved" and hidden["revision"] == 2
        assert {"previewAssetId", "previewAssetVersion", "modelName"}.isdisjoint(hidden)
        data(client.get("/api/jobs/missing"), 404)
        current[0] = "2027/test/another-project"
        data(client.get(path), 404)
        current[:] = [project, "judge"]
        assert client.get(path).status_code == 401


def test_catalog_vendor_facets_reference_lifecycle(isolated, monkeypatch):
    api, store = isolated
    from workshop_api import auth
    from workshop_api.library_taxonomy import create_option
    from workshop_api.routes import library_taxonomy

    key, other = "2027/test/refs", "2027/test/other-refs"
    token = "trusted-library-reference-test-token"
    monkeypatch.setattr(auth, "DEMO", False)
    monkeypatch.setenv("GATEWAY_TOKEN", token)
    editor = {
        "X-Workshop": "1", "X-Gateway-Token": token,
        "X-Workshop-Project": key, "X-Workshop-Role": "editor",
    }
    admin = {**editor, "X-Workshop-Library-Admin": "1"}
    with store.project(key, 0) as state:
        for name in ("Alpha", "Beta", "Hidden"):
            create_option(state, "vendor", name)
        for ident, source, vendor, category, deleted in (
            ("a", "library", "alpha", "arm", False),
            ("b", "library", "beta", "gripper", False),
            ("c", "library", "hidden", "arm", True),
        ):
            state["assets"].append(dict(id=ident, name=f"Fixture {vendor}", source=source,
                                        vendor=vendor, category=category, version=1, deleted=deleted))
    monkeypatch.setattr(library_taxonomy, "asset", lambda *a, **kw: {
        "id": "new-model", "name": a[2], "source": "library", "version": 1
    })
    with TestClient(api.app) as c:
        catalog = "/api/catalog?scope=library"
        filtered = data(c.get(catalog + "&category=arm&vendor=beta&page=9", headers=editor))
        assert not filtered["items"] and [v["id"] for v in filtered["vendorFacets"]] == ["alpha"]
        searched = data(c.get(catalog + "&query=beta", headers=editor))
        assert [v["id"] for v in searched["vendorFacets"]] == ["beta"]
        everything = data(c.get(catalog, headers=editor))
        assert [v["id"] for v in everything["vendorFacets"]] == ["alpha", "beta"]
        assert "referenceUrl" not in data(c.get("/api/catalog/a", headers=editor))
        ref = "/api/library-admin/assets/a/reference"
        url = "https://example.invalid/product"
        body = {"referenceUrl": url, "expectedRevision": 1}
        data(c.post(ref, json=body, headers=editor), 403)
        data(c.post(ref, json=body, headers={**admin, "X-Workshop-Project": other}), 404)
        data(c.post(ref, json={**body, "referenceUrl": "/relative"}, headers=admin), 422)
        assert data(c.post(ref, json=body, headers=admin)) == {
            "id": "a", "referenceUrl": url, "revision": 2
        }
        model = data(c.get("/api/catalog/a", headers=editor))
        assert model["referenceUrl"] == url and model["version"] == 1
        stock = data(c.get(catalog + "&category=arm", headers=editor))["items"]
        assert stock[0]["referenceUrl"] == url
        data(c.post(ref, json=body, headers=admin), 409)
        assert data(c.post(ref, json={"referenceUrl": None, "expectedRevision": 2},
                           headers=admin))["revision"] == 3
        assert "referenceUrl" not in data(c.get("/api/catalog/a", headers=editor))
        upload = "/api/library-admin/assets"
        form = {"name": "New Fixture", "vendorId": "alpha", "category": "arm",
                "requestId": "with-reference", "revision": 3}
        files = {"file": ("fixture.glb", b"glTF dummy")}
        data(c.post(upload, data={**form, "referenceUrl": "ftp://example.invalid/file"},
                    files=files, headers=admin), 422)
        data(c.post(upload, data={**form, "referenceUrl": url}, files=files, headers=admin))
        assert data(c.get("/api/catalog/new-model", headers=editor))["referenceUrl"] == url
        data(c.post(upload, data=form, files=files, headers=admin), 409)


def test_page_sizes_filter_counts_and_page_boundaries(isolated, monkeypatch):
    api, store = isolated
    from workshop_api.auth import identity

    key = "2027/test/page-size"
    monkeypatch.setitem(api.app.dependency_overrides, identity, lambda: (key, "editor"))
    with store.project(key, 0) as state:
        for n in range(42):
            name = "Match" if n < 39 else "Excluded"
            state["assets"].append(dict(id=str(n), name=f"{name} {n}", source="library",
                                        vendor="alpha", category="arm", version=1))
            state.setdefault("jobs", {})[str(n)] = dict(name=f"{name} {n}", status="pending",
                                                       kind="text", stage="queued")
    with TestClient(api.app) as client:
        for route in ("/api/catalog?scope=library&query=match", "/api/tasks?query=match"):
            default = data(client.get(route))
            assert default["pageSize"] == 9 and len(default["items"]) == 9
            for size, page, expected in [(18, 2, 18), (18, 3, 3), (36, 1, 36),
                                         (36, 2, 3), (36, 3, 0)]:
                result = data(client.get(route + f"&pageSize={size}&page={page}"))
                assert len(result["items"]) == expected and result["pageSize"] == size
                assert result["total"] == 39 and result["revision"] == default["revision"]
                for field in ("counts", "vendorFacets"):
                    assert result.get(field) == default.get(field)
            data(client.get(route + "&pageSize=99"), 422)
