"""Fence out-of-order official administrator observations without a new table."""

from alembic import op

revision = "0007_v24_role_watermark"
down_revision = "0006_text_callback_scope"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE workshop.workspace_role_grants ADD COLUMN observed_at timestamptz")
    op.execute("""UPDATE workshop.workspace_role_grants
        SET observed_at=coalesce(revoked_at,granted_at)""")
    op.execute("""ALTER TABLE workshop.workspace_role_grants
        ALTER COLUMN observed_at SET NOT NULL,
        ALTER COLUMN observed_at SET DEFAULT clock_timestamp()""")
    op.execute("""CREATE INDEX role_observation_watermark
        ON workshop.workspace_role_grants(nt,role,observed_at DESC,id DESC)""")


def downgrade():
    # Historical event timestamps don't represent the newest verification start.
    # Never erase the watermark after actual V2.4 observations have occurred.
    op.execute("LOCK TABLE workshop.workspace_role_grants IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN IF EXISTS(
        SELECT 1 FROM workshop.workspace_role_grants
        WHERE observed_at<>coalesce(revoked_at,granted_at)
          OR granted_by='official-identity-deny-observation'
        ) THEN RAISE EXCEPTION 'Cannot downgrade while official role observation watermark evidence exists';
        END IF; END $$""")
    op.execute("DROP INDEX workshop.role_observation_watermark")
    op.execute("ALTER TABLE workshop.workspace_role_grants DROP COLUMN observed_at")
