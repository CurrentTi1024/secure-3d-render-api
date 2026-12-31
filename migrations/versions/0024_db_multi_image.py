"""Remove obsolete multi-image feature switch and runtime policy namespace."""
from alembic import op

revision = "0024_db_multi_image"
down_revision = "0023_job_runtime_policy"
branch_labels = None
depends_on = None


def upgrade():
    # All supported formal policy keys were moved by 0023. Refuse to
    # silently drop an undocumented DBA row instead of leaving a second
    # writable policy namespace. The migration remains transactional.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM workbench.common_configs WHERE config_group='job_policy') THEN
                RAISE EXCEPTION 'Unexpected legacy job_policy rows; review and relocate them before upgrade.';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE workbench.common_configs DROP CONSTRAINT common_configs_config_group_check")
    op.execute("""
        ALTER TABLE workbench.common_configs ADD CONSTRAINT common_configs_config_group_check
          CHECK(config_group IN ('vendor','category','workbench_policy','maintenance','robot_library_link'))
    """)
    op.execute("""
        COMMENT ON COLUMN workbench.common_configs.config_group IS
          'vendor / category / workbench_policy / maintenance / robot_library_link；正式 Job 政策只存 job_runtime_config。'
    """)
    # A policy field has exactly one scope of authority; unrelated rows
    # must not maintain another copy. NULL remains meaningful for an
    # intentionally inactive or missing policy (fails closed as before).
    op.execute("""
        ALTER TABLE workbench.job_runtime_config ADD CONSTRAINT job_runtime_scoped_policy_check
        CHECK (
            (scope='global' AND generation_timeout_seconds IS NULL
             AND max_dispatch_retries IS NULL AND dispatch_retry_base_seconds IS NULL
             AND dispatch_retry_max_seconds IS NULL)
         OR (scope IN ('image_video','text') AND delivery_timeout_seconds IS NULL
             AND reconcile_grace_seconds IS NULL AND busy_alert_seconds IS NULL
             AND busy_cooldown_seconds IS NULL)
        )
    """)
    # Multi-image is a standard service capability, not an operator switch.
    op.execute("""
        DELETE FROM workbench.common_configs
        WHERE config_group='workbench_policy' AND config_key='multi_image_enabled'
    """)


def downgrade():
    raise RuntimeError("Forward-only migration; runtime configuration may contain operator changes.")
