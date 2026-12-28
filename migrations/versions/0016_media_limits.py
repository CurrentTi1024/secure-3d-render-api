"""DBA-managed media upload policy in decimal MB. No new tables or columns."""
from alembic import op

revision = "0016_media_limits"
down_revision = "0015_links_nt_lookup"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        INSERT INTO workbench.common_configs
          (id, config_group, config_key, config_value, updated_by)
        SELECT gen_random_uuid(), 'workbench_policy', k, to_jsonb(v), 'migration:media_policy'
        FROM (VALUES ('image_max_mb',10),('video_max_mb',200),('multi_image_max_count',8),('video_max_seconds',180)) p(k,v)
        ON CONFLICT(config_group,config_key) DO NOTHING
    """)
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
              ELSE (config_value#>>'{}')::numeric BETWEEN 2 AND 8
            END
          ELSE false END
        ELSE true END)
    """)
    op.execute("""
        COMMENT ON COLUMN workbench.common_configs.config_value IS
        '依 group/key 定義的 jsonb；robot_library_link={label,url}；workbench_policy:image_max_mb=1..20（預設10），video_max_mb=1..200（預設200），各為十進 MB×1000000 bytes；multi_image_max_count=2..8（預設8），video_max_seconds=1..180（預設180 秒），由 DBA 維護'
    """)


def downgrade():
    raise RuntimeError("Current Workbench policy migration is forward-only.")
