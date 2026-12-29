"""Raise the DBA-managed multi-view photo count to 16; retain byte/pixel caps."""

from alembic import op

revision = "0018_multi_image_count"
down_revision = "0017_asset_source_material"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE workbench.common_configs DROP CONSTRAINT common_configs_media_policy_check")
    op.execute("""
        ALTER TABLE workbench.common_configs ADD CONSTRAINT common_configs_media_policy_check
        CHECK (CASE WHEN config_group='workbench_policy' AND
          config_key IN ('image_max_mb','video_max_mb','multi_image_max_count','video_max_seconds') THEN
          CASE WHEN jsonb_typeof(config_value)='number'
              AND (config_value#>>'{}') ~ '^[0-9]+$' AND is_active THEN
            CASE config_key
              WHEN 'image_max_mb' THEN (config_value#>>'{}')::numeric BETWEEN 1 AND 20
              WHEN 'video_max_mb' THEN (config_value#>>'{}')::numeric BETWEEN 1 AND 200
              WHEN 'video_max_seconds' THEN (config_value#>>'{}')::numeric BETWEEN 1 AND 180
              ELSE (config_value#>>'{}')::numeric BETWEEN 2 AND 16
            END
          ELSE false END
        ELSE true END)
    """)
    op.execute("""
        COMMENT ON COLUMN workbench.common_configs.config_value IS
        '依 group/key 定義的 jsonb；robot_library_link={label,url}；workbench_policy:image_max_mb=1..20（預設10），video_max_mb=1..200（預設200），各為十進 MB×1000000 bytes；multi_image_max_count=2..16（預設16），video_max_seconds=1..180（預設180 秒），由 DBA 維護'
    """)

    # Upgrade old 8-photo policy to requested 16; preserve lower DBA overrides.
    op.execute("""
        UPDATE workbench.common_configs
        SET config_value='16'::jsonb, updated_by='migration:multi_image_count',
            updated_at=clock_timestamp()
        WHERE config_group='workbench_policy' AND config_key='multi_image_max_count'
          AND config_value='8'::jsonb
    """)
    op.execute(r"""
    CREATE OR REPLACE FUNCTION workbench.valid_source_material(v jsonb, aid uuid) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
    DECLARE f jsonb; m jsonb; paired boolean:=NULL; n integer:=0; total bigint:=0; b bigint; ext text; k text;
    BEGIN
      IF jsonb_typeof(v)<>'object' OR jsonb_typeof(v->'type') IS DISTINCT FROM 'string' THEN RETURN false; END IF;
      IF v->>'type'='text' THEN
        RETURN v ?& ARRAY['type','prompt'] AND (v - ARRAY['type','prompt'])='{}'::jsonb
          AND jsonb_typeof(v->'prompt')='string' AND length(btrim(v->>'prompt')) BETWEEN 1 AND 32000;
      END IF;
      IF v->>'type'<>'image' OR NOT (v ?& ARRAY['type','files']) OR (v - ARRAY['type','files'])<>'{}'::jsonb
        OR jsonb_typeof(v->'files') IS DISTINCT FROM 'array' THEN RETURN false; END IF;
      IF jsonb_array_length(v->'files') NOT BETWEEN 1 AND 16 THEN RETURN false; END IF;
      FOR f IN SELECT value FROM jsonb_array_elements(v->'files') LOOP
        IF jsonb_typeof(f)<>'object' OR NOT (f ?& ARRAY['key','bytes','sha256','contentType','etag'])
           OR (f - ARRAY['key','bytes','sha256','contentType','etag','mask'])<>'{}'::jsonb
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
        -- All entries use the same provenance shape. Historical image-only
        -- descriptors remain readable; new writes always include final masks.
        IF paired IS NULL THEN paired:=f ? 'mask'; END IF;
        IF paired IS DISTINCT FROM (f ? 'mask') THEN RETURN false; END IF;
        IF paired THEN
          m:=f->'mask';
          IF jsonb_typeof(m) IS DISTINCT FROM 'object' OR NOT (m ?& ARRAY['key','bytes','sha256','contentType','etag'])
            OR (m - ARRAY['key','bytes','sha256','contentType','etag'])<>'{}'::jsonb
            OR jsonb_typeof(m->'bytes') IS DISTINCT FROM 'number' OR (m->>'bytes') !~ '^[0-9]{1,7}$'
            OR jsonb_typeof(m->'sha256') IS DISTINCT FROM 'string' OR (m->>'sha256') !~ '^[a-f0-9]{64}$'
            OR jsonb_typeof(m->'etag') IS DISTINCT FROM 'string' OR length(m->>'etag') NOT BETWEEN 1 AND 256
            OR jsonb_typeof(m->'contentType') IS DISTINCT FROM 'string' OR m->>'contentType'<>'image/png'
            OR jsonb_typeof(m->'key') IS DISTINCT FROM 'string' OR NOT workbench.safe_key(m->>'key')
            OR m->>'key' <> left(k,length(k)-length(ext))||'mask.png' THEN RETURN false; END IF;
          IF (m->>'bytes')::bigint NOT BETWEEN 1 AND 2097152 THEN RETURN false; END IF;
        END IF;
        n:=n+1;
      END LOOP;
      RETURN true;
    END; $$
    """)
    op.execute("""
    COMMENT ON COLUMN workbench.assets.source_material IS
    'jsonb NULL；不可變生成來源快照；text={type,prompt}（最終確認內容，非對話）；image={type,files:[key,bytes,sha256,contentType,etag,mask]}（原圖／影片抽取影格依序 1..16，各含最終 mask descriptor；舊無 mask 記錄保留，資產私有路徑）；手動匯入、組裝、舊影片或無可復原歷史來源為 NULL；編輯覆蓋與邏輯刪除保留；廢棄依既有 GC 清理。'
    """)


def downgrade():
    raise RuntimeError("Current Workbench multi-image count migration is forward-only.")
