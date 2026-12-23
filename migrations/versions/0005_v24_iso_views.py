"""V2.4 adds the optional seventh ISO view without rewriting existing manifests."""

from alembic import op

revision = "0005_v24_iso_views"
down_revision = "0004_v24_callback_core"
branch_labels = None
depends_on = None

LEGACY_VIEWS = "CREATE OR REPLACE FUNCTION workshop.valid_view_keys(v jsonb, m text) RETURNS boolean\nLANGUAGE plpgsql IMMUTABLE AS $$\nDECLARE r text; k text; seen text[]:=ARRAY[m];\nBEGIN\n IF NOT coalesce(jsonb_typeof(v)='object' AND workshop.safe_key(m),false) THEN RETURN false; END IF;\n IF (SELECT count(*) FROM jsonb_object_keys(v))<>6 THEN RETURN false; END IF;\n FOREACH r IN ARRAY ARRAY['front','back','left','right','top','bottom'] LOOP\n   k:=v->>r;\n   IF NOT coalesce(jsonb_typeof(v->r)='string' AND workshop.safe_key(k) AND k<>ALL(seen),false) THEN RETURN false; END IF;\n   seen:=array_append(seen,k);\n END LOOP;\n RETURN true;\nEND $$"
LEGACY_MANIFEST = "-- Manifest representation is map of seven roles; role model for model/archive/assembly JSON.\n-- ETag is opaque conditional-write validator, never a cryptographic hash.\nCREATE OR REPLACE FUNCTION workshop.valid_manifest(v jsonb, m text, views jsonb, fmt text)\nRETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$\nDECLARE r text; d jsonb; n numeric; allowed text; expected_key text;\nBEGIN\n IF NOT coalesce(jsonb_typeof(v)='object' AND workshop.valid_view_keys(views,m),false) THEN RETURN false; END IF;\n IF (SELECT count(*) FROM jsonb_object_keys(v))<>7 THEN RETURN false; END IF;\n FOREACH r IN ARRAY ARRAY['model','front','back','left','right','top','bottom'] LOOP\n   d:=v->r;\n   expected_key:=CASE WHEN r='model' THEN m ELSE views->>r END;\n   allowed:=CASE WHEN r<>'model' THEN 'image/png'\n     WHEN fmt='glb' THEN 'model/gltf-binary'\n     WHEN fmt='urdf' THEN 'application/xml'\n     WHEN fmt='zip' THEN 'application/zip'\n     WHEN fmt='7z' THEN 'application/x-7z-compressed'\n     WHEN fmt='assembly_json' THEN 'application/json' ELSE NULL END;\n   IF NOT coalesce(jsonb_typeof(d)='object' AND d->>'key'=expected_key\n      AND jsonb_typeof(d->'bytes')='number'\n      AND jsonb_typeof(d->'sha256')='string' AND d->>'sha256' ~ '^[a-f0-9]{64}$'\n      AND jsonb_typeof(d->'contentType')='string' AND d->>'contentType'=allowed\n      AND jsonb_typeof(d->'etag')='string' AND length(d->>'etag') BETWEEN 1 AND 256,false) THEN RETURN false; END IF;\n   n:=(d->>'bytes')::numeric;\n   IF n<>trunc(n) OR n<=0 OR n>(CASE WHEN r='model' THEN 33554432 ELSE 8388608 END) THEN RETURN false; END IF;\n END LOOP;\n RETURN true;\nEND $$"
ISO_VIEWS = "CREATE OR REPLACE FUNCTION workshop.valid_view_keys(v jsonb, m text) RETURNS boolean\nLANGUAGE plpgsql IMMUTABLE AS $$\nDECLARE r text; k text; seen text[]:=ARRAY[m]; roles text[]:=ARRAY['front','back','left','right','top','bottom'];\nBEGIN\n IF NOT coalesce(jsonb_typeof(v)='object' AND workshop.safe_key(m),false) THEN RETURN false; END IF;\n IF v ? 'iso' THEN roles:=array_append(roles,'iso'); END IF;\n IF (SELECT count(*) FROM jsonb_object_keys(v))<>cardinality(roles) THEN RETURN false; END IF;\n FOREACH r IN ARRAY roles LOOP\n   k:=v->>r;\n   IF NOT coalesce(jsonb_typeof(v->r)='string' AND workshop.safe_key(k) AND k<>ALL(seen),false) THEN RETURN false; END IF;\n   seen:=array_append(seen,k);\n END LOOP;\n RETURN true;\nEND $$"
ISO_MANIFEST = "-- Manifest representation is map of seven or eight roles; role model for model/archive/assembly JSON.\n-- ETag is opaque conditional-write validator, never a cryptographic hash.\nCREATE OR REPLACE FUNCTION workshop.valid_manifest(v jsonb, m text, views jsonb, fmt text)\nRETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$\nDECLARE r text; d jsonb; n numeric; allowed text; expected_key text; roles text[]:=ARRAY['model','front','back','left','right','top','bottom'];\nBEGIN\n IF NOT coalesce(jsonb_typeof(v)='object' AND workshop.valid_view_keys(views,m),false) THEN RETURN false; END IF;\n IF views ? 'iso' THEN roles:=array_append(roles,'iso'); END IF;\n IF (SELECT count(*) FROM jsonb_object_keys(v))<>cardinality(roles) THEN RETURN false; END IF;\n FOREACH r IN ARRAY roles LOOP\n   d:=v->r;\n   expected_key:=CASE WHEN r='model' THEN m ELSE views->>r END;\n   allowed:=CASE WHEN r<>'model' THEN 'image/png'\n     WHEN fmt='glb' THEN 'model/gltf-binary'\n     WHEN fmt='urdf' THEN 'application/xml'\n     WHEN fmt='zip' THEN 'application/zip'\n     WHEN fmt='7z' THEN 'application/x-7z-compressed'\n     WHEN fmt='assembly_json' THEN 'application/json' ELSE NULL END;\n   IF NOT coalesce(jsonb_typeof(d)='object' AND d->>'key'=expected_key\n      AND jsonb_typeof(d->'bytes')='number'\n      AND jsonb_typeof(d->'sha256')='string' AND d->>'sha256' ~ '^[a-f0-9]{64}$'\n      AND jsonb_typeof(d->'contentType')='string' AND d->>'contentType'=allowed\n      AND jsonb_typeof(d->'etag')='string' AND length(d->>'etag') BETWEEN 1 AND 256,false) THEN RETURN false; END IF;\n   n:=(d->>'bytes')::numeric;\n   IF n<>trunc(n) OR n<=0 OR n>(CASE WHEN r='model' THEN 33554432 ELSE 8388608 END) THEN RETURN false; END IF;\n END LOOP;\n RETURN true;\nEND $$"


def upgrade():
    op.execute(ISO_VIEWS)
    op.execute(ISO_MANIFEST)


def downgrade():
    # Never rewrite or lose real ISO assets during downgrade. Check while
    # preventing concurrent writes to the asset tables and operation ledger.
    # A candidate prefix may already contain ISO bytes before its target manifest
    # becomes durable. Conservatively require all writes and failed-prefix GC
    # to finish, even if the previous committed manifest had only six views.
    op.execute(
        "LOCK TABLE workshop.assets, workshop.robot_library_assets, "
        "workshop.asset_write_ops IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT 1 FROM workshop.assets WHERE preview_keys ? 'iso')
        OR EXISTS(SELECT 1 FROM workshop.robot_library_assets WHERE preview_keys ? 'iso')
        OR EXISTS(SELECT 1 FROM workshop.asset_write_ops
                  WHERE previous_manifest ? 'iso' OR target_manifest ? 'iso'
                     OR finished_at IS NULL OR (state='failed' AND gc_done_at IS NULL)) THEN
            RAISE EXCEPTION 'Cannot downgrade while ISO preview manifests exist';
        END IF;
    END $$""")
    op.execute(LEGACY_VIEWS)
    op.execute(LEGACY_MANIFEST)
