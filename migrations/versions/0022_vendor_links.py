"""Consolidate the operator-maintained Robot Library link directory."""
from alembic import op

revision = "0022_vendor_links"
down_revision = "0021_media_file_types"
branch_labels = None
depends_on = None


def upgrade():
    # Preserve live operator edits (including disabled entries and sort order).
    # A historical entry may itself be named 'links', so use a temporary table
    # rather than upsert into that namespace or overwrite the source row.
    op.execute("""
        LOCK TABLE workbench.common_configs IN SHARE ROW EXCLUSIVE MODE
    """)
    op.execute("""
        CREATE TEMP TABLE _robot_library_link_values ON COMMIT DROP AS
        SELECT coalesce(jsonb_agg(jsonb_build_object(
          'id', id::text, 'key', config_key, 'label', config_value->>'label',
          'url', config_value->>'url', 'is_active', is_active)
          ORDER BY sort_order,config_key,id),'[]'::jsonb) AS config_value
        FROM workbench.common_configs WHERE config_group='robot_library_link'
    """)
    op.execute("""
        ALTER TABLE workbench.common_configs DROP CONSTRAINT common_configs_resource_link_check
    """)
    op.execute("""
        DELETE FROM workbench.common_configs WHERE config_group='robot_library_link'
    """)
    op.execute("""
        INSERT INTO workbench.common_configs
          (id,config_group,config_key,config_value,sort_order,is_active,updated_by,remark)
        SELECT gen_random_uuid(),'robot_library_link','links',config_value,0,true,
          'migration:vendor_links',
          'Robot Library 外部資源；JSON array 依陣列順序顯示；每項 key、label、url、is_active；可省略 id，新項由 API 自動推導。'
        FROM _robot_library_link_values
    """)
    op.execute("""
        ALTER TABLE workbench.common_configs ADD CONSTRAINT common_configs_resource_link_check
          CHECK(config_group<>'robot_library_link' OR
                (config_key='links' AND jsonb_typeof(config_value)='array'))
    """)
    op.execute("""
        COMMENT ON COLUMN workbench.common_configs.config_value IS
          'jsonb；依 group/key 定義；robot_library_link/links 是有序陣列 {key,label,url,is_active,id?}，由 DBA 維護；非憑證庫。';
    """)


def downgrade():
    raise RuntimeError("Forward-only migration; links may contain operator changes.")
