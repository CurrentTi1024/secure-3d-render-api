"""Synthetic producer helper; real job and object path, no real AI or SSO."""
import base64
import hashlib
import io
import json
from uuid import UUID, uuid4

import httpx
from anyio import to_thread
from sqlalchemy import text
from test_v23_generation_pg import FakeProvider, due_now, png

from workshop_api.receipt_worker import GenerationV23Worker


class BoxProvider(FakeProvider):
    def __init__(self, store, renderer, source):
        super().__init__(store)
        self.renderer = renderer
        self.source = source

    async def receipt(self, request_id, source_type):
        if self.next != "succeeded":
            return await super().receipt(request_id, source_type)
        payload = self.payloads[request_id]
        output = payload["output"]
        views = await to_thread.run_sync(lambda: self.renderer.call(
            "preview-views", {"asset": self.source}, nodes=[
                {"id": "asset", "asset": "asset", "position": [0, 0, 0],
                 "rotation": [0, 0, 0], "scale": [1, 1, 1]}
            ], rigs=[], interactionProxy=True))
        files = []
        content = [(output["modelKey"], "model/gltf-binary", self.source)]
        content += [(key, "image/png", base64.b64decode(views["views"][name]))
                    for name, key in output["views"].items()]
        for key, mime, raw in content:
            digest = hashlib.sha256(raw).hexdigest()
            await self.store.put_file(output["bucket"], key, io.BytesIO(raw),
                                      mime, digest, len(raw))
            files.append(dict(key=key, bytes=len(raw), sha256=digest, contentType=mime))
        return {"requestId": request_id, "state": "succeeded", "files": files}


async def create_generated_box(app, db, generation, store, renderer, source, headers, *,
                               source_type="image", name="Generated audit box"):
    # This helper is only invoked by explicitly disposable isolated tests. The
    # V2.4 additive migration initializes a production-safe admission pause; set
    # synthetic fixture runtime to a known non-throttled profile as existing PG tests do.
    async with db.transaction() as session:
        await session.execute(text("""UPDATE workbench.job_runtime_config
          SET max_active=10,max_starts=100,worker_max_active=10,
              rate_paused_until=NULL,admission_timestamps='[]'::jsonb"""))
    provider = BoxProvider(store, renderer, source)
    worker = GenerationV23Worker(generation, provider,
        scope="text" if source_type == "text" else "image_video")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        if source_type == "text":
            response = await client.post("/api/workbench/v1/job/text-create", headers=headers, json={
                "requestId": str(uuid4()), "name": name, "prompt": "synthetic cabinet"
            })
        else:
            assert source_type == "image"
            media = png((2, 2), "RGB")
            selection = {"width": 2, "height": 2,
                         "maskBase64": base64.b64encode(png((2, 2), "L")).decode()}
            response = await client.post("/api/workbench/v1/job/create", headers=headers, files=[
                ("requestId", (None, str(uuid4()))), ("name", (None, name)),
                ("sourceType", (None, "image")),
                ("mediaSha256", (None, hashlib.sha256(media).hexdigest())),
                ("selection", (None, json.dumps(selection), "application/json")),
                ("file", ("source.png", media, "image/png")),
            ])
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        job = UUID(response.json()["data"]["jobId"])
        assert await worker.tick()
        await due_now(db, job)
        assert await worker.tick()
        provider.next = "succeeded"
        await due_now(db, job)
        assert await worker.tick()
        response = await client.post("/api/workbench/v1/job/decide", headers=headers, json={
            "jobId": str(job), "attemptNo": 1, "requestId": str(uuid4()),
            "action": "save", "name": name,
        })
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        return response.json()["data"]["assetId"]
