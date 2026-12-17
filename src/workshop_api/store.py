"""Project document with one writer per project. Dev uses SQLite and local objects."""

import io
import json
import logging
import os
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

from fastapi import HTTPException

ROOT = Path(os.getenv("DATA_ROOT", ".local"))
ROOT.mkdir(exist_ok=True, parents=True)
DSN = os.getenv("DATABASE_URL")
bucket = os.getenv("MINIO_BUCKET", "robotic-workshop")
objects = None


class StorageUnavailable(Exception):
    """A storage service couldn't complete the request."""


if os.getenv("MINIO_ENDPOINT"):
    from minio import Minio

    http_client = None
    if ca_bundle := os.getenv("MINIO_CA_BUNDLE"):
        from urllib3 import PoolManager

        http_client = PoolManager(cert_reqs="CERT_REQUIRED", ca_certs=ca_bundle)
    objects = Minio(
        os.environ["MINIO_ENDPOINT"],
        access_key=os.environ["MINIO_ACCESS_KEY"],
        secret_key=os.environ["MINIO_SECRET_KEY"],
        secure=True,
        http_client=http_client,
    )
if os.getenv("LOCAL_DEMO") != "1" and (not DSN or not objects):
    raise RuntimeError("Configure PostgreSQL and private MinIO or enable isolated local demo")


# Each writer creates immutable objects under fresh, server-assigned IDs.
_candidates = ContextVar("project_candidates", default=None)

_PG_SCHEMA_LOCK = Lock()
_PG_SCHEMA_READY = set()
_PG_ADVISORY_KEY = 723812641105
_SCHEMA = "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, body TEXT NOT NULL)"


def ensure_postgres_schema(dsn, connect):
    cache_key = (os.getpid(), dsn)
    if cache_key in _PG_SCHEMA_READY:
        return
    with _PG_SCHEMA_LOCK:
        if cache_key in _PG_SCHEMA_READY:
            return
        # PostgreSQL's IF NOT EXISTS alone can race another process creating the table.
        # A session advisory lock is released when this separate connection closes.
        with connect(dsn, autocommit=True) as schema:
            schema.execute("SELECT pg_advisory_lock(%s)", (_PG_ADVISORY_KEY,))
            if schema.execute("SELECT to_regclass('projects')").fetchone()[0] is None:
                schema.execute(_SCHEMA)
        _PG_SCHEMA_READY.add(cache_key)


def invalidate_postgres_schema(dsn):
    with _PG_SCHEMA_LOCK:
        _PG_SCHEMA_READY.discard((os.getpid(), dsn))


@contextmanager
def project(key, expected=None, *, generation_only=False):
    if generation_only and expected is not None:
        raise ValueError("Choose an asset revision or a job-only transaction, not both.")
    writer = generation_only or expected is not None
    dsn = DSN
    transient_db_errors = ()
    if dsn:
        import psycopg

        transient_db_errors = (psycopg.OperationalError, psycopg.errors.UndefinedTable)
        try:
            ensure_postgres_schema(dsn, psycopg.connect)
            db = psycopg.connect(dsn)
        except transient_db_errors:
            raise StorageUnavailable from None
    else:
        db = sqlite3.connect(ROOT / "state.sqlite", timeout=10)
    candidates = [] if writer else None
    token = _candidates.set(candidates)
    committing = False
    try:
        if not dsn:
            db.execute("BEGIN IMMEDIATE" if writer else "BEGIN")
            db.execute(_SCHEMA)

        def run(sql, *args):
            return db.execute(sql.replace("?", "%s") if dsn else sql, args)

        blank = {"revision": 0, "assets": [], "nodes": [], "undo": [], "redo": []}
        if writer:
            run(
                "INSERT INTO projects(id,body) VALUES (?,?) ON CONFLICT(id) DO NOTHING",
                key,
                json.dumps(blank),
            )
        row = run(
            "SELECT body FROM projects WHERE id=?" + (" FOR UPDATE" if dsn and writer else ""),
            key,
        ).fetchone()
        state = json.loads(row[0]) if row else blank
        if expected is not None and expected != state["revision"]:
            raise HTTPException(409, "The project has changed. Refresh before saving.")
        yield state
        if writer:
            if not generation_only:
                state["revision"] += 1
            run(
                "UPDATE projects SET body=? WHERE id=?",
                json.dumps(state, allow_nan=False),
                key,
            )
        committing = True
        db.commit()
    except Exception as exc:
        if dsn and getattr(exc, "sqlstate", None) == "42P01":
            invalidate_postgres_schema(dsn)
        try:
            db.rollback()
        except Exception:
            logging.getLogger(__name__).warning("Database transaction rollback failed")
        # An interrupted COMMIT may have succeeded on the server.
        if not committing:
            for name in candidates or []:
                try:
                    remove(name)
                except Exception:
                    logging.getLogger(__name__).warning("Candidate cleanup failed")
        if isinstance(exc, transient_db_errors):
            raise StorageUnavailable from None
        raise
    finally:
        _candidates.reset(token)
        db.close()


@contextmanager
def staging_objects():
    """Track immutable object writes outside the database writer lock."""
    candidates = []
    token = _candidates.set(candidates)
    try:
        yield candidates
    except Exception:
        for name in candidates:
            try:
                remove(name)
            except Exception:
                logging.getLogger(__name__).warning("Candidate cleanup failed")
        raise
    finally:
        _candidates.reset(token)


@contextmanager
def object_io():
    from minio.error import MinioException
    from urllib3.exceptions import HTTPError

    try:
        yield
    except (MinioException, HTTPError, OSError) as exc:
        if getattr(exc, "code", None) == "NoSuchKey":
            raise FileNotFoundError from None
        raise StorageUnavailable from None


def put(key, data, mime="model/gltf-binary"):
    candidates = _candidates.get()
    if candidates is not None:
        candidates.append(key)
    if objects:
        with object_io():
            objects.put_object(bucket, key, io.BytesIO(data), len(data), content_type=mime)
    else:
        path = ROOT / key
        path.parent.mkdir(exist_ok=True, parents=True)
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        try:
            tmp.write_bytes(data)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def get(key):
    if not objects:
        return (ROOT / key).read_bytes()
    with object_io():
        response = objects.get_object(bucket, key)
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()


def remove(key):
    if objects:
        with object_io():
            objects.remove_object(bucket, key)
    else:
        (ROOT / key).unlink(missing_ok=True)
