"""Explicit global and team write freeze; existing teams remain readable."""
from alembic import op

revision = "0010_workshop_read_only"
down_revision = "0009_prompt_check_conversations"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE workshop.team_workspaces ADD COLUMN read_only boolean NOT NULL DEFAULT false")
    op.execute("""
        ALTER TABLE workshop.common_configs ADD CONSTRAINT workshop_policy_shape
        CHECK(config_group <> 'workshop_policy' OR (
            config_key='read_only' AND deleted_at IS NULL
            AND value_json IN (jsonb_build_object('readOnly',true),jsonb_build_object('readOnly',false))
        ))
    """)
    op.execute("""
        INSERT INTO workshop.common_configs(config_group,config_key,value_json,created_by,updated_by)
        VALUES('workshop_policy','read_only',jsonb_build_object('readOnly',false),'bootstrap','bootstrap')
    """)


def downgrade():
    # Do not silently turn off a live freeze by reverting its schema.
    op.execute("""
        DO $guard$ BEGIN
          IF EXISTS (SELECT 1 FROM workshop.team_workspaces WHERE read_only)
             OR NOT EXISTS (
                 SELECT 1 FROM workshop.common_configs
                 WHERE config_group='workshop_policy' AND config_key='read_only'
                   AND value_json=jsonb_build_object('readOnly',false)
             )
          THEN RAISE EXCEPTION 'Cannot downgrade while the workshop is read-only'; END IF;
        END $guard$
    """)
    op.execute("DELETE FROM workshop.common_configs WHERE config_group='workshop_policy' AND config_key='read_only'")
    op.execute("ALTER TABLE workshop.common_configs DROP CONSTRAINT workshop_policy_shape")
    op.execute("ALTER TABLE workshop.team_workspaces DROP COLUMN read_only")
