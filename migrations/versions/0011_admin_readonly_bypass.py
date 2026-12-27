"""Record the exact verified Admin grant for read-only queue dispatch."""
from alembic import op

revision = "0011_admin_readonly_bypass"
down_revision = "0010_workshop_read_only"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE workshop.job_execute_log ADD COLUMN readonly_bypass_admin_grant_id uuid
        REFERENCES workshop.workspace_role_grants(id)
    """)


def downgrade():
    op.execute("ALTER TABLE workshop.job_execute_log DROP COLUMN readonly_bypass_admin_grant_id")
