"""Unit/HTTP contract smoke for the isolated Compose synthetic producer.

No network, no real credentials, no Docker services: MinIO and callback are test doubles.
Full Compose acceptance separately exercises the concrete services.
"""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import producer
from fastapi.testclient import TestClient
from PIL import Image

ENV = {
    "WORKSHOP_COMPOSE_FIXTURE": "1",
    "WORKSHOP_ENV": "development",
    "IMAGE_CAD_BROWSER_API_KEY": "test-browser",
    "WORKSHOP_INTERNAL_API_KEY": "test-internal",
    "MINIO_ENDPOINT_URL": "http://minio:9000",
    "MINIO_BUCKET": "workshop-local",
    "MINIO_ACCESS_KEY": "not-a-real-key",
    "MINIO_SECRET_KEY": "not-a-real-secret",
    "WORKSHOP_CALLBACK_URL": "http://api-private:8000/api/workbench/v1/internal/job-callback",
}
PREFIX = "robotic_workshop/fixture/"


class Store:
    def __init__(self):
        self.data = {}

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch):
        assert Bucket == ENV["MINIO_BUCKET"] and IfNoneMatch == "*"
        if Key in self.data:
            raise ValueError("Immutable object already exists")
        self.data[Key] = (Body, ContentType)

    def get_object(self, *, Bucket, Key):
        assert Bucket == ENV["MINIO_BUCKET"]
        return {"Body": io.BytesIO(self.data[Key][0])}


class Callbacks:
    def __init__(self):
        self.events = []

    def client(self, **kwargs):
        assert kwargs["trust_env"] is False
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def post(self, url, *, json, headers):
        assert headers["X-API-Key"] == "test-internal"
        assert headers["X-Provider-Source"] in {"image_video", "text"}
        assert url == ENV["WORKSHOP_CALLBACK_URL"]
        self.events.append(json)
        return self

    def raise_for_status(self):
        pass

    def json(self):
        event = self.events[-1]
        return producer.success(
            {
                **{k: event[k] for k in ("requestId", "dispatchId", "executionId")},
                **(
                    {"granted": True, "state": "accepted"}
                    if event["event"] == "claim"
                    else {"applied": True, "event": event["event"]}
                ),
            }
        )


def dispatch(source, prefix, text="Detailed robotic gripper"):
    inp = (
        {"prompt": text, "options": {"format": "urdf"}}
        if source == "text"
        else {
            "bucket": ENV["MINIO_BUCKET"],
            "mediaKey": PREFIX + "source.png",
            "selectionKey": PREFIX + "selection.json",
            "mediaSha256": producer.digest(b"media fixture"),
            "selectionSha256": producer.digest(b"selection fixture"),
        }
    )
    return {
        "requestId": str(uuid4()),
        "dispatchId": str(uuid4()),
        "sourceType": source,
        "input": inp,
        "output": {
            "bucket": ENV["MINIO_BUCKET"],
            "modelKey": prefix + ("/model.zip" if source == "text" else "/model.glb"),
            "views": {view: prefix + "/" + view + ".png" for view in sorted(producer.VIEWS)},
            "receiptKey": prefix + "/receipt.json",
        },
    }


class ProducerTests(unittest.TestCase):
    def setup_app(self, scope, overrides=None):
        self.store = Store()
        self.callbacks = Callbacks()
        env = patch.dict(os.environ, {**ENV, **(overrides or {})})
        env.start()
        self.addCleanup(env.stop)
        boto = patch.object(producer.boto3, "client", return_value=self.store)
        boto.start()
        self.addCleanup(boto.stop)
        app = producer.make_app(scope)
        class ScopedClient(TestClient):
            def post(self, url, *args, **kwargs):
                if "X-API-Key" not in (kwargs.get("headers") or {}) and "X-API-Key" in self.headers:
                    key = ("test-browser" if url.startswith(("/api/image2cad/v1/image/", "/api/image2cad/v1/video/"))
                           else "test-internal")
                    kwargs["headers"] = {**(kwargs.get("headers") or {}), "X-API-Key": key}
                return super().post(url, *args, **kwargs)
        client = ScopedClient(app, headers={"X-API-Key": "test-browser"})
        callback = patch.object(producer.httpx, "Client", self.callbacks.client)
        callback.start()
        self.addCleanup(callback.stop)
        return client

    def test_host_and_bucket_are_fail_closed(self):
        for key, value in (
            ("WORKSHOP_COMPOSE_FIXTURE", "0"),
            ("WORKSHOP_CALLBACK_URL", "http://api:8000/api/workbench/v1/internal/job-callback"),
            ("MINIO_ENDPOINT_URL", "http://example.org:9000"),
            ("MINIO_BUCKET", "company-bucket"),
        ):
            with (
                patch.dict(os.environ, {**ENV, key: value}),
                patch.object(producer.boto3, "client") as client,
            ):
                with self.assertRaises(RuntimeError):
                    producer.make_app("image")
                client.assert_not_called()

    def assert_delivery(self, body, mime):
        out = body["output"]
        self.assertEqual(self.store.data[out["modelKey"]][1], mime)
        success = json.loads(self.store.data[out["receiptKey"]][0])
        self.assertEqual(success["event"], "succeeded")
        self.assertEqual(len(success["files"]), 8)
        self.assertEqual(
            {f["key"] for f in success["files"]}, {out["modelKey"], *out["views"].values()}
        )
        for f in success["files"]:
            raw, typ = self.store.data[f["key"]]
            self.assertEqual(
                (len(raw), producer.digest(raw), typ),
                (f["bytes"], f["sha256"], f["contentType"]),
            )
            if typ == "image/png":
                with Image.open(io.BytesIO(raw)) as im:
                    self.assertEqual((im.size, im.mode), ((512, 360), "RGB"))
                    im.verify()
        claim = self.callbacks.events[0]
        self.assertEqual(claim["event"], "claim")
        self.assertEqual(
            claim["requestSha256"],
            producer.digest(
                producer.json_bytes(
                    {k: body[k] for k in ("requestId", "sourceType", "input", "output")}
                )
            ),
        )
        self.assertEqual(self.callbacks.events[-1], success)

    def test_missing_or_incorrect_api_key_is_rejected(self):
        client = self.setup_app("image")
        for key in ("wrong", ""):
            response = client.post("/api/image2cad/v1/reconstruction/execute", json={}, headers={"X-API-Key": key})
            self.assertEqual(response.status_code, 403)
        client.headers.pop("X-API-Key")
        self.assertEqual(client.post("/api/image2cad/v1/reconstruction/execute", json={}).status_code, 403)
        self.assertEqual(client.get("/health").status_code, 200)

    def test_browser_key_only_authorizes_a_endpoints(self):
        browser, private = "b"*32, "i"*32
        client = self.setup_app("image", {"IMAGE_CAD_BROWSER_API_KEY": browser, "WORKSHOP_INTERNAL_API_KEY": private})
        a = "/api/image2cad/v1/image/segment"
        b = "/api/image2cad/v1/reconstruction/execute"
        self.assertEqual(client.post(a, json={}, headers={"X-API-Key": private}).status_code, 403)
        self.assertEqual(client.post(b, json={}, headers={"X-API-Key": browser}).status_code, 403)
        self.assertEqual(client.post(a, json={}, headers={"X-API-Key": browser}).json()["code"], 422)
        self.assertEqual(client.post(b, json={}, headers={"X-API-Key": private}).json()["code"], 422)

    def test_image_blob_and_callback(self):
        client = self.setup_app("image")
        points = [{"x": 0.4, "y": 0.4, "positive": True}]
        rid = str(uuid4())
        image = producer.png(64, 64)
        response = client.post(
            "/api/image2cad/v1/image/segment",
            data={"requestId": rid, "points": json.dumps(points)},
            files={"file": ("photo.png", image, "image/png")},
        )
        self.assertEqual(response.json()["code"], 0, response.text)
        import base64

        with Image.open(
            io.BytesIO(base64.b64decode(response.json()["data"]["maskBase64"]))
        ) as im:
            self.assertEqual((im.mode, im.size), ("L", (64, 64)))
            self.assertEqual(sum(im.histogram()[1:255]), 0)
        response = client.post(
            "/api/image2cad/v1/image/segment",
            data={"requestId": rid},
            files={
                "file": ("photo.png", image, "image/png"),
                "points": ("blob", json.dumps(points), "application/json"),
            },
        )
        self.assertEqual(response.json()["code"], 422)
        response = client.post(
            "/api/image2cad/v1/image/segment",
            data={"requestId": rid, "points": json.dumps(points)},
            files={"file": ("photo.png", image, "image/png")},
            headers={"Authorization": "Bearer proxy-official-login", "Cookie": "_oauth2_proxy=synthetic-session"},
        )
        self.assertEqual(response.json()["code"], 0)
        self.store.data[PREFIX + "source.png"] = (b"media fixture", "image/png")
        self.store.data[PREFIX + "selection.json"] = (b"selection fixture", "application/json")
        body = dispatch("image", PREFIX + "result-image")
        rejected = client.post("/api/image2cad/v1/reconstruction/execute", json=body, headers={"Authorization": "Bearer proxy-official-login", "Cookie": "_oauth2_proxy=synthetic-session"})
        self.assertNotEqual(rejected.json()["code"], 0)
        response = client.post("/api/image2cad/v1/reconstruction/execute", json=body)
        self.assertEqual(response.json()["code"], 0, response.text)
        self.assertEqual(response.json()["data"]["state"], "accepted")
        self.assert_delivery(body, "model/gltf-binary")
        self.assertTrue(self.store.data[body["output"]["modelKey"]][0].startswith(b"glTF"))
        events = len(self.callbacks.events)
        replay = client.post("/api/image2cad/v1/reconstruction/execute", json=body)
        self.assertEqual(response.json(), replay.json())
        self.assertEqual(events, len(self.callbacks.events))

    def test_image_single_generation_slot_busy_does_not_block_segmentation(self):
        client = self.setup_app("image")
        self.store.data[PREFIX + "source.png"] = (b"media fixture", "image/png")
        self.store.data[PREFIX + "selection.json"] = (b"selection fixture", "application/json")
        first = dispatch("image", PREFIX + "first")
        second = dispatch("image", PREFIX + "second")
        started, release = Event(), Event()
        real_glb = producer.glb

        def held_glb():
            started.set()
            assert release.wait(10), "Fixture generation deadlocked"
            return real_glb()

        with patch.object(producer, "glb", side_effect=held_glb), ThreadPoolExecutor(1) as pool:
            active = pool.submit(client.post, "/api/image2cad/v1/reconstruction/execute", json=first)
            try:
                self.assertTrue(started.wait(5))
                busy = client.post("/api/image2cad/v1/reconstruction/execute", json=second).json()
                self.assertEqual(busy["code"], 0)
                self.assertEqual(busy["data"]["state"], "busy")
                self.assertNotIn("executionId", busy["data"])
                self.assertFalse(
                    any(e["requestId"] == second["requestId"] for e in self.callbacks.events)
                )
                image = client.post(
                    "/api/image2cad/v1/image/segment",
                    data={"requestId": str(uuid4()), "points": json.dumps([{"x": 0.4, "y": 0.4, "positive": True}])},
                    files={"file": ("photo.png", producer.png(64, 64), "image/png")},
                )
                self.assertEqual(image.json()["code"], 0)
                self.assertEqual(client.get("/health").status_code, 200)
            finally:
                release.set()
            self.assertEqual(active.result(timeout=10).json()["data"]["state"], "accepted")
        second["dispatchId"] = str(uuid4())
        self.assertEqual(
            client.post("/api/image2cad/v1/reconstruction/execute", json=second).json()["data"]["state"],
            "accepted",
        )

    def test_text_fixed_urdf_prompt_check_and_replay(self):
        client = self.setup_app("text")
        rid = str(uuid4())
        rejected = client.post(
            "/api/text2cad/v1/generation/prompt-check",
            json={"requestId": rid, "messages": [{"role":"user","content":"Needs detail"}]},
        )
        self.assertEqual(rejected.json()["data"]["stage"], "question")
        messages = [{"role": "user", "content": "Gripper with one actuated hinge"}]
        confirmed = client.post("/api/text2cad/v1/generation/prompt-check", json={
            "requestId": str(uuid4()), "messages": messages, "locale": "zh-TW",
        }).json()["data"]
        self.assertEqual(confirmed["stage"], "confirm")
        messages += [{"role": "assistant", "content": confirmed["feedback"]}, {"role":"user","content":"y"}]
        passed = client.post("/api/text2cad/v1/generation/prompt-check", json={
            "requestId": str(uuid4()), "messages": messages, "locale": "zh-TW",
        })
        self.assertEqual(passed.json()["data"], {"stage":"passed", "passed": True, "feedback": ""})
        body = dispatch("text", PREFIX + "result-text")
        result = client.post("/api/text2cad/v1/generation/execute", json=body)
        self.assertEqual(result.json()["code"], 0, result.text)
        self.assert_delivery(body, "application/zip")
        with ZipFile(io.BytesIO(self.store.data[body["output"]["modelKey"]][0])) as z:
            self.assertEqual(set(z.namelist()), {"robot.urdf", "meshes/arm.glb"})
            self.assertIn(b'joint name="hinge"', z.read("robot.urdf"))
            self.assertTrue(z.read("meshes/arm.glb").startswith(b"glTF"))
        body["input"]["prompt"] = "Tampered different prompt"
        events = len(self.callbacks.events)
        replay = client.post("/api/text2cad/v1/generation/execute", json=body)
        self.assertEqual(replay.json()["code"], 409)
        self.assertEqual(len(self.callbacks.events), events)

    def test_terminal_failure_then_retry(self):
        client = self.setup_app("text")
        body = dispatch("text", PREFIX + "failed", "Synthetic fail once")
        first = client.post("/api/text2cad/v1/generation/execute", json=body)
        self.assertEqual(first.json()["data"]["state"], "accepted")
        receipt = json.loads(self.store.data[body["output"]["receiptKey"]][0])
        self.assertEqual(receipt["event"], "failed")
        retry = dispatch("text", PREFIX + "retry", "Synthetic fail once")
        second = client.post("/api/text2cad/v1/generation/execute", json=retry)
        self.assertEqual(second.json()["data"]["state"], "accepted")
        receipt2 = json.loads(self.store.data[retry["output"]["receiptKey"]][0])
        self.assertEqual(receipt2["event"], "succeeded")
        # A second independent run on the same service still induces one failure.
        other = dispatch("text", PREFIX + "other-failed", "Synthetic fail once:second-run")
        self.assertEqual(
            client.post("/api/text2cad/v1/generation/execute", json=other).json()["data"]["state"],
            "accepted",
        )
        self.assertEqual(
            json.loads(self.store.data[other["output"]["receiptKey"]][0])["event"], "failed"
        )
        other_retry = dispatch("text", PREFIX + "other-retry", "Synthetic fail once:second-run")
        self.assertEqual(
            client.post("/api/text2cad/v1/generation/execute", json=other_retry).json()["data"]["state"],
            "accepted",
        )
        self.assertEqual(
            json.loads(self.store.data[other_retry["output"]["receiptKey"]][0])["event"],
            "succeeded",
        )

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg/FFprobe required for real fixture timeline",
    )
    def test_video_timeline_revision_and_replay(self):
        client = self.setup_app("image")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "clip.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=blue:s=64x64:r=25:d=0.64",
                    "-c:v",
                    "mpeg4",
                    "-threads",
                    "1",
                    str(path),
                ],
                check=True,
                timeout=15,
            )
            video = path.read_bytes()
        rid = str(uuid4())

        def upload():
            return client.post(
                "/api/image2cad/v1/video/upload",
                data={"requestId": rid},
                files={"file": ("clip.mp4", video, "video/mp4")},
            ).json()

        result = upload()
        self.assertEqual(result["code"], 0, result)
        data = result["data"]
        self.assertEqual(data["framePtsUs"], list(range(0, 640000, 40000)))
        self.assertEqual(upload(), result)
        point = [{"x": 0.5, "y": 0.5, "positive": True}]
        segment = {
            "requestId": str(uuid4()),
            "videoId": data["videoId"],
            "expectedRevision": 0,
            "frameIndex": 0,
            "points": point,
        }
        hit = client.post("/api/image2cad/v1/video/segment", json=segment).json()
        self.assertEqual(hit["code"], 0, hit)
        self.assertEqual(client.post("/api/image2cad/v1/video/segment", json=segment).json(), hit)
        track = {
            "requestId": str(uuid4()),
            "videoId": data["videoId"],
            "revision": 1,
            "objectId": "O1",
        }
        output = client.post("/api/image2cad/v1/video/propagate", json=track).json()
        self.assertEqual(output["code"], 0, output)
        self.assertEqual([m["ptsUs"] for m in output["data"]["selected"]], data["framePtsUs"])
        batch = {k: track[k] for k in ("videoId", "revision", "objectId")}
        batch.update(start=0, count=3)
        result2 = client.post("/api/image2cad/v1/video/masks", json=batch).json()
        self.assertEqual(result2["data"]["nextStart"], 3)
        self.assertEqual(len(result2["data"]["items"]), 3)
        segment["requestId"] = str(uuid4())
        segment["expectedRevision"] = 1
        self.assertEqual(
            client.post("/api/image2cad/v1/video/segment", json=segment).json()["data"]["revision"], 2
        )
        self.assertEqual(client.post("/api/image2cad/v1/video/propagate", json=track).json()["code"], 409)
        close = client.post("/api/image2cad/v1/video/close", json={"videoId": data["videoId"]})
        self.assertEqual(close.json()["data"], {"done": True})
        self.assertEqual(upload()["code"], 410)


if __name__ == "__main__":
    unittest.main()
