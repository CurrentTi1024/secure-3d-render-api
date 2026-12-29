"""Unit/HTTP contract smoke for the isolated Compose synthetic producer.

No network, no real credentials, no Docker services: MinIO and callback are test doubles.
Full Compose acceptance separately exercises the concrete services.
"""

import base64
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx
import producer
from botocore.exceptions import ClientError
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from workshop_api.generation_input import MultipartInput, pack_multi_image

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
        self.lock = Lock()
        self.before_put = lambda _: None

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch):
        assert Bucket == ENV["MINIO_BUCKET"] and IfNoneMatch == "*"
        self.before_put(Key)
        with self.lock:
            if Key in self.data:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            self.data[Key] = (Body, ContentType)

    def get_object(self, *, Bucket, Key):
        assert Bucket == ENV["MINIO_BUCKET"]
        with self.lock:
            if Key not in self.data:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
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

    def test_photo_segment_exact_provider_twenty_decimal_mb_boundary(self):
        client = self.setup_app("image")
        # Valid small image with one private ancillary PNG chunk. Test exact wire
        # byte limits independent of decoded dimensions or mask metadata size.
        source = producer.png(32, 32)
        self.assertEqual(source[-8:-4], b"IEND")
        def photo(length):
            payload = b"x" * (length - len(source) - 12)
            kind = b"prIv"
            chunk = struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
            raw = source[:-12] + chunk + source[-12:]
            self.assertEqual(len(raw), length)
            return raw
        def segment(raw):
            return client.post("/api/image2cad/v1/image/segment", data={
                "requestId": str(uuid4()), "points": json.dumps([{"x": .5, "y": .5, "positive": True}])},
                files={"file": ("part.png", raw, "image/png")})
        self.assertEqual(producer.MAX_PHOTO_BYTES, 20000000)
        self.assertEqual(producer.MAX_MULTI_PHOTO_BYTES, 104857600)
        accepted = segment(photo(producer.MAX_PHOTO_BYTES))
        self.assertEqual(accepted.json()["code"], 0, accepted.text)
        rejected = segment(photo(producer.MAX_PHOTO_BYTES + 1))
        self.assertEqual(rejected.json()["code"], 422)

    def test_multi_image_archive_validation_and_existing_callback_contract(self):
        client = self.setup_app("image")
        jpeg = io.BytesIO()
        Image.new("RGB", (32, 24), (20, 80, 120)).save(jpeg, format="JPEG")
        raw0, raw1 = jpeg.getvalue(), producer.png(48, 32)
        files = [("000.jpg", raw0), ("001.png", raw1)]
        views = [
            {"fileName": name, "mediaSha256": producer.digest(raw), "width": size[0], "height": size[1],
             "maskBase64": producer.mask(*size)}
            for (name, raw), size in zip(files, ((32, 24), (48, 32)))
        ]

        def archive(entries, compress=None):
            output = io.BytesIO()
            with ZipFile(output, "w") as z:
                for name, raw in entries:
                    info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                    if compress is not None:
                        info.compress_type = compress
                    z.writestr(info, raw)
            return output.getvalue()

        def validate(entries, metadata, compress=None):
            producer.validate_multi_image_fixture(archive(entries, compress), producer.json_bytes(metadata))

        validate(files, {"views": views})
        many = []
        many_views = []
        for i in range(17):
            buf = io.BytesIO()
            Image.new("RGB", (32, 24), (i, 80, 120)).save(buf, format="PNG")
            raw, name = buf.getvalue(), f"{i:03d}.png"
            many.append((name, raw))
            many_views.append({"fileName":name,"mediaSha256":producer.digest(raw),
                               "width":32,"height":24,"maskBase64":producer.mask(32,24)})
        validate(many[:16], {"views":many_views[:16]})
        with self.assertRaises(ValueError):
            validate(many, {"views":many_views})
        wrong_sha = deepcopy(views)
        wrong_sha[0]["mediaSha256"] = "a" * 64
        wrong_name = deepcopy(views)
        wrong_name[0]["fileName"] = "../000.jpg"
        missing_mask = deepcopy(views)
        del missing_mask[0]["maskBase64"]
        wrong_dim = deepcopy(views)
        wrong_dim[0]["width"] = 31
        wrong_mask = deepcopy(views)
        wrong_mask[0]["maskBase64"] = producer.mask(48, 32)
        duplicate = deepcopy(views)
        duplicate[1] = {**duplicate[0], "fileName": "001.jpg"}
        tests = [
            (files, {"views": wrong_sha}, None),
            (files, {"views": wrong_name}, None),
            (files, {"views": missing_mask}, None),
            (files, {"views": wrong_dim}, None),
            (files, {"views": wrong_mask}, None),
            (list(reversed(files)), {"views": views}, None),
            (files[:1], {"views": views[:1]}, None),
            (files[:1], {"views": views}, None),
            (files, {"views": views}, ZIP_DEFLATED),
            ([files[0], ("001.jpg", raw0)], {"views": duplicate}, None),
            (files, {"views": views * 5}, None),
            (files + [("extra.txt", b"unrelated")], {"views": views}, None),
        ]
        for entries, metadata, compress in tests:
            with self.assertRaises(ValueError):
                validate(entries, metadata, compress)
        media = archive(files)
        selection = producer.json_bytes({"views": views})
        body = dispatch("image", PREFIX + "multi-result")
        body["input"].update(mediaKey=PREFIX + "source.zip", mediaSha256=producer.digest(media),
                             selectionSha256=producer.digest(selection))
        self.store.data[PREFIX + "source.zip"] = (media, "application/zip")
        self.store.data[PREFIX + "selection.json"] = (selection, "application/json")
        response = client.post("/api/image2cad/v1/reconstruction/execute", json=body)
        self.assertEqual(response.json()["data"]["state"], "accepted")
        self.assert_delivery(body, "model/gltf-binary")
        self.assertEqual(response.json(), client.post("/api/image2cad/v1/reconstruction/execute", json=body).json())
        # A changed, internally invalid selection can have a valid outer SHA
        # but must still fail the fixture's per-view validation (no output GLB).
        invalid = producer.json_bytes({"views": wrong_sha})
        bad = dispatch("image", PREFIX + "bad-multi-result")
        bad["input"].update(mediaKey=PREFIX + "source.zip", mediaSha256=producer.digest(media),
                            selectionSha256=producer.digest(invalid))
        self.store.data[PREFIX + "selection.json"] = (invalid, "application/json")
        failed = client.post("/api/image2cad/v1/reconstruction/execute", json=bad)
        self.assertEqual(failed.json()["data"]["state"], "accepted")
        self.assertEqual(json.loads(self.store.data[bad["output"]["receiptKey"]][0])["event"], "failed")
        self.assertNotIn(bad["output"]["modelKey"], self.store.data)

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

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required"
    )
    def test_interactive_busy_is_no_admission_and_releases_capacity(self):
        client = self.setup_app("image")
        api = "/api/image2cad/v1/"
        point = [{"x": 0.5, "y": 0.5, "positive": True}]
        prompts = [{"frameIndex": 0, "points": point}]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "clip.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                 "color=c=blue:s=32x32:r=25:d=0.64", "-c:v", "mpeg4",
                 "-threads", "1", str(path)], check=True, timeout=15,
            )
            video = path.read_bytes()
        upload_id = str(uuid4())
        image = producer.png(32, 32)

        def upload():
            return client.post(
                api + "video/upload", data={"requestId": upload_id},
                files={"file": ("clip.mp4", video, "video/mp4")},
            )

        def image_segment():
            return client.post(
                api + "image/segment",
                data={"requestId": str(uuid4()), "points": json.dumps(point)},
                files={"file": ("photo.png", image, "image/png")},
            )

        source = upload().json()
        self.assertEqual(source["code"], 0, source)
        vid = source["data"]["videoId"]
        segment = {"videoId": vid, "frameIndex": 0, "prompts": prompts}
        propagate = {"videoId": vid, "requestId": str(uuid4()), "prompts": prompts}
        seeded = client.post(api + "video/propagate", json=propagate).json()
        self.assertEqual(seeded["code"], 0, seeded)
        preview_body = {"videoId": vid, "propagationId": seeded["data"]["propagationId"]}
        new_propagate = {**propagate, "requestId": str(uuid4())}

        busy_envelope = {"code": 429, "message": "Image2CAD busy.", "data": None}
        entered, release = Event(), Event()
        lock = Lock()
        calls = 0
        real_mask = producer.mask

        def block_mask(*args):
            nonlocal calls
            with lock:
                calls += 1
                if calls == 2:
                    entered.set()
            if not release.wait(timeout=15):
                raise RuntimeError("Test admission barrier timed out")
            return real_mask(*args)

        with patch.object(producer, "mask", side_effect=block_mask):
            with ThreadPoolExecutor(max_workers=2) as executor:
                running = [executor.submit(image_segment) for _ in range(2)]
                try:
                    self.assertTrue(entered.wait(timeout=10))
                    before = dict(self.store.data)
                    with (
                        patch.object(self.store, "get_object", wraps=self.store.get_object) as reads,
                        patch.object(self.store, "put_object", wraps=self.store.put_object) as writes,
                    ):
                        for response in (
                            image_segment(),
                            client.post(api + "video/segment", json=segment),
                            client.post(api + "video/propagate", json=new_propagate),
                            client.post(api + "video/preview", json=preview_body),
                        ):
                            self.assertEqual(response.status_code, 200)
                            self.assertEqual(response.json(), busy_envelope)
                        self.assertEqual(reads.call_count, 0)
                        self.assertEqual(writes.call_count, 0)
                    self.assertEqual(calls, 2)
                    self.assertEqual(self.store.data, before)
                    self.assertEqual(self.callbacks.events, [])
                    # Upload replay uses an independent control permit.
                    self.assertEqual(upload().json(), source)
                finally:
                    release.set()
                for future in running:
                    self.assertEqual(future.result().json()["code"], 0)

        # The refused new propagation did not create any candidate or receipt.
        # Retry the identical requestId after capacity is free and verify replay.
        for response in (
            image_segment(),
            client.post(api + "video/segment", json=segment),
        ):
            self.assertEqual(response.json()["code"], 0, response.text)
        playable = client.post(api + "video/preview", json=preview_body)
        self.assertEqual(playable.headers["content-type"], "video/mp4")
        self.assertEqual(playable.content[4:8], b"ftyp")
        retry = client.post(api + "video/propagate", json=new_propagate).json()
        self.assertEqual(retry["code"], 0, retry)
        self.assertEqual(client.post(api + "video/propagate", json=new_propagate).json(), retry)

        # Invalid media and ordinary validation errors keep their original code;
        # each error must release its acquired interactive permit.
        for _ in range(3):
            invalid = client.post(api + "image/segment", json={})
            self.assertEqual(invalid.json()["code"], 422)
            invalid = client.post(api + "video/segment", json={**segment, "prompts": []})
            self.assertEqual(invalid.json()["code"], 422)
        self.assertEqual(image_segment().json()["code"], 0)

        # Control saturation is not the interactive BUSY signal: keep upload/
        # ordinary 503 and prove the interactive gate remains usable.
        control_entered, control_release = Event(), Event()
        control_calls = 0
        real_get = self.store.get_object

        def block_control_read(**kwargs):
            nonlocal control_calls
            if "/uploads/" in kwargs["Key"]:
                with lock:
                    control_calls += 1
                    if control_calls == 2:
                        control_entered.set()
                if not control_release.wait(timeout=15):
                    raise RuntimeError("Test control barrier timed out")
            return real_get(**kwargs)

        with patch.object(self.store, "get_object", side_effect=block_control_read):
            with ThreadPoolExecutor(max_workers=2) as executor:
                pending = [executor.submit(upload) for _ in range(2)]
                try:
                    self.assertTrue(control_entered.wait(timeout=10))
                    ordinary = upload().json()
                    self.assertEqual(ordinary["code"], 503)
                    self.assertNotEqual(ordinary, busy_envelope)
                    self.assertEqual(image_segment().json()["code"], 0)
                finally:
                    control_release.set()
                for future in pending:
                    self.assertEqual(future.result().json(), source)
        self.assertEqual(upload().json(), source)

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
    def test_video_stateless_cross_replica_owner_replay_and_expiry(self):
        async def verify(token):
            if token in {"actor-a", "actor-b"}:
                return SimpleNamespace(user_id=token)
            return None

        with patch.object(producer, "fixture_video_verifier", return_value=verify):
            self.setup_app("image", {"WORKSHOP_OAUTH2_FIXTURE": "1"})
            # Distinct FastAPI apps are separate provider Pod stand-ins, sharing
            # only the object-store double. No shared in-process session dictionary.
            clients = [
                TestClient(producer.make_app("image"), headers={
                    "X-API-Key": "test-browser", "Authorization": "Bearer actor-a",
                })
                for _ in range(4)
            ]
            other = TestClient(producer.make_app("image"), headers={
                "X-API-Key": "test-browser", "Authorization": "Bearer actor-b",
            })
            forged = TestClient(producer.make_app("image"), headers={
                "X-API-Key": "test-browser", "X-User-Id": "actor-a",
            })

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "clip.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=blue:s=64x64:r=25:d=0.64",
                    "-c:v", "mpeg4", "-threads", "1", str(path),
                ],
                check=True, timeout=15,
            )
            video = path.read_bytes()
        rid = str(uuid4())
        api = "/api/image2cad/v1/video/"

        def upload(client, raw=video, request_id=rid):
            return client.post(
                api + "upload", data={"requestId": request_id},
                files={"file": ("clip.mp4", raw, "video/mp4")},
            ).json()

        def post(client, route, body):
            return client.post(api + route, json=body).json()

        barrier = Barrier(2)
        suffix = "/" + rid + ".json"
        self.store.before_put = lambda key: barrier.wait(timeout=15) if key.endswith(suffix) else None
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(upload, clients[0])
            second = executor.submit(upload, clients[1])
            uploaded, same_upload = first.result(), second.result()
        self.store.before_put = lambda _: None
        self.assertEqual(uploaded["code"], 0, uploaded)
        self.assertEqual(same_upload, uploaded)
        data = uploaded["data"]
        self.assertEqual(data["framePtsUs"], list(range(0, 640000, 40000)))
        self.assertEqual(upload(clients[1]), uploaded)
        self.assertEqual(upload(clients[1], video + b"x")["code"], 409)
        # requestId is scoped to the verified actor, not a browser-selected NT.
        second_owner = upload(other)
        self.assertEqual(second_owner["code"], 0, second_owner)
        self.assertNotEqual(second_owner["data"]["videoId"], data["videoId"])

        point = [{"x": 0.5, "y": 0.5, "positive": True}]
        prompts = [{"frameIndex": 0, "points": point}, {"frameIndex": 2, "points": point}]
        segment = {"videoId": data["videoId"], "frameIndex": 2, "prompts": prompts}
        hit = post(clients[1], "segment", segment)
        self.assertEqual(hit["code"], 0, hit)
        self.assertEqual(hit["data"]["mask"]["frameIndex"], 2)
        self.assertEqual(hit["data"]["mask"]["ptsUs"], 80000)
        self.assertEqual(post(clients[3], "segment", segment), hit)
        self.assertEqual(post(other, "segment", segment)["code"], 410)
        denied = forged.post(api + "segment", json=segment)
        self.assertEqual((denied.status_code, denied.json()["code"]), (403, 403))
        denied = forged.post(api + "segment", json=segment, headers={"Authorization": "Bearer fabricated"})
        self.assertEqual((denied.status_code, denied.json()["code"]), (403, 403))
        for invalid in (
            {**segment, "frameIndex": 1},
            {**segment, "prompts": list(reversed(prompts))},
            {**segment, "prompts": [prompts[0], prompts[0]]},
            {**segment, "prompts": [{"frameIndex": 2, "points": [{"x":0.5,"y":0.5,"positive":False}]}]},
            {**segment, "prompts": [{"frameIndex": 16, "points": point}]},
            {**segment, "prompts": []},
        ):
            self.assertEqual(post(clients[1], "segment", invalid)["code"], 422)
        track = {"requestId": str(uuid4()), "videoId": data["videoId"], "prompts": prompts}
        # Force both independent replicas to reach the conditional publication
        # of the same request receipt. A single committed result is observable.
        barrier = Barrier(2)
        receipt_suffix = "/requests/" + track["requestId"] + ".json"
        self.store.before_put = lambda key: barrier.wait(timeout=10) if key.endswith(receipt_suffix) else None
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(post, clients[2], "propagate", track)
            second = executor.submit(post, clients[3], "propagate", track)
            output, replay = first.result(), second.result()
        self.store.before_put = lambda _: None
        self.assertEqual(output["code"], 0, output)
        self.assertEqual(replay, output)
        self.assertEqual([m["ptsUs"] for m in output["data"]["selected"]], data["framePtsUs"])
        self.assertTrue(producer.uuid_ok(output["data"]["propagationId"]))
        preview_body = {"videoId": data["videoId"], "propagationId": output["data"]["propagationId"]}
        result2 = clients[3].post(api + "preview", json=preview_body)
        self.assertEqual(result2.headers["content-type"], "video/mp4")
        self.assertEqual(result2.content[4:8], b"ftyp")
        self.assertEqual(post(other, "preview", preview_body)["code"], 410)
        self.assertEqual(forged.post(api + "preview", json=preview_body).status_code, 403)
        self.assertEqual(post(clients[0], "propagate", track), output)
        changed = [{"frameIndex": 3, "points": point}]
        self.assertEqual(post(clients[0], "propagate", {**track, "prompts": changed})["code"], 409)
        # A later prompt edit and new propagation do not invalidate the old
        # immutable result. Client owns the visible snapshot, not the provider.
        next_result = post(clients[1], "propagate", {**track, "requestId": str(uuid4()), "prompts": changed})
        self.assertEqual(next_result["code"], 0, next_result)
        self.assertNotEqual(next_result["data"]["propagationId"], preview_body["propagationId"])
        self.assertEqual(clients[2].post(api + "preview", json=preview_body).content, result2.content)

        # A failure after immutable output writes but before receipt publication
        # leaves no visible orphan; the same request can safely retry.
        failed = {**track, "requestId": str(uuid4())}
        def fail_receipt(key):
            if key.endswith("/requests/" + failed["requestId"] + ".json"):
                raise ClientError({"Error":{"Code":"ServiceUnavailable"}}, "PutObject")
        self.store.before_put = fail_receipt
        before = set(self.store.data)
        self.assertEqual(post(clients[0], "propagate", failed)["code"], 503)
        self.store.before_put = lambda _: None
        orphan = next(k.rsplit("/", 1)[-1].removesuffix(".json")
                      for k in set(self.store.data) - before if "/results/" in k)
        self.assertEqual(post(clients[1], "preview", {**preview_body, "propagationId": orphan})["code"], 404)
        self.assertEqual(post(clients[3], "propagate", failed)["code"], 0)

        # A freshly constructed provider app after publication stands in for a
        # cold Pod restart; it must read only the shared immutable result.
        with patch.object(producer, "fixture_video_verifier", return_value=verify):
            restarted = TestClient(producer.make_app("image"), headers={
                "X-API-Key": "test-browser", "Authorization": "Bearer actor-a",
            })
        self.assertEqual(restarted.post(api + "preview", json=preview_body).content, result2.content)
        self.assertEqual(post(restarted, "propagate", track), output)
        class AlmostExpired(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(minutes=59)
        with patch.object(producer, "datetime", AlmostExpired):
            self.assertEqual(post(restarted, "propagate", track), output)
            self.assertEqual(post(restarted, "propagate", {**track, "requestId": str(uuid4())})["code"], 410)
        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(minutes=61)
        with patch.object(producer, "datetime", Later):
            self.assertEqual(upload(clients[3])["code"], 410)
            self.assertEqual(post(clients[1], "preview", preview_body)["code"], 410)
            self.assertEqual(post(clients[1], "segment", segment)["code"], 410)
            self.assertEqual(post(clients[2], "propagate", track)["code"], 410)
        selected=output["data"]["selected"]
        frames=[base64.b64decode(v["imageBase64"],validate=True) for v in selected]
        self.assertTrue(all(v["imageContentType"]=="image/png" for v in selected))
        # Real selected RGB content, independently decoded from the source, not overlay.
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/"clip.mp4"
            source.write_bytes(video)
            decoded=subprocess.check_output(["ffmpeg","-v","error","-i",str(source),
                "-map","0:v:0","-pix_fmt","rgb24","-threads","1","-f","rawvideo","pipe:1"],timeout=20)
        size=data["width"]*data["height"]*3
        for v,raw_frame in zip(selected,frames,strict=True):
            with Image.open(io.BytesIO(raw_frame)) as im:
                self.assertEqual(im.size,(data["width"],data["height"]))
                self.assertEqual(im.tobytes(),decoded[v["frameIndex"]*size:(v["frameIndex"]+1)*size])
        selection = {"propagationId": output["data"]["propagationId"],
                     "width": data["width"], "height": data["height"], "frameCount": data["frameCount"],
                     "views":[{"frameIndex":v["frameIndex"],"ptsUs":v["ptsUs"],"maskBase64":v["maskBase64"],
                               "mediaSha256":producer.digest(raw)} for v,raw in zip(selected,frames,strict=True)]}
        def formal_generation(sel):
            fields=[("requestId",(None,str(uuid4()))),("name",(None,"Synthetic")),("sourceType",(None,"video")),
                    ("selection",("blob",json.dumps(sel),"application/json"))]
            fields.extend(("file",(f"{i}.png",raw,"image/png")) for i,raw in enumerate(frames))
            body=httpx.Request("POST","https://example.invalid/api/workbench/v1/job/create",files=fields)
            raw=body.read()
            parser=MultipartInput(body.headers["Content-Type"])
            try:
                for i in range(0,len(raw),113):
                    parser.feed(raw[i:i+113])
                parser.finish()
                packed,_,meta=pack_multi_image(parser.meta,parser.files,None)
                try:
                    producer.validate_multi_image_fixture(packed.read(),meta.selection_raw,video=True)
                    packed.seek(0)
                    with ZipFile(packed) as archive:
                        self.assertEqual([archive.read(n) for n in archive.namelist()],frames)
                finally:
                    packed.close()
                return True
            finally:
                parser.close()
        self.assertTrue(formal_generation(selection))
        tampered=deepcopy(selection)
        tampered["views"][1]["ptsUs"]=tampered["views"][0]["ptsUs"]
        with self.assertRaises(HTTPException) as error:
            formal_generation(tampered)
        self.assertEqual(error.exception.status_code,422)
        # Simulate an independently advanced wall clock without editing stored artifacts.
        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(minutes=61)
        with patch.object(producer, "datetime", Later):
            self.assertEqual(upload(other)["code"], 410)


    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_video_preview_decoding_and_insufficient_frames(self):
        client = self.setup_app("image")
        api = "/api/image2cad/v1/video/"
        prompts = [{"frameIndex": 0, "points": [{"x": 0.2, "y": 0.2, "positive": True}]}]
        for frames in (15, 40):
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "clip.mp4"
                subprocess.run(
                    [
                        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        f"color=c=red:s=32x32:r=25:d={frames / 25}",
                        "-c:v", "mpeg4", "-threads", "1", str(path),
                    ],
                    check=True, timeout=15,
                )
                raw = path.read_bytes()
            upload = client.post(api + "upload", data={"requestId": str(uuid4())},
                                 files={"file": ("clip.mp4", raw, "video/mp4")}).json()
            self.assertEqual(upload["code"], 0, upload)
            session = upload["data"]
            self.assertEqual(session["frameCount"], frames)
            result = client.post(api + "propagate", json={
                "requestId": str(uuid4()), "videoId": session["videoId"], "prompts": prompts,
            }).json()
            self.assertEqual(result["code"], 0, result)
            tracked = result["data"]
            self.assertEqual(tracked["canGenerate"], frames >= 16)
            if frames < 16:
                self.assertEqual(tracked["selected"], [])
                self.assertEqual(tracked["reasonCode"], "INSUFFICIENT_VALID_FRAMES")
            else:
                self.assertEqual(len({f["frameIndex"] for f in tracked["selected"]}), 16)
                self.assertEqual(tracked["selected"][0]["frameIndex"], 0)
                self.assertEqual(tracked["selected"][-1]["frameIndex"], frames - 1)
            body = {"videoId": session["videoId"], "propagationId": tracked["propagationId"]}
            playable = client.post(api + "preview", json=body)
            self.assertEqual(playable.status_code, 200)
            self.assertEqual(playable.headers["content-type"], "video/mp4")
            self.assertEqual(playable.content[4:8], b"ftyp")
            self.assertLessEqual(len(playable.content), producer.MAX_PREVIEW_BYTES)
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "preview.mp4"
                path.write_bytes(playable.content)
                probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,pix_fmt,nb_frames,duration", "-of", "json", str(path)],
                    check=True, timeout=10, capture_output=True)
                stream = json.loads(probe.stdout)["streams"][0]
                self.assertEqual(stream["codec_name"], "h264")
                self.assertEqual(stream["pix_fmt"], "yuv420p")
                self.assertEqual(int(stream["nb_frames"]), frames)
                self.assertAlmostEqual(float(stream["duration"]), frames / 25, places=2)
                subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
                               check=True, timeout=10)
            self.assertEqual(client.post(api + "preview", json={**body, "count": 1}).json()["code"], 422)
            self.assertEqual(client.post(api + "preview", json={**body, "propagationId": str(uuid4())}).json()["code"], 404)
            preview_key = next(k for k in self.store.data if tracked["propagationId"] in k and k.endswith(".mp4"))
            previous = self.store.data.pop(preview_key)
            self.assertEqual(client.post(api + "preview", json=body).json()["code"], 503)
            self.store.data[preview_key] = previous
            self.assertEqual(client.post(api + "preview", json=body).content, playable.content)
            # Genuine encoding failure must not publish a readable result receipt.
            before = set(self.store.data)
            with patch.object(producer.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "ffmpeg")):
                failed = client.post(api + "propagate", json={"requestId": str(uuid4()), "videoId": session["videoId"], "prompts": prompts}).json()
            self.assertEqual(failed["code"], 503)
            self.assertEqual(set(self.store.data), before)



    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_video_preview_preserves_vfr_relative_timestamps(self):
        client = self.setup_app("image")
        api = "/api/image2cad/v1/video/"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "vfr.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=25:d=0.80",
                            "-vf", "setpts=if(lt(N\\,8)\\,N\\,8+(N-8)*2)", "-fps_mode", "vfr",
                            "-c:v", "mpeg4", "-threads", "1", str(path)], check=True, timeout=15)
            raw = path.read_bytes()
            uploaded = client.post(api + "upload", data={"requestId": str(uuid4())},
                                   files={"file": ("clip.mp4", raw, "video/mp4")}).json()
            self.assertEqual(uploaded["code"], 0, uploaded)
            source = uploaded["data"]
            self.assertEqual(source["frameRateMode"], "variable")
            pts = source["framePtsUs"]
            self.assertGreaterEqual(len(pts), 16)
            self.assertGreater(len(set(b-a for a,b in zip(pts, pts[1:]))), 1)
            response = client.post(api + "propagate", json={"requestId": str(uuid4()),
                                   "videoId": source["videoId"], "prompts": [{"frameIndex":0,"points":[{"x":.5,"y":.5,"positive":True}]}]}).json()
            self.assertEqual(response["code"], 0, response)
            preview_body = {"videoId": source["videoId"], "propagationId": response["data"]["propagationId"]}
            playable = client.post(api + "preview", json=preview_body)
            self.assertEqual(playable.headers["content-type"], "video/mp4")
            out = Path(temp) / "preview.mp4"
            out.write_bytes(playable.content)
            probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
                                    "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(out)],
                                   check=True, timeout=10, capture_output=True)
            displayed = [round(float(x["best_effort_timestamp_time"]) * 1_000_000) for x in json.loads(probe.stdout)["frames"]]
            self.assertEqual([x - displayed[0] for x in displayed], pts)


if __name__ == "__main__":
    unittest.main()
