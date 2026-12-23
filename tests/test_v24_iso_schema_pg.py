"""Validate the PostgreSQL six/seven-view manifest constraints after real migration."""

import hashlib
import json

import psycopg
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn  # pytest fixture, loopback disposable DB only

from workshop_api.preview_views import ORTHOGONAL_VIEWS, PREVIEW_VIEWS


def _descriptors(names):
    model = "private/asset/model.glb"
    keys = {v: f"private/asset/previews/{v}.png" for v in names}
    manifest = {
        role: dict(
            key=key,
            bytes=100,
            sha256=hashlib.sha256(key.encode()).hexdigest(),
            contentType="model/gltf-binary" if role == "model" else "image/png",
            etag="synthetic",
        )
        for role, key in dict(model=model, **keys).items()
    }
    return model, keys, manifest


def test_iso_view_constraints_real_postgres(dsn):
    alembic(dsn, "upgrade", "head")
    with psycopg.connect(dsn) as conn:
        for names in (ORTHOGONAL_VIEWS, PREVIEW_VIEWS):
            model, keys, manifest = _descriptors(names)

            def check(ks, mf):
                return conn.execute(
                    "SELECT workshop.valid_view_keys(%s::jsonb,%s), "
                    "workshop.valid_manifest(%s::jsonb,%s,%s::jsonb,'glb')",
                    (json.dumps(ks), model, json.dumps(mf), model, json.dumps(ks)),
                ).fetchone()

            assert check(keys, manifest) == (True, True)
            assert check(dict(keys, front=keys["back"]), manifest) == (False, False)
            assert check(dict(keys, unknown="private/unknown.png"), manifest) == (False, False)
            assert check(
                keys, dict(manifest, front=dict(manifest["front"], bytes=8388609))
            ) == (True, False)
            bad = dict(manifest)
            del bad[names[-1]]
            assert check(keys, bad) == (True, False)
