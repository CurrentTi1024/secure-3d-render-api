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



def test_six_private_versioned_model_previews(client):
    edit(client, "demo")
    state = client.get("/api/state").json()["data"]
    single = state["assets"][0]["id"]
    edit(client, "submit", name="assembly-sample")
    assembly = client.get("/api/state").json()["data"]["assets"][-1]["id"]
    views = ("front", "back", "left", "right", "top", "bottom")
    for model in single, assembly:
        images = []
        for view in views:
            url = f"/api/preview/{model}/{view}?v=1"
            response = client.get(url)
            assert response.headers["content-type"] == "image/png"
            assert "no-store" in response.headers["cache-control"]
            assert response.content.startswith(b"\x89PNG\r\n\x1a\n")
            images.append(response.content)
        assert len(set(images)) > 1
        assert_result(client.get(f"/api/preview/{model}/front?v=2"), 409)
        assert_result(client.get(f"/api/preview/{model}/front?v=0"), 422)

    from workshop_api import main as api

    api.app.dependency_overrides[identity] = lambda: ("2027/another/local", "editor")
    for model in single, assembly:
        assert_result(client.get(f"/api/preview/{model}/front?v=1"), 404)


def test_import_name_is_separate_from_supported_archive_extension(client):
    from workshop_api import main as api

    for filename, error in [("archive.7z", "Unreadable 7z"), ("archive.zip", "extension")]:
        response = client.post(
            "/api/upload",
            files={"file": (filename, bytes.fromhex("37 7a bc af 27 1c") + b"archive")},
            data={"name": "My model", "revision": 0},
        )
        assert_result(response, 422)
        assert error in response.json()["message"]

    response = client.post(
        "/api/upload",
        files={"file": ("source.glb", api.worker("demo", name="block"))},
        data={"name": "  single-User defined.URDF.ZIP  ", "revision": 0},
    )
    assert_result(response, 200)
    ident = response.json()["data"]["id"]
    model = client.get(f"/api/catalog/{ident}").json()["data"]
    assert model["name"] == "single-User defined"


def test_upload_kind_names_and_legacy_compatibility(client):
    from workshop_api import main as api

    glb = api.worker("demo", name="block")
    for rev, extra, name in [
        (0, {}, "Original"),
        (1, {"kind": "single"}, "SINGLE-Original"),
        (2, {"kind": "assembly"}, "ASSEMBLY-Original"),
    ]:
        result = client.post(
            "/api/upload",
            files={"file": ("block.glb", glb)},
            data={"name": "Original.glb", "revision": rev, **extra},
        )
        assert_result(result, 200)
        receipt = result.json()["data"]
        assert receipt["revision"] == rev + 1
        asset = client.get("/api/catalog/" + receipt["id"]).json()["data"]
        assert asset["name"] == name
        assert asset["editable"] is (extra.get("kind") == "assembly")
    result = client.post(
        "/api/upload",
        files={"file": ("block.glb", glb)},
        data={"name": "single-Original", "revision": 3, "kind": "assembly"},
    )
    assert_result(result, 409)


def import_rig():
    return (
        b'<robot name="arm"><link name="base"><visual><geometry>'
        b'<box size=".1 .1 .1"/></geometry></visual></link>'
        b'<link name="tip"><visual><origin xyz=".12 0 0"/><geometry>'
        b'<box size=".2 .03 .03"/></geometry></visual></link>'
        b'<joint name="wrist" type="revolute"><parent link="base"/><child link="tip"/>'
        b'<axis xyz="0 0 1"/><limit lower="-1.5" upper="1.5"/></joint></robot>'
    )


@pytest.mark.parametrize("as_zip", [False, True])
def test_imported_assembly_pins_hidden_native_source(client, tmp_path, as_zip):
    import io
    import zipfile

    data = import_rig()
    if as_zip:
        handle = io.BytesIO()
        with zipfile.ZipFile(handle, "w") as archive:
            archive.writestr("robots/native.urdf", data)
        data = handle.getvalue()
    ext = "zip" if as_zip else "urdf"
    result = client.post(
        "/api/upload",
        files={"file": (f"robot.{ext}", data)},
        data={"name": "assembly-Native", "revision": 0, "kind": "assembly"},
    )
    assert_result(result, 200)
    ident = result.json()["data"]["id"]
    for scope, total in [("single", 0), ("assembly", 1), ("all", 1), ("published", 0)]:
        assert client.get(f"/api/catalog?scope={scope}").json()["data"]["total"] == total
    assert len(client.get("/api/state").json()["data"]["assets"]) == 1
    draft = client.get(f"/api/drafts/{ident}").json()["data"]
    scene = draft["scene"]
    (instance,) = scene["instances"]
    (source,) = draft["sources"]
    component = source["id"]
    assert component != ident
    assert instance["assetId"] == component and instance["assetVersion"] == 1
    assert not instance["parentId"] and not instance["linkId"]
    assert [joint["name"] for joint in source["controls"]] == ["wrist"]
    assert "sourceFile" not in source
    assert next(tmp_path.rglob(f"source.{ext}")).read_bytes() == data
    for endpoint in [
        f"/api/catalog/{component}",
        f"/api/preview/{component}/front",
        f"/api/thumb/{component}?v=1",
        f"/api/drafts/{component}",
    ]:
        assert_result(client.get(endpoint), 404)
    assert client.get(f"/api/preview/{ident}/front?v=1").headers["content-type"] == "image/png"
    frame = dict(revision=1, scene=scene, frameSeq=1, view="front", draftId=ident)
    first = client.post("/api/drafts/frame", json=frame).json()["data"]["image"]
    instance["joints"]["wrist"] = 1
    second = client.post("/api/drafts/frame", json=frame).json()["data"]["image"]
    assert first != second
    body = dict(
        expectedRevision=1, kind="assembly", requestId="native-pose", id=ident, scene=scene
    )
    saved = client.post("/api/drafts/save", json=body)
    assert_result(saved, 200)
    assert saved.json()["data"] == {"id": ident, "version": 2, "revision": 2}
    reopened = client.get(f"/api/drafts/{ident}").json()["data"]
    assert reopened["scene"] == scene and reopened["sources"] == [source]


@pytest.mark.parametrize("error", ["worker", "revision"])
def test_assembly_import_rolls_back_all_staged_objects(client, monkeypatch, tmp_path, error):
    from fastapi import HTTPException

    from workshop_api.routes import catalog
    from workshop_api.store import project

    real_worker = catalog.worker

    def fail(op, files=None, **opts):
        if op == "export" and error == "worker":
            raise HTTPException(503, "Fake renderer interruption.")
        result = real_worker(op, files, **opts)
        if op == "export" and error == "revision":
            with project("2027/demo/local", 0):
                pass
        return result

    monkeypatch.setattr(catalog, "worker", fail)
    result = client.post(
        "/api/upload",
        files={"file": ("native.urdf", import_rig())},
        data={"name": "Interrupted", "revision": 0, "kind": "assembly"},
    )
    assert_result(result, 503 if error == "worker" else 409)
    with project("2027/demo/local") as state:
        assert state["assets"] == []
        assert state["revision"] == (1 if error == "revision" else 0)
    assert not list(tmp_path.rglob("*.glb"))
    assert not list(tmp_path.rglob("*.urdf"))


@pytest.mark.parametrize("kind", ["single", "assembly"])
def test_sevenzip_import_preserves_private_native_source(client, tmp_path, kind):
    import io

    py7zr = pytest.importorskip("py7zr")
    obj = b"v 0 0 0\nv .1 0 0\nv 0 .2 0\nv 0 0 .3\nf 1 2 3\nf 1 4 2\nf 1 3 4\nf 3 2 4\n"
    xml = import_rig().replace(
        b'<box size=".1 .1 .1"/>', b'<mesh filename="meshes/body.obj"/>'
    )
    out = io.BytesIO()
    with py7zr.SevenZipFile(out, "w") as archive:
        archive.writestr(xml, "model/native.urdf")
        archive.writestr(obj, "model/meshes/body.obj")
    binary = out.getvalue()
    result = client.post(
        "/api/upload",
        files={"file": ("native.7z", binary)},
        data={"name": "Model.7z", "revision": 0, "kind": kind},
    )
    assert_result(result, 200)
    ident = result.json()["data"]["id"]
    assert next(tmp_path.rglob("source.7z")).read_bytes() == binary
    draft = client.get(f"/api/drafts/{ident}").json()["data"]
    assert draft["asset"]["name"] == f"{kind.upper()}-Model"
    assert draft["sources"][0]["controls"][0]["name"] == "wrist"
    scene = draft["scene"]
    frame = dict(revision=1, scene=scene, frameSeq=1, view="iso", draftId=ident)
    first = client.post("/api/drafts/frame", json=frame).json()["data"]["image"]
    scene["instances"][0]["joints"]["wrist"] = 1
    second = client.post("/api/drafts/frame", json=frame).json()["data"]["image"]
    assert first != second
    assert client.get(f"/api/preview/{ident}/front?v=1").headers["content-type"] == "image/png"


@pytest.mark.parametrize("kind", ["single", "assembly"])
def test_urdf_glb_visual_archive_private_roundtrip(client, tmp_path, kind):
    import base64
    import io
    import zipfile

    from workshop_api import main as api

    visual = api.worker("demo", name="block")
    xml = import_rig().replace(
        b'<box size=".2 .03 .03"/>',
        b'<mesh filename="package://demo_arm/meshes/visual.glb" scale=".2 .2 .2"/>',
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("demo_arm/robot.urdf", xml)
        bundle.writestr("demo_arm/meshes/visual.glb", visual)
    source = archive.getvalue()
    uploaded = client.post(
        "/api/upload",
        files={"file": ("demo_arm.zip", source)},
        data={"name": "Synthetic GLB link", "revision": 0, "kind": kind},
    )
    assert_result(uploaded, 200)
    ident = uploaded.json()["data"]["id"]
    assert next(tmp_path.rglob("source.zip")).read_bytes() == source

    result = client.get(f"/api/drafts/{ident}")
    assert_result(result, 200)
    draft = result.json()["data"]
    part, = draft["sources"]
    assert part["links"] == ["base", "tip"]
    assert [joint["name"] for joint in part["controls"]] == ["wrist"]
    assert "sourceFile" not in str(draft) and "visual.glb" not in str(draft)
    assert client.get(f"/api/assets/{ident}/source.zip").status_code == 404
    preview = client.get(f"/api/preview/{ident}/front?v=1")
    assert preview.headers["content-type"] == "image/png"
    assert preview.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert "no-store" in preview.headers["cache-control"]

    def frame(seq, joint):
        scene = draft["scene"]
        scene["instances"][0]["joints"] = {"wrist": joint}
        shown = client.post(
            "/api/drafts/frame",
            json=dict(revision=1, view="iso", frameSeq=seq, draftId=ident, scene=scene),
        )
        assert_result(shown, 200)
        frame = shown.json()["data"]
        assert frame["frameSeq"] == seq
        bitmap = base64.b64decode(frame["image"], validate=True)
        assert bitmap.startswith(b"\x89PNG\r\n\x1a\n")
        return bitmap

    baseline = frame(1, 0.0)
    moved = frame(2, 1.0)
    assert moved != baseline
    assert frame(3, 1.0) == moved
    assert frame(4, 0.0) == baseline

    api.app.dependency_overrides[identity] = lambda: ("2027/other/local", "editor")
    assert_result(client.get(f"/api/preview/{ident}/front?v=1"), 404)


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



def test_library_vendor_filters_before_pagination(client):
    from workshop_api.store import project

    key = "2027/demo/local"
    demo_vendors = (("alpha", "Alpha"), ("beta", "Beta"), ("gamma", "Gamma"))
    with project(key, 0) as db:
        for i in range(16):
            vendor, display = demo_vendors[i % 3]
            db["assets"].append(
                dict(
                    id=str(i), version=1, name=f"Reach {i}", source="library",
                    category="part" if i % 4 == 0 else "arm", vendor=vendor,
                    vendorName=display, locked=True,
                )
            )
        db["assets"].extend([
            dict(id="u", version=1, name="Unclassified", source="library", category="arm"),
            dict(id="p", version=1, name="Private", source="upload", vendor="private"),
            dict(id="d", version=1, name="Deleted", source="library", vendor="hidden", deleted=True),
        ])

    def library(**query):
        response = client.get("/api/catalog", params={"scope": "library", **query})
        assert_result(response, 200)
        return response.json()["data"]

    all_vendors = [{"id": value, "name": label} for value, label in demo_vendors]
    all_vendors.append({"id": "unclassified", "name": "Unspecified"})
    unfiltered = library()
    assert unfiltered["total"] == 17 and unfiltered["vendors"] == all_vendors
    assert len(unfiltered["items"]) == 9 and unfiltered["items"][0]["vendor"] == "unclassified"
    left = library(vendor=["alpha", "beta"], query="rEaCh")
    right = library(vendor=["alpha", "beta"], query="rEaCh", page=2)
    assert left["total"] == right["total"] == 11
    assert left["vendors"] == right["vendors"] == all_vendors
    ids = [i["id"] for i in left["items"] + right["items"]]
    assert ids == [str(i) for i in reversed(range(16)) if i % 3 in (0, 1)]
    narrowed = library(vendor=["beta", "alpha"], query="Reach 1", category="part")
    assert [i["id"] for i in narrowed["items"]] == ["12"]
    assert narrowed["items"][0]["vendorName"] == "Alpha"
    empty = library(vendor=["nonexistent"], category="gripper", query="missing", page=99)
    assert empty["total"] == 0 and empty["items"] == [] and empty["vendors"] == all_vendors
    assert library(vendor=["unclassified"])["total"] == 1
    assert_result(client.get("/api/catalog?scope=library&vendor=invalid%20slug"), 422)
    assert_result(client.get("/api/catalog?scope=single&vendor=alpha"), 422)

    assert "vendors" not in client.get("/api/catalog?scope=single").json()["data"]
    assert "vendor" not in client.get("/api/catalog/p").json()["data"]
    from workshop_api import main as api

    api.app.dependency_overrides[identity] = lambda: ("2027/other/local", "editor")
    assert library()["vendors"] == []


def test_provision_library_vendor_metadata_and_replay(client, tmp_path):
    import hashlib
    import json

    from pydantic import ValidationError

    from workshop_api import main as api
    from workshop_api.library import provision

    data = api.worker("demo", name="arm")
    (tmp_path / "fixture.glb").write_bytes(data)
    record = {
        "name": "Fixture",
        "category": "arm",
        "file": "fixture.glb",
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    manifest = tmp_path / "library.json"
    key = "2027/demo/local"

    def run(extra):
        manifest.write_text(json.dumps([record | extra]), encoding="utf-8")
        return provision(key, manifest)

    assert run({}) == 1
    before = client.get("/api/catalog?scope=library").json()["data"]
    assert before["vendors"] == [{"id": "unclassified", "name": "Unspecified"}]
    for invalid in [
        {"vendor": "known"},
        {"vendorName": "Known"},
        {"vendor": "unclassified", "vendorName": "Reserved"},
        {"vendor": "Known Vendor", "vendorName": "Known Vendor"},
    ]:
        with pytest.raises(ValidationError):
            run(invalid)
    assert run({"vendor": "known", "vendorName": "Known"}) == 0
    after = client.get("/api/catalog?scope=library").json()["data"]
    assert after["vendors"] == [{"id": "known", "name": "Known"}]
    assert after["revision"] == before["revision"] + 1
    assert after["items"][0]["id"] == before["items"][0]["id"]
    assert after["items"][0]["version"] == before["items"][0]["version"]
    assert run({"vendor": "known", "vendorName": "Known"}) == 0
    assert run({}) == 0
    assert client.get("/api/catalog?scope=library").json()["data"] == after


def test_library_categories_filter_and_paginate_without_dropping_legacy_assets(client):
    from workshop_api.store import project

    key = "2027/demo/local"
    categories = ("arm", "gripper", "part", "quadruped", "dexterous_hand", "tool")
    with project(key, 0) as state:
        for index, category in enumerate(categories):
            state["assets"].append(
                dict(
                    id=category,
                    version=1,
                    name=f"Fixture {category}",
                    source="library",
                    category=category,
                    vendor="approved",
                    vendorName="Approved",
                ),
            )
            if category == "quadruped":
                state["assets"].extend(
                    dict(id=f"q-{i}", version=1, name=f"Fixture q-{i}", source="library",
                         category=category, vendor="approved")
                    for i in range(11)
                )
        state["assets"].extend([
            dict(id="missing", version=1, name="Unsorted", source="library"),
            dict(id="unknown", version=1, name="Unsorted", source="library", category="old"),
            dict(id="private", version=1, name="Private", source="upload"),
        ])

    def library(**query):
        response = client.get("/api/catalog", params={"scope": "library", **query})
        assert_result(response, 200)
        return response.json()["data"]

    for category in categories:
        payload = library(category=category, query="fixture", vendor=["approved"])
        assert payload["total"] == (12 if category == "quadruped" else 1)
        assert all(model["category"] == category for model in payload["items"])
    first = library(category="quadruped", exclude="q-10")
    next_page = library(category="quadruped", exclude="q-10", page=2)
    assert first["total"] == next_page["total"] == 11
    assert [x["id"] for x in first["items"] + next_page["items"]] == [
        *(f"q-{i}" for i in reversed(range(10))), "quadruped"
    ]
    legacy = library(category="unclassified", exclude="missing")
    assert [(x["id"], x["category"]) for x in legacy["items"]] == [("unknown", "unclassified")]
    assert library(category="unclassified")["total"] == 2
    assert_result(client.get("/api/catalog?scope=library&category=made-up"), 422)
    assert_result(client.get("/api/catalog?scope=single&category=unclassified"), 422)
    assert client.get("/api/catalog/unknown").json()["data"]["category"] == "unclassified"
    assert "category" not in client.get("/api/catalog/private").json()["data"]
    with project(key) as state:
        assert next(model for model in state["assets"] if model["id"] == "unknown")["category"] == "old"


def test_provision_categories_and_reclassify_same_approved_asset(client, tmp_path):
    import hashlib
    import json

    from pydantic import ValidationError

    from workshop_api import main as api
    from workshop_api.library import provision

    categories = ("arm", "gripper", "part", "quadruped", "dexterous_hand", "tool")
    glb = api.worker("demo", name="block")
    (tmp_path / "fixture.glb").write_bytes(glb)
    manifest = tmp_path / "library.json"
    key = "2027/demo/local"
    records = [
        dict(
            name=f"Approved {category}",
            category=category,
            file="fixture.glb",
            sha256=hashlib.sha256(glb).hexdigest(),
        )
        for category in categories
    ]
    manifest.write_text(json.dumps(records), encoding="utf-8")
    assert provision(key, manifest) == 6
    initial = client.get("/api/catalog?scope=library").json()["data"]
    assert {model["category"] for model in initial["items"]} == set(categories)
    old = next(model for model in initial["items"] if model["category"] == "part")
    invalid = [records[2] | {"category": "unclassified"}]
    manifest.write_text(json.dumps(invalid), encoding="utf-8")
    with pytest.raises(ValidationError):
        provision(key, manifest)
    manifest.write_text(json.dumps([records[2] | {"category": "tool"}]), encoding="utf-8")
    assert provision(key, manifest) == 0
    current = client.get(f"/api/catalog/{old['id']}").json()["data"]
    assert current["version"] == old["version"] and current["category"] == "tool"
    current_page = client.get("/api/catalog?scope=library").json()["data"]
    assert current_page["total"] == 6 and current_page["revision"] == initial["revision"] + 1
    assert provision(key, manifest) == 0
    assert client.get("/api/catalog?scope=library").json()["data"] == current_page


def test_custom_taxonomy_provisioning_and_editor_metadata(client, tmp_path):
    import hashlib
    import json

    from workshop_api import main as api
    from workshop_api.library import provision
    from workshop_api.library_taxonomy import create_option
    from workshop_api.store import project

    key = "2027/demo/local"
    with project(key, generation_only=True) as state:
        category = create_option(state, "category", "Inspection")
        vendor = create_option(state, "vendor", "Example Robotics")

    glb = api.worker("demo", name="block")
    (tmp_path / "test.glb").write_bytes(glb)
    record = dict(
        name="Test camera",
        file="test.glb",
        sha256=hashlib.sha256(glb).hexdigest(),
        category=category["id"],
        vendor=vendor["id"],
        vendorName=vendor["name"],
    )
    manifest = tmp_path / "custom.json"
    manifest.write_text(json.dumps([record]), encoding="utf-8")
    assert provision(key, manifest) == 1
    assert provision(key, manifest) == 0
    with pytest.raises(ValueError, match="defined for this project"):
        provision("2027/foreign/test", manifest)
    page = client.get("/api/catalog", params={
        "scope": "library", "category": category["id"], "vendor": vendor["id"],
    }).json()["data"]
    assert page["total"] == 1
    model, = page["items"]
    assert model["category"] == category["id"] and model["vendorName"] == vendor["name"]
    ident = model["id"]
    assert client.get(f"/api/catalog/{ident}").json()["data"]["category"] == category["id"]
    draft = client.get(f"/api/drafts/{ident}").json()["data"]
    assert draft["asset"]["category"] == draft["sources"][0]["category"] == category["id"]



def test_stock_admin_upload_is_idempotent_private_and_project_scoped(client, tmp_path, monkeypatch):
    import io
    import zipfile
    from concurrent.futures import ThreadPoolExecutor

    from workshop_api import auth
    from workshop_api.library_taxonomy import create_option
    from workshop_api.store import project

    key = "2027/owner/admin-upload"
    token = "synthetic-stock-upload-gateway-credential"
    monkeypatch.setenv("GATEWAY_TOKEN", token)
    with project(key, generation_only=True) as state:
        vendor = create_option(state, "vendor", "Example Robotics")
        category = create_option(state, "category", "Vision Kits")
    with io.BytesIO() as content:
        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("robot.urdf", import_rig())
        raw = content.getvalue()
    editor = {
        "x-workshop": "1",
        "x-gateway-token": token,
        "x-workshop-project": key,
        "x-workshop-role": "editor",
    }
    admin = {**editor, "x-workshop-library-admin": "1"}

    def send(headers=admin, file_bytes=raw, filename="零件.zip", **change):
        form = {
            "name": "可信模型.zip",
            "vendorId": vendor["id"],
            "category": category["id"],
            "requestId": "publish-stock-001",
            "revision": 0,
            **change,
        }
        return client.post(
            "/api/library-admin/assets",
            headers=headers,
            data=form,
            files={"file": (filename, file_bytes)},
        )

    monkeypatch.setattr(auth, "DEMO", True)
    assert_result(send(), 403)
    assert client.get("/api/access", headers=admin).json()["data"]["libraryAdmin"] is False
    monkeypatch.setattr(auth, "DEMO", False)
    assert client.get("/api/access", headers=admin).json()["data"]["libraryAdmin"] is True
    assert client.get("/api/access", headers=editor).json()["data"]["libraryAdmin"] is False
    assert_result(send(headers=editor), 403)
    assert send(headers={**admin, "x-gateway-token": "untrusted"}).status_code == 401
    assert send(headers={**admin, "x-workshop-role": "judge"}).status_code == 401
    assert_result(send(vendorId="other-vendor"), 422)
    assert_result(send(category="unclassified"), 422)
    assert_result(send(category="custom-foreign-category"), 422)
    assert_result(send(filename="mismatch.glb"), 422)

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: send(), range(2)))
    for reply in replies:
        assert_result(reply, 200)
    body = replies[0].json()["data"]
    assert body == replies[1].json()["data"]
    ident = body["id"]
    assert body["revision"] == 1
    assert send(revision=1).json()["data"] == body
    assert_result(send(revision=1, category="arm"), 409)
    assert_result(send(requestId="stale-new-request", name="Other model"), 409)

    parent = tmp_path / "robotic_workshop" / "robot_library" / vendor["id"] / category["id"]
    # The local adapter leaves empty directories; MinIO has no directory objects.
    assert {path.parent for path in parent.rglob("*") if path.is_file()} == {parent / ident}
    assert (parent / ident / "source.zip").read_bytes() == raw
    assert (parent / ident / "model.glb").read_bytes().startswith(b"glTF")
    assert list(tmp_path.rglob("source.zip")) == [parent / ident / "source.zip"]
    catalog = client.get("/api/catalog?scope=library", headers=editor).json()["data"]
    model, = catalog["items"]
    assert model["id"] == ident and model["name"] == "可信模型" and model["locked"]
    assert "libraryStorage" not in model and "sourceFile" not in model
    assert model["category"] == category["id"] and model["vendor"] == vendor["id"]
    assert client.get("/api/catalog?scope=single", headers=editor).json()["data"]["total"] == 0
    preview = client.get(f"/api/preview/{ident}/front", headers=editor)
    assert preview.content.startswith(b"\x89PNG") and "no-store" in preview.headers["cache-control"]
    assert client.get(f"/api/assets/{ident}/source.zip", headers=editor).status_code == 404
    renamed = client.post("/api/edit", headers=editor, json={
        "action": "rename", "revision": 1, "id": ident, "name": "Override"
    })
    assert_result(renamed, 403)
    other = {**editor, "x-workshop-project": "2027/other/admin-upload"}
    assert client.get("/api/catalog?scope=library", headers=other).json()["data"]["total"] == 0
    assert_result(client.get(f"/api/preview/{ident}/front", headers=other), 404)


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
