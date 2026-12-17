import json
import os

import httpx
from fastapi import HTTPException

TOKEN = os.environ["WORKER_TOKEN"]
URL = os.getenv("RENDER_URL", "http://127.0.0.1:8921")
client = httpx.Client(timeout=45, trust_env=False, headers={"Authorization": "Bearer " + TOKEN})


def worker(op, files=None, **opts):
    try:
        if files:
            if sum(map(len, files.values())) > 64 * 1024**2:
                raise HTTPException(413, "The scene exceeds 64 MiB.")
            r = client.post(
                URL + "/internal/" + op,
                data=None if op in ("urdf", "rig") else {"options": json.dumps(opts)},
                files={k: ("part.glb", v) for k, v in files.items()},
            )
        else:
            r = client.post(URL + "/internal/" + op, json=opts)
    except httpx.HTTPError:
        raise HTTPException(503, "The rendering service is temporarily unavailable.")
    if not r.is_success:
        retry = r.headers.get("Retry-After", "")
        if r.status_code == 503 and retry.isascii() and retry.isdecimal() and len(retry) <= 4:
            raise HTTPException(
                503, "Rendering capacity is busy.", headers={"Retry-After": retry}
            )
        if r.status_code == 422 and "URDF · " in r.text:
            raise HTTPException(422, r.json()["detail"])
        if b"No surface" in r.content:
            raise HTTPException(422, "No surface selected. Try again.")
        raise HTTPException(
            422 if r.status_code == 422 else 503,
            "Unsupported model or scene."
            if r.status_code == 422
            else "The rendering service is temporarily unavailable.",
        )
    return r.content if op in ("resize", "export", "demo", "urdf") else r.json()
