"""Immutable generated-asset source provenance, independent of editable model files."""

from alembic import op

revision = "0017_asset_source_material"
down_revision = "0016_media_limits"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(r"""
    CREATE FUNCTION workbench.valid_source_material(v jsonb, aid uuid) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
    DECLARE f jsonb; n integer:=0; total bigint:=0; b bigint; ext text; k text;
    BEGIN
      IF jsonb_typeof(v)<>'object' OR jsonb_typeof(v->'type') IS DISTINCT FROM 'string' THEN RETURN false; END IF;
      IF v->>'type'='text' THEN
        RETURN v ?& ARRAY['type','prompt'] AND (v - ARRAY['type','prompt'])='{}'::jsonb
          AND jsonb_typeof(v->'prompt')='string' AND length(btrim(v->>'prompt')) BETWEEN 1 AND 32000;
      END IF;
      IF v->>'type'<>'image' OR NOT (v ?& ARRAY['type','files']) OR (v - ARRAY['type','files'])<>'{}'::jsonb
        OR jsonb_typeof(v->'files') IS DISTINCT FROM 'array' THEN RETURN false; END IF;
      IF jsonb_array_length(v->'files') NOT BETWEEN 1 AND 8 THEN RETURN false; END IF;
      FOR f IN SELECT value FROM jsonb_array_elements(v->'files') LOOP
        IF jsonb_typeof(f)<>'object' OR NOT (f ?& ARRAY['key','bytes','sha256','contentType','etag'])
           OR (f - ARRAY['key','bytes','sha256','contentType','etag'])<>'{}'::jsonb
           OR jsonb_typeof(f->'bytes') IS DISTINCT FROM 'number' OR (f->>'bytes') !~ '^[0-9]{1,8}$'
           OR jsonb_typeof(f->'sha256') IS DISTINCT FROM 'string' OR (f->>'sha256') !~ '^[a-f0-9]{64}$'
           OR jsonb_typeof(f->'etag') IS DISTINCT FROM 'string' OR length(f->>'etag') NOT BETWEEN 1 AND 256
           OR jsonb_typeof(f->'key') IS DISTINCT FROM 'string' OR NOT workbench.safe_key(f->>'key')
           OR jsonb_typeof(f->'contentType') IS DISTINCT FROM 'string' THEN RETURN false; END IF;
        b:=(f->>'bytes')::bigint; IF b NOT BETWEEN 1 AND 20000000 THEN RETURN false; END IF;
        total:=total+b; IF total>104857600 THEN RETURN false; END IF;
        ext:=CASE f->>'contentType' WHEN 'image/jpeg' THEN 'jpg' WHEN 'image/png' THEN 'png' ELSE NULL END;
        IF ext IS NULL THEN RETURN false; END IF;
        k:=f->>'key';
        IF k !~ ('/assets/'||aid::text||'/candidate/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}/source/'||lpad(n::text,3,'0')||'\.'||ext||'$') THEN RETURN false; END IF;
        n:=n+1;
      END LOOP;
      RETURN true;
    END; $$
    """)
    op.execute("""
    ALTER TABLE workbench.assets ADD COLUMN source_material jsonb,
      ADD CONSTRAINT assets_source_material_check CHECK (source_material IS NULL OR
      (source='ai' AND state<>'staging' AND workbench.valid_source_material(source_material,id) IS TRUE))
    """)
    op.execute("""
    COMMENT ON COLUMN workbench.assets.source_material IS
    'jsonb NULL；不可變生成來源快照；text={type,prompt}（最終確認內容，非對話）；image={type,files:[key,bytes,sha256,contentType,etag]}（原圖依序 1..8，資產私有路徑）；影片、手動匯入、組裝、無可復原歷史來源為 NULL；編輯覆蓋與邏輯刪除保留；廢棄依既有 GC 清理。'
    """)
    # Existing text prompts can be reconstituted faithfully; historical photos
    # may already have been collected by the prior job-input retention policy.
    op.execute("""
    UPDATE workbench.assets a SET source_material=jsonb_build_object('type','text','prompt',j.input_payload->>'prompt')
    FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
    WHERE a.attempt_id=e.id AND a.source='ai' AND a.state IN ('pending_review','saved') AND j.source_type='text'
      AND jsonb_typeof(j.input_payload->'prompt')='string' AND length(btrim(j.input_payload->>'prompt')) BETWEEN 1 AND 32000
    """)


def downgrade():
    raise RuntimeError("Current Workbench source provenance migration is forward-only.")
