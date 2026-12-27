"""Validate the PostgreSQL six/seven-view manifest constraints after real migration."""

import hashlib
import json
from uuid import uuid4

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
                    "SELECT workbench.valid_view_keys(%s::jsonb,%s), "
                    "workbench.valid_manifest(%s::jsonb,%s,%s::jsonb,'glb')",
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


def test_iso_downgrade_refuses_historical_and_uncommitted_operation_evidence(dsn):
    alembic(dsn, "upgrade", "0011_admin_readonly_bypass")
    model, keys, six = _descriptors(ORTHOGONAL_VIEWS)
    _, _, seven = _descriptors(PREVIEW_VIEWS)
    asset, operation = uuid4(), uuid4()
    with psycopg.connect(dsn) as conn:
        workspace = conn.execute(
            "INSERT INTO workshop.team_workspaces(official_team_id,team_name,roster_revision) "
            "VALUES ('ISO-Test','ISO-Test',0) RETURNING id"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO workshop.assets(id,workspace_id,created_by,name,source,kind,format,state,"
            "bucket,model_key,preview_keys,file_manifest) "
            "VALUES(%s,%s,'test','SINGLE-ISO','upload','single','glb','saved','bucket',%s,%s::jsonb,%s::jsonb)",
            (asset, workspace, model, json.dumps(keys), json.dumps(six)),
        )
        conn.execute(
            "INSERT INTO workshop.asset_write_ops(id,asset_id,request_id,requested_by,request_fingerprint,"
            "state,previous_revision,previous_manifest,target_manifest,staging_map,finished_at) "
            "VALUES(%s,%s,%s,'test',%s,'done',0,%s::jsonb,%s::jsonb,'{}',clock_timestamp())",
            (operation, asset, uuid4(), "a" * 64, json.dumps(seven), json.dumps(six)),
        )
    target = "0004_v24_callback_core"

    def refusal():
        result = alembic(dsn, "downgrade", target, ok=False)
        assert result.returncode != 0
        assert "Cannot downgrade while ISO preview manifests exist" in result.stderr

    refusal()  # previous manifest has ISO; current saved asset does not.
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE workshop.asset_write_ops SET previous_manifest=%s::jsonb,"
            "target_manifest=%s::jsonb WHERE id=%s",
            (json.dumps(six), json.dumps(seven), operation),
        )
    refusal()  # target operation evidence contains ISO.
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE workshop.asset_write_ops SET target_manifest='{}',state='writing',"
            "finished_at=NULL WHERE id=%s",
            (operation,),
        )
    refusal()  # in-flight candidate prefix could contain ISO, before durable target manifest.
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE workshop.asset_write_ops SET state='failed',finished_at=clock_timestamp(),"
            "error_code='TEST',error_message='TEST' WHERE id=%s",
            (operation,),
        )
    refusal()  # uncollected failed candidate with no durable target manifest.
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE workshop.asset_write_ops SET gc_after=finished_at,gc_done_at=clock_timestamp() "
            "WHERE id=%s",
            (operation,),
        )
    alembic(dsn, "downgrade", target)
