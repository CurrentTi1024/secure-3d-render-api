"""Controlled schema and role cutover; external backup is mandatory for old role evidence."""
import os

from alembic import op
from sqlalchemy import text

revision = "0012_workbench_user_roles"
down_revision = "0011_admin_readonly_bypass"
branch_labels = None
depends_on = None

_QUALIFIED_HELPERS = {
    "valid_view_keys", "valid_manifest", "valid_extra_files",
    "valid_retired_creations", "valid_creation_path",
}


def upgrade():
    db = op.get_bind()
    if db.scalar(text("SELECT to_regnamespace('workbench') IS NOT NULL")):
        raise RuntimeError("Target workbench schema already exists.")
    op.execute("""LOCK TABLE workshop.team_workspaces, workshop.workspace_role_grants,
        workshop.generation_jobs, workshop.job_execute_log, workshop.job_runtime_config,
        workshop.assets, workshop.asset_write_ops, workshop.common_configs,
        workshop.robot_library_assets, workshop.surface_cut_intents,
        workshop.prompt_check_conversations IN ACCESS EXCLUSIVE MODE""")
    active = db.scalar(text("""SELECT
        EXISTS(SELECT 1 FROM workshop.job_execute_log
            WHERE readonly_bypass_admin_grant_id IS NOT NULL AND finished_at IS NULL)
        OR EXISTS(SELECT 1 FROM workshop.surface_cut_intents
            WHERE admin_grant_id IS NOT NULL AND expires_at>clock_timestamp())
        OR EXISTS(SELECT 1 FROM workshop.asset_write_ops
            WHERE finished_at IS NULL AND staging_map->>'operation'='surface-cut')"""))
    if active:
        raise RuntimeError("Role cutover refused: drain active delegated jobs and surface edits first.")
    history = db.scalar(text("""SELECT
        EXISTS(SELECT 1 FROM workshop.workspace_role_grants)
        OR EXISTS(SELECT 1 FROM workshop.job_execute_log
            WHERE readonly_bypass_admin_grant_id IS NOT NULL)
        OR EXISTS(SELECT 1 FROM workshop.surface_cut_intents WHERE admin_grant_id IS NOT NULL)"""))
    if history:
        backup = os.getenv("WORKBENCH_ROLE_CUTOVER_BACKUP_REF", "").strip()
        if (os.getenv("WORKBENCH_ROLE_CUTOVER_BACKUP_CONFIRMED") != "1"
            or os.getenv("WORKBENCH_ROLE_CUTOVER_DRAIN_CONFIRMED") != "1"
            or not 1 <= len(backup) <= 512 or not backup.isprintable()):
            raise RuntimeError("Role cutover refused: verify external backup and drained old deployment; "
                               "set explicit cutover acknowledgements and backup reference.")
    op.execute("""ALTER TABLE workshop.job_execute_log
        DROP COLUMN readonly_bypass_admin_grant_id RESTRICT,
        ADD COLUMN readonly_bypass_role_create_time timestamptz""")
    op.execute("""ALTER TABLE workshop.surface_cut_intents
        DROP COLUMN admin_grant_id RESTRICT,
        ADD COLUMN admin_role_create_time timestamptz""")
    op.execute("DROP TABLE workshop.workspace_role_grants RESTRICT")
    op.execute("ALTER SCHEMA workshop RENAME TO workbench")
    op.execute("""CREATE TABLE workbench.user_roles (
        nt text PRIMARY KEY CHECK(length(nt) BETWEEN 1 AND 128 AND btrim(nt)=nt),
        role smallint NOT NULL CHECK(role IN (0,1)),
        update_nt text NOT NULL CHECK(length(update_nt) BETWEEN 1 AND 128 AND btrim(update_nt)=update_nt),
        create_time timestamptz NOT NULL DEFAULT clock_timestamp(),
        update_time timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK(update_time>=create_time)
    )""")
    # Schema rename preserves object OIDs but not PL/pgSQL source text.
    functions = db.execute(text("""SELECT p.proname,p.prosrc,pg_get_functiondef(p.oid) AS definition
      FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
      WHERE n.nspname='workbench' AND p.prokind='f'""")).mappings().all()
    for fn in functions:
        if "workshop." not in fn["prosrc"]:
            continue
        if fn["proname"] not in _QUALIFIED_HELPERS:
            raise RuntimeError("Unreviewed function references old schema.")
        db.exec_driver_sql(fn["definition"].replace("workshop.", "workbench."))


def downgrade():
    raise RuntimeError("Role/schema cutover is irreversible; restore verified pre-cutover backup.")
