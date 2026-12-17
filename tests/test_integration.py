"""Run against a local worker with a disposable database, never a shared bucket."""

import os

import pytest
from conftest import assert_result

from workshop_api.auth import identity


@pytest.fixture
def client(tmp_path, monkeypatch):
    if os.getenv("DATABASE_URL") or os.getenv("MINIO_ENDPOINT"):
        pytest.fail("Use isolated test storage")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    from workshop_api import main as api
    from workshop_api import store

    monkeypatch.setattr(store, "ROOT", tmp_path)
    from fastapi.testclient import TestClient

    with TestClient(api.app, headers={"X-Workshop": "1"}) as c:
        yield c
    api.app.dependency_overrides.clear()


def edit(c, action, expected=200, **kwargs):
    revision = c.get("/api/state").json()["data"]["revision"]
    r = c.post("/api/edit", json={"action": action, "revision": revision, **kwargs})
    assert_result(r, expected)
    return r.json()["data"]


def test_editor(client, tmp_path):
    c = client
    edit(c, "demo")
    state = c.get("/api/state").json()["data"]
    cabinet, arm = state["assets"]
    first, second = state["nodes"]
    edit(c, "resize", 403, id=arm["id"], dimensions=[10, 10, 10])
    edit(c, "rename", 409, id=arm["id"], name="  chamber a ")
    edit(c, "resize", id=cabinet["id"], dimensions=[800, 800, 600])
    assert c.post("/api/frame", json={"revision": 1}).json()["code"] == 409
    assert c.get("/api/state").json()["data"]["assets"][0]["dimensions"] == pytest.approx(
        [800, 800, 600], abs=0.01
    )
    edit(c, "pose", id=second["id"], position=[900, 0, 50], rotation=[0, 45, 0])
    edit(c, "undo")
    assert c.get("/api/state").json()["data"]["nodes"][1] == second
    edit(c, "redo")
    edit(c, "submit", name="station")
    s = c.get("/api/state").json()["data"]
    assert s["nodes"][1]["position"] == [900, 0, 50]
    assert s["assets"][-1]["locked"]
    assert (
        len(list(tmp_path.rglob("model.glb"))) == 4
    )  # Includes pinned pre-calibration version
    for v in ["front", "iso", "left", "right", "top", "back"]:
        r = c.get("/api/preview/" + s["assets"][-1]["id"] + "/" + v)
        assert r.content.startswith(b"\x89PNG") and "no-store" in r.headers["cache-control"]
    assert "digest" not in str(s) and "snapshot" not in str(s)
    assert c.get("/api/assets/" + arm["id"] + "/model.glb").status_code == 404


def test_permissions(client):
    from workshop_api import main as api

    edit(client, "demo")
    a = client.get("/api/state").json()["data"]["assets"][0]
    api.app.dependency_overrides[identity] = lambda: ("2027/demo/local", "judge")
    assert client.get("/api/state").json()["data"]["assets"] == []
    assert client.get("/api/preview/" + a["id"] + "/iso").json()["code"] == 404
    assert client.post("/api/frame", json={"revision": 1}).status_code == 401
    api.app.dependency_overrides[identity] = lambda: (
        "2027/another/local",
        "editor",
    )
    edit(client, "add", 404, id=a["id"])


def test_upload_and_measure(client):
    import base64

    from workshop_api import main as api

    c = client
    for name, data, code in [
        ("wrong.jpg", b"bad", 415),
        ("bad.glb", b"bad", 422),
        ("block.glb", api.worker("demo", name="block"), 200),
    ]:
        r = c.post(
            "/api/upload",
            files={"file": (name, data)},
            data={"name": "Test", "revision": 0},
        )
        assert_result(r, code)
    edit(c, "add", id=r.json()["data"]["id"])
    opts = dict(revision=2, view="front", center=[0, 250, 0], span=1000)

    def frame(points):
        return c.post("/api/frame", json={**opts, "points": points})

    assert frame([[0.01, 0.01]]).json()["code"] == 422
    assert frame([[2, 1]]).json()["code"] == 422
    f = frame([[0.5, 0.5]]).json()["data"]
    assert f["selected"] and all(
        base64.b64decode(f[k]).startswith(b"\x89PNG") for k in ("image", "background", "layer")
    )
    assert frame([[0.43, 0.5], [0.57, 0.5]]).json()["data"] == {
        "distance": 200.0,
        "calibrated": False,
    }
    assert c.post("/api/edit", json={"revision": 1, "action": "undo"}).json()["code"] == 409


def test_preview_only_rotates_one_instance(client):
    edit(client, "demo")
    before = client.get("/api/state").json()["data"]
    robot = before["nodes"][1]
    options = dict(revision=before["revision"], view="front", span=2800, center=[0, 600, 0])
    endpoint = "/api/frame"
    assert (
        client.post(endpoint, json={**options, "previewRotation": [0, 30, 0]}).json()["code"]
        == 422
    )
    preview = client.post(
        endpoint,
        json={**options, "selected": robot["id"], "previewRotation": [0, 30, 0]},
    ).json()["data"]
    assert "layer" not in preview
    assert client.get("/api/state").json()["data"] == before
    original = client.post(endpoint, json=options).json()["data"]
    assert preview["image"] != original["image"]
    edit(client, "pose", id=robot["id"], position=robot["position"], rotation=[0, 30, 0])
    after = client.get("/api/state").json()["data"]
    assert after["nodes"][0] == before["nodes"][0]
    assert after["assets"] == before["assets"]
    assert after["nodes"][1]["position"] == robot["position"]
    saved = client.post(endpoint, json={**options, "revision": after["revision"]}).json()[
        "data"
    ]
    assert saved["image"] == preview["image"]


def test_urdf_upload(client, tmp_path):
    import io
    import zipfile

    xml = b'<robot name="arm"><link name="base"><visual><geometry><box size=".2 .3 .4"/></geometry></visual></link></robot>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("arm.urdf", xml)
    for filename, data, expected in [
        ("bad.urdf", b"<robot/>", 422),
        ("wrong.zip", xml, 422),
        ("arm.urdf", xml, 200),
        ("copy.zip", buf.getvalue(), 200),
    ]:
        rev = client.get("/api/state").json()["data"]["revision"]
        response = client.post(
            "/api/upload",
            files={"file": (filename, data)},
            data={"name": filename, "revision": rev},
        )
        assert_result(response, expected)
    assets = client.get("/api/state").json()["data"]["assets"]
    assert len(assets) == 2
    for asset in assets:
        assert asset["dimensions"] == pytest.approx([200, 400, 300])
        assert "sourceFile" not in asset
        edit(client, "add", id=asset["id"])
    edit(client, "resize", 422, id=assets[0]["id"], dimensions=[400, 400, 300])
    edit(client, "resize", id=assets[0]["id"], dimensions=[400, 800, 600])
    assert next(tmp_path.rglob("source.urdf")).read_bytes() == xml
    assert next(tmp_path.rglob("source.zip")).read_bytes() == buf.getvalue()
    edit(client, "submit", name="Combined")


def test_interaction_proxy(client, tmp_path, monkeypatch):
    import io
    import zipfile

    from workshop_api import main as api

    # A shallow curved grid with shared vertices, no Render dependencies in API tests.
    n = 65
    rows = [f"v {x / n} {y / n} {(x / n) ** 2 / 10}" for y in range(n) for x in range(n)]
    rows += [f"f {i} {i + 1} {i + n + 1} {i + n}" for i in range(1, n * (n - 1)) if i % n]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("grid.obj", "\n".join(rows))
        archive.writestr(
            "arm.urdf",
            '<robot name="arm"><link name="base"><visual>'
            '<geometry><mesh filename="grid.obj"/></geometry></visual></link></robot>',
        )
    r = client.post(
        "/api/upload",
        files={"file": ("arm.zip", buf.getvalue())},
        data={"name": "Grid", "revision": 0},
    )
    assert r.status_code == 200, r.text
    asset_id = r.json()["data"]["id"]
    edit(client, "add", id=asset_id)
    source = next(tmp_path.rglob("model.glb")).read_bytes()
    proxy = next(tmp_path.rglob("interaction.glb"))
    assert proxy.stat().st_size < len(source)
    seen = []
    from workshop_api.assets import find
    from workshop_api.routes import legacy

    original = legacy.worker

    def trace(op, files=None, **opts):
        if op in ("frame", "export"):
            seen.append(files[asset_id])
        return original(op, files, **opts)

    monkeypatch.setattr(legacy, "worker", trace)

    def frame(**opts):
        return client.post("/api/frame", json={"revision": 2, **opts})

    assert_result(frame(interactive=True), 200)
    assert seen[-1] == proxy.read_bytes()
    assert_result(frame(), 200)
    assert seen[-1] == source
    for points in [[[0.5, 0.5]], [[0.5, 0.5], [0.6, 0.5]]]:
        frame(interactive=True, points=points)
        assert seen[-1] == source
    proxy.write_bytes(b"broken")
    assert_result(frame(interactive=True), 200)
    assert seen[-1] == source
    edit(client, "submit", name="Snapshot")
    assert seen[-1] == source
    with api.project("2027/demo/local") as s:
        dims = find(s["assets"], asset_id)["dimensions"]
    edit(client, "resize", id=asset_id, dimensions=[size * 2 for size in dims])
    assert proxy.read_bytes() == b"broken"
    with api.project("2027/demo/local") as s:
        current = find(s["assets"], asset_id)
        new_proxy = tmp_path / api.path("2027/demo/local", current) / "interaction.glb"
    assert new_proxy.read_bytes().startswith(b"glTF")


def test_working_copy_and_snapshot(client):
    edit(client, "demo")
    assets = client.get("/api/catalog?scope=single").json()["data"]
    assets["items"] += client.get("/api/catalog?scope=library").json()["data"]["items"]
    assert len(assets["items"]) == 2
    machine = next(a for a in assets["items"] if not a["locked"])
    assert client.get("/api/thumb/" + machine["id"] + "?v=1").content.startswith(b"\x89PNG")
    single = client.get("/api/drafts/" + machine["id"]).json()["data"]["scene"]
    n = single["instances"][0]
    n["dimensionsMm"] = [150, 80, 60]
    scene = dict(
        schemaVersion=1,
        instances=[n, dict(n, id="copy", dimensionsMm=None, positionMm=[300, 0, 0])],
    )
    body = dict(revision=1, scene=scene, frameSeq=7, view="bottom")
    frame = client.post("/api/drafts/frame", json=body)
    assert frame.status_code == 200 and frame.json()["data"]["frameSeq"] == 7
    assert client.get("/api/state").json()["data"]["revision"] == 1
    locked = next(a for a in assets["items"] if a["locked"])
    bad = dict(schemaVersion=1, instances=[dict(n, assetId=locked["id"])])
    assert client.post("/api/drafts/frame", json=dict(body, scene=bad)).json()["code"] == 403
    save = dict(
        expectedRevision=1, requestId="create", kind="assembly", name="Cell", scene=scene
    )
    result = client.post("/api/drafts/save", json=save)
    assert result.status_code == 200
    assert client.post("/api/drafts/save", json=save).json()["data"] == result.json()["data"]
    assert (
        client.post("/api/drafts/save", json=dict(save, requestId="stale")).json()["code"]
        == 409
    )
    id = result.json()["data"]["id"]
    calibrated = dict(
        save,
        expectedRevision=2,
        requestId="resize",
        kind="single",
        id=machine["id"],
        scene=single,
    )
    assert_result(client.post("/api/drafts/save", json=calibrated), 200)
    reopened = client.get("/api/drafts/" + id).json()["data"]
    assert reopened["sources"][0]["version"] == 1
    assert reopened["scene"] == scene
    assert (
        client.post("/api/drafts/frame", json=dict(body, revision=3)).json()["data"]["image"]
        == frame.json()["data"]["image"]
    )
    publish = dict(
        save, expectedRevision=3, requestId="pub", kind="publish", name="Final", id=id
    )
    published = client.post("/api/drafts/save", json=publish).json()["data"]["id"]
    image = client.get("/api/preview/" + published + "/iso").content
    n["positionMm"] = [800, 0, 0]
    update = dict(save, expectedRevision=4, requestId="overwrite", id=id)
    assert client.post("/api/drafts/save", json=update).json()["data"]["id"] == id
    assert client.get("/api/preview/" + published + "/iso").content == image
    from workshop_api import main as api

    api.app.dependency_overrides[identity] = lambda: ("2027/demo/local", "judge")
    assert [
        a["id"] for a in client.get("/api/catalog?scope=published").json()["data"]["items"]
    ] == [published]
    assert client.get("/api/thumb/" + id + "?v=2").json()["code"] == 404
    assert client.get("/api/preview/" + id + "/iso").json()["code"] == 404
    assert client.get("/api/preview/" + published + "/iso").content == image
    assert client.post("/api/drafts/save", json=save).status_code == 401


def test_catalog_pages_and_rollback(client, tmp_path):
    from workshop_api import main as api
    from workshop_api import store

    key = "2027/demo/local"
    for rev, count in enumerate((0, 9, 10, 18, 19)):
        with store.project(key, rev) as s:
            s["assets"] = [
                dict(id=str(i), name="arm" + str(i), source="library") for i in range(count)
            ]
        ids = []
        for page in range(1, 5):
            result = client.get(f"/api/catalog?scope=all&page={page}").json()["data"]
            assert result["total"] == count and len(result["items"]) <= 9
            ids.extend(n["id"] for n in result["items"])
        assert ids == [str(i) for i in reversed(range(count))]
    assert client.get("/api/catalog?scope=all&query=ARM18").json()["data"]["total"] == 1
    with pytest.raises(RuntimeError):
        with store.project(key, 5):
            store.put("candidate.glb", b"temporary")
            raise RuntimeError("failed validation")
    assert not (tmp_path / "candidate.glb").exists()
    api.app.dependency_overrides[identity] = lambda: (key, "judge")
    assert client.get("/api/catalog?scope=all").status_code == 401
    assert client.get("/api/drafts/0").status_code == 401


def test_transport_and_business_failures(client):
    assert_result(client.get("/api/state"), 200)
    missing = client.get("/api/drafts/missing")
    assert_result(missing, 404)
    assert missing.json()["message"] == "Object not found in this project."
    assert_result(client.post("/api/edit", json={}), 422)
    assert_result(client.post("/api/edit", json={"action": "undo", "revision": 8}), 409)
    unknown = client.get("/api/no-such-route")
    assert unknown.status_code == 404 and unknown.json()["code"] == 404
    denied = client.post("/api/edit", headers={"X-Workshop": "0"}, json={})
    assert denied.status_code == 401 and denied.json()["code"] == 401
    missing_mesh = b'<robot name="tool"><link name="base"><visual><geometry><mesh filename="part.stl"/></geometry></visual></link></robot>'
    response = client.post(
        "/api/upload",
        files={"file": ("tool.urdf", missing_mesh)},
        data={"name": "Tool", "revision": 0},
    )
    assert_result(response, 422)
    assert "ZIP" in response.json()["message"]


def test_upstream_failure_is_a_business_result(client, monkeypatch):
    import httpx

    def offline(*args, **kwargs):
        raise httpx.ConnectError("offline")

    from workshop_api.render_client import client as render_client

    monkeypatch.setattr(render_client, "post", offline)
    response = client.post("/api/edit", json={"revision": 0, "action": "demo"})
    assert_result(response, 503)
    assert response.json()["message"] == "The rendering service is temporarily unavailable."
    assert client.get("/api/state").json()["data"]["revision"] == 0


def test_native_joint_preset_roundtrip_without_touching_geometry(client, tmp_path):
    from workshop_api import main as api
    from workshop_api.assets import find

    source = b"""<robot name="fixture">
      <link name="base"><visual><geometry><box size=".3 .2 .1"/></geometry></visual></link>
      <link name="tool"><visual><origin xyz=".2 0 0"/><geometry><box size=".4 .1 .1"/></geometry></visual></link>
      <joint name="pivot" type="revolute"><parent link="base"/><child link="tool"/>
        <origin xyz=".15 0 0"/><axis xyz="0 0 1"/><limit lower="-1.4" upper="1.4" effort="1" velocity="1"/>
      </joint>
    </robot>"""
    upload = client.post(
        "/api/upload",
        data={"name": "Fixture", "revision": 0},
        files={"file": ("fixture.urdf", source)},
    )
    assert_result(upload, 200)
    ident = upload.json()["data"]["id"]

    def draft(id=ident):
        return client.get("/api/drafts/" + id).json()["data"]

    baseline = draft()
    before_image = client.get(f"/api/preview/{ident}/top").content
    with api.project("2027/demo/local") as state:
        initial = find(state["assets"], ident)
        obj_prefix = api.path("2027/demo/local", initial)
        original_glb = (tmp_path / obj_prefix / "model.glb").read_bytes()
    assembly = client.post(
        "/api/drafts/save",
        json={
            "kind": "assembly",
            "name": "Historical",
            "expectedRevision": 1,
            "requestId": "baseline-assembly",
            "scene": baseline["scene"],
        },
    )
    assert_result(assembly, 200)
    work = draft()
    preset = {"pivot": 1.1}
    work["scene"]["instances"][0]["joints"] = preset
    save = {
        "kind": "single",
        "id": ident,
        "expectedRevision": work["revision"],
        "requestId": "preset",
        "scene": work["scene"],
    }
    bad = {
        **save,
        "scene": {
            **save["scene"],
            "instances": [
                {**save["scene"]["instances"][0], "joints": {"pivot": 2.0}},
            ],
        },
    }
    assert_result(client.post("/api/drafts/save", json=bad), 422)
    result = client.post("/api/drafts/save", json=save)
    assert_result(result, 200)
    assert client.post("/api/drafts/save", json=save).json() == result.json()
    assert_result(client.post("/api/drafts/save", json={**save, "requestId": "stale"}), 409)
    reread = draft()
    assert reread["scene"]["instances"][0]["joints"] == preset
    assert reread["asset"]["version"] == 2
    assert reread["asset"]["dimensions"] == baseline["asset"]["dimensions"]
    assert reread["asset"]["calibrated"] == baseline["asset"]["calibrated"]
    assert draft(assembly.json()["data"]["id"])["scene"]["instances"][0]["joints"] == {}
    assert client.get(f"/api/preview/{ident}/top").content != before_image
    assert (tmp_path / obj_prefix / "model.glb").read_bytes() == original_glb
    assert (tmp_path / obj_prefix / "source.urdf").read_bytes() == source
    assert len(list(tmp_path.rglob("source.urdf"))) == 1

    glb = api.worker("demo", name="block")
    upload = client.post(
        "/api/upload",
        data={"name": "Static", "revision": reread["revision"]},
        files={"file": ("static.glb", glb)},
    )
    assert_result(upload, 200)
    static_id = upload.json()["data"]["id"]
    static = draft(static_id)
    static["scene"]["instances"][0]["joints"] = preset
    assert_result(
        client.post(
            "/api/drafts/save",
            json={
                "kind": "single",
                "id": static_id,
                "expectedRevision": static["revision"],
                "requestId": "static-preset",
                "scene": static["scene"],
            },
        ),
        422,
    )
