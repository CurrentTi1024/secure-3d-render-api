"""Project document with one writer per project. Dev uses SQLite and local objects."""

import io
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

ROOT = Path(os.getenv("DATA_ROOT", ".local"))
ROOT.mkdir(exist_ok=True, parents=True)
DSN = os.getenv("DATABASE_URL")
bucket = os.getenv("MINIO_BUCKET", "robotic-workshop")
objects = None
if os.getenv("MINIO_ENDPOINT"):
    from minio import Minio

    objects = Minio(
        os.environ["MINIO_ENDPOINT"],
        access_key=os.environ["MINIO_ACCESS_KEY"],
        secret_key=os.environ["MINIO_SECRET_KEY"],
        secure=True,
    )
if os.getenv("LOCAL_DEMO") != "1" and (not DSN or not objects):
    raise RuntimeError(
        "Configure PostgreSQL and private MinIO or enable isolated local demo"
    )


@contextmanager
def project(key, expected=None):
    if DSN:
        import psycopg

        db = psycopg.connect(DSN)
    else:
        db = sqlite3.connect(ROOT / "state.sqlite", timeout=10)
    try:
        if not DSN:
            db.execute("BEGIN IMMEDIATE" if expected is not None else "BEGIN")
        db.execute(
            "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, body TEXT NOT NULL)"
        )

        def run(sql, *args):
            return db.execute(sql.replace("?", "%s") if DSN else sql, args)

        blank = {"revision": 0, "assets": [], "nodes": [], "undo": [], "redo": []}
        if expected is not None:
            run(
                "INSERT INTO projects(id,body) VALUES (?,?) ON CONFLICT(id) DO NOTHING",
                key,
                json.dumps(blank),
            )
        row = run(
            "SELECT body FROM projects WHERE id=?"
            + (" FOR UPDATE" if DSN and expected is not None else ""),
            key,
        ).fetchone()
        state = json.loads(row[0]) if row else blank
        if expected is not None and expected != state["revision"]:
            raise HTTPException(409, "场景已变更，请刷新")
        yield state
        if expected is not None:
            state["revision"] += 1
            run(
                "UPDATE projects SET body=? WHERE id=?",
                json.dumps(state, allow_nan=False),
                key,
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def put(key, data, mime="model/gltf-binary"):
    if objects:
        objects.put_object(bucket, key, io.BytesIO(data), len(data), content_type=mime)
    else:
        path = ROOT / key
        path.parent.mkdir(exist_ok=True, parents=True)
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)


def get(key):
    if not objects:
        return (ROOT / key).read_bytes()
    response = objects.get_object(bucket, key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()
