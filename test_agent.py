import base64
import io
import os
from contextlib import contextmanager

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image


def test_private_adapter(monkeypatch, tmp_path):
    if os.getenv("DATABASE_URL") or os.getenv("MINIO_ENDPOINT"):
        pytest.fail("Use isolated test storage")
    monkeypatch.setenv("LOCAL_DEMO", "1")
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    import api
    import generation
    import store

    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setenv("AI_TOKEN", "mock-credential")
    monkeypatch.setenv("AI_URL", "https://example.invalid")
    mock = FastAPI()
    generation.install(mock, lambda: "2027/t/p", store.project, api.asset, api.name_for)

    def image(fmt):
        buf = io.BytesIO()
        Image.new("L", (32, 32), 255).save(buf, fmt)
        return base64.b64encode(buf.getvalue()).decode()

    model = api.worker("demo", name="block")

    @contextmanager
    def fake(method, url, **options):
        assert options["headers"]["X-Project"] == "2027/t/p"
        req = httpx.Request(method, url)
        if url.endswith("/model"):
            yield httpx.Response(200, request=req, content=model)
        else:
            yield httpx.Response(
                200,
                request=req,
                json={
                    "maskId": "mask",
                    "maskPng": image("PNG"),
                    "jobId": "job",
                    "status": "succeeded",
                },
            )

    monkeypatch.setattr(generation.httpx, "stream", fake)
    with TestClient(mock) as c:
        segment = c.post(
            "/api/segment",
            json={
                "frame": image("JPEG"),
                "points": [{"x": 0.3, "y": 0.4, "positive": True}],
            },
        ).json()
        assert "preview" in segment
        assert (
            c.post(
                "/api/generate", json={"name": "bad", "kind": "image", "mask": "wrong"}
            ).status_code
            == 403
        )
        for payload in [
            dict(name="A", kind="image", mask=segment["mask"]),
            dict(name="B", kind="text", prompt="arm"),
        ]:
            if payload["kind"] == "text":
                model = b'<robot name="r"><link name="a"><visual><geometry><sphere radius=".1"/></geometry></visual></link></robot>'
            task = c.post("/api/generate", json=payload)
            assert task.status_code == 202
            for _ in range(2):
                result = c.post("/api/jobs/" + task.json()["id"] + "/sync")
                assert result.json() == {"status": "succeeded"}
        with store.project("2027/t/p") as s:
            assert len(s["assets"]) == 2
            assert s["assets"][1]["sourceDimensions"] == pytest.approx([200] * 3)
            assert next(tmp_path.rglob("source.urdf")).read_bytes() == model
