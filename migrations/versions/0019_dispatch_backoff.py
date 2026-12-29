"""Set formal generation dispatch backoff defaults to 30/60/90 seconds."""

from alembic import op

revision = "0019_dispatch_backoff"
down_revision = "0018_multi_image_count"
branch_labels = None
depends_on = None


def upgrade():
    # Upgrade the old active default as a pair; never overwrite a different
    # DBA-configured pair. No schema/column inventory change.
    op.execute("""
        WITH old_default AS (
            SELECT count(*) = 2 AS matches
            FROM workbench.common_configs
            WHERE config_group='job_policy' AND is_active
              AND ((config_key='busy_base_seconds' AND config_value='5'::jsonb)
                OR (config_key='busy_max_seconds' AND config_value='60'::jsonb))
        )
        UPDATE workbench.common_configs
        SET config_value=CASE config_key WHEN 'busy_base_seconds' THEN '30'::jsonb ELSE '90'::jsonb END,
            updated_by='migration:dispatch_backoff', updated_at=clock_timestamp()
        WHERE config_group='job_policy' AND is_active
          AND config_key IN ('busy_base_seconds','busy_max_seconds')
          AND (SELECT matches FROM old_default)
    """)


def downgrade():
    raise RuntimeError("Current Workbench dispatch backoff migration is forward-only.")
