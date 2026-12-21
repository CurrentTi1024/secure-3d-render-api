"""Adopt the exact legacy project store without moving or rewriting rows."""
import sqlalchemy as sa
from alembic import op

revision = "0001_legacy_projects"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    relation = conn.execute(sa.text("""
        SELECT c.relkind::text, c.relpersistence::text, c.relrowsecurity, c.relispartition
          FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace ns ON ns.oid = c.relnamespace
         WHERE ns.nspname = 'public' AND c.relname = 'projects'
    """)).one_or_none()
    if relation is None:
        if conn.execute(sa.text("""
            SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace ns ON ns.oid = c.relnamespace
             WHERE c.relname = 'projects' AND ns.nspname <> 'public' AND ns.nspname NOT LIKE 'pg_%'
        """)).first():
            raise RuntimeError("Legacy public.projects is incompatible; verify the existing schema location.")
        op.create_table(
            "projects", sa.Column("id", sa.Text(), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="projects_pkey"), schema="public",
        )
        return
    inspector = sa.inspect(conn)
    if tuple(relation) != ("r", "p", False, False):
        raise RuntimeError("Legacy public.projects is incompatible; baseline not applied.")
    columns = inspector.get_columns("projects", schema="public")
    keys = inspector.get_pk_constraint("projects", schema="public")
    if (
        [(c["name"], str(c["type"]), c["nullable"], c["default"]) for c in columns]
        != [("id", "TEXT", False, None), ("body", "TEXT", False, None)]
        or any(c.get("identity") or c.get("computed") for c in columns)
        or keys["constrained_columns"] != ["id"]
        or keys["name"] != "projects_pkey"
        or inspector.get_check_constraints("projects", schema="public")
        or inspector.get_foreign_keys("projects", schema="public")
        or inspector.get_unique_constraints("projects", schema="public")
        or inspector.get_indexes("projects", schema="public")
        or conn.execute(sa.text("""
            SELECT 1 FROM pg_catalog.pg_trigger
             WHERE tgrelid = 'public.projects'::regclass AND NOT tgisinternal
             UNION ALL SELECT 1 FROM pg_catalog.pg_inherits
             WHERE inhrelid = 'public.projects'::regclass OR inhparent = 'public.projects'::regclass
        """)).first()
    ):
        raise RuntimeError("Legacy public.projects is incompatible; baseline not applied.")


def downgrade():
    raise RuntimeError("Legacy projects are intentionally retained. Roll back the application, not the table.")
