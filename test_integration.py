"""Run against a local worker with a disposable database, never a shared bucket."""

import os

import pytest


@pytest.fixture
def client(tmp_path, monkeypatch):
    if os.getenv("DATABASE_URL") or os.getenv("MINIO_ENDPOINT"):
        pytest.fail("Use isolated test storage")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    import api
    import store

    monkeypatch.setattr(store, "ROOT", tmp_path)
    from fastapi.testclient import TestClient

    with TestClient(api.app, headers={"X-Workshop": "1"}) as c:
        yield c
    api.app.dependency_overrides.clear()


def edit(c, action, expected=200, **kwargs):
    revision = c.get("/api/state").json()["revision"]
    r = c.post("/api/edit", json={"action": action, "revision": revision, **kwargs})
    assert r.status_code == expected, r.text[:130]
    return r.json()


def test_editor(client, tmp_path):
    c = client
    edit(c, "demo")
    state = c.get("/api/state").json()
    cabinet, arm = state["assets"]
    first, second = state["nodes"]
    edit(c, "resize", 403, id=arm["id"], dimensions=[10, 10, 10])
    edit(c, "rename", 409, id=arm["id"], name="  chamber a ")
    edit(c, "resize", id=cabinet["id"], dimensions=[800, 800, 600])
    assert c.post("/api/frame", json={"revision": 1}).status_code == 409
    assert c.get("/api/state").json()["assets"][0]["dimensions"] == pytest.approx(
        [800, 800, 600], abs=0.01
    )
    edit(c, "pose", id=second["id"], position=[900, 0, 50], rotation=[0, 45, 0])
    edit(c, "undo")
    assert c.get("/api/state").json()["nodes"][1] == second
    edit(c, "redo")
    edit(c, "submit", name="station")
    s = c.get("/api/state").json()
    assert s["nodes"][1]["position"] == [900, 0, 50]
    assert s["assets"][-1]["locked"]
    assert len(list(tmp_path.rglob("model.glb"))) == 3
    for v in ["front", "iso", "left", "right", "top", "back"]:
        r = c.get("/api/preview/" + s["assets"][-1]["id"] + "/" + v)
        assert r.content.startswith(b"\x89PNG") and "no-store" in r.headers["cache-control"]
    assert "digest" not in str(s) and "snapshot" not in str(s)
    assert c.get("/api/assets/" + arm["id"] + "/model.glb").status_code == 404


def test_permissions(client):
    import api

    edit(client, "demo")
    a = client.get("/api/state").json()["assets"][0]
    api.app.dependency_overrides[api.identity] = lambda: ("2027/demo/local", "judge")
    assert client.get("/api/state").json()["assets"] == []
    assert client.get("/api/preview/" + a["id"] + "/iso").status_code == 404
    assert client.post("/api/frame", json={"revision": 1}).status_code == 403
    api.app.dependency_overrides[api.identity] = lambda: (
        "2027/another/local",
        "editor",
    )
    edit(client, "add", 404, id=a["id"])


def test_upload_and_measure(client):
    import base64

    import api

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
        assert r.status_code == code
    edit(c, "add", id=r.json()["id"])
    opts = dict(revision=2, view="front", center=[0, 250, 0], span=1000)

    def frame(points):
        return c.post("/api/frame", json={**opts, "points": points})

    assert frame([[0.01, 0.01]]).status_code == 422
    assert frame([[2, 1]]).status_code == 422
    f = frame([[0.5, 0.5]]).json()
    assert f["selected"] and all(
        base64.b64decode(f[k]).startswith(b"\x89PNG") for k in ("image", "background", "layer")
    )
    assert frame([[0.43, 0.5], [0.57, 0.5]]).json() == {
        "distance": 200.0,
        "calibrated": False,
    }
    assert c.post("/api/edit", json={"revision": 1, "action": "undo"}).status_code == 409


def test_preview_only_rotates_one_instance(client):
    edit(client, "demo")
    before = client.get("/api/state").json()
    robot = before["nodes"][1]
    options = dict(revision=before["revision"], view="front", span=2800, center=[0, 600, 0])
    endpoint = "/api/frame"
    assert (
        client.post(endpoint, json={**options, "previewRotation": [0, 30, 0]}).status_code
        == 422
    )
    preview = client.post(
        endpoint,
        json={**options, "selected": robot["id"], "previewRotation": [0, 30, 0]},
    ).json()
    assert "layer" not in preview
    assert client.get("/api/state").json() == before
    original = client.post(endpoint, json=options).json()
    assert preview["image"] != original["image"]
    edit(client, "pose", id=robot["id"], position=robot["position"], rotation=[0, 30, 0])
    after = client.get("/api/state").json()
    assert after["nodes"][0] == before["nodes"][0]
    assert after["assets"] == before["assets"]
    assert after["nodes"][1]["position"] == robot["position"]
    saved = client.post(endpoint, json={**options, "revision": after["revision"]}).json()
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
        rev = client.get("/api/state").json()["revision"]
        response = client.post(
            "/api/upload",
            files={"file": (filename, data)},
            data={"name": filename, "revision": rev},
        )
        assert response.status_code == expected, response.text
    assets = client.get("/api/state").json()["assets"]
    assert len(assets) == 2
    for asset in assets:
        assert asset["dimensions"] == pytest.approx([200, 400, 300])
        assert "sourceFile" not in asset
        edit(client, "add", id=asset["id"])
    edit(client, "resize", id=assets[0]["id"], dimensions=[400, 400, 300])
    assert next(tmp_path.rglob("source.urdf")).read_bytes() == xml
    assert next(tmp_path.rglob("source.zip")).read_bytes() == buf.getvalue()
    edit(client, "submit", name="Combined")
