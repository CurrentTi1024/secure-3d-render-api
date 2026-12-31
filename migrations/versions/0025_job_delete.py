"""Retain generation identity/fences while hiding explicitly removed tasks."""
from alembic import op

revision = "0025_job_delete"
down_revision = "0024_db_multi_image"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE workbench.generation_jobs ADD COLUMN is_deleted boolean NOT NULL DEFAULT false")
    op.execute("COMMENT ON COLUMN workbench.generation_jobs.is_deleted IS 'User removed task from queue/history; retain unique request and callback owner for durable deduplication and exact-key GC.'")


def downgrade():
    raise RuntimeError("Forward-only migration; deleted tasks must not reappear.")
