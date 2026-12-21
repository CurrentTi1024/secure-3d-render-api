"""Core metadata for the PostgreSQL expand schema; importing does not connect."""
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

metadata = MetaData(naming_convention={
    "pk": "pk_%(table_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
})


def id_column(name="id", **kwargs):
    return Column(name, UUID(), **kwargs)


def ts(name, *, nullable=False):
    return Column(name, DateTime(timezone=True), nullable=nullable)


def string(name, *, nullable=False):
    return Column(name, Text(), nullable=nullable)


def enum(column, *values):
    literals = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({literals})", name=column)


def checks(*entries):
    return [CheckConstraint(expr, name=name) for name, expr in entries]


# Existing deployed table and constraint name; never rewritten during Phase 1.
projects = Table(
    "projects", metadata, Column("id", Text(), primary_key=True),
    string("body"),
)
projects.primary_key.name = "projects_pkey"

team_workspaces = Table(
    "team_workspaces", metadata, id_column(primary_key=True), string("event_id"),
    string("official_team_id"), ts("created_at"),
    UniqueConstraint("event_id", "official_team_id"),
)

generation_jobs = Table(
    "generation_jobs", metadata, id_column(primary_key=True),
    Column("workspace_id", UUID(), ForeignKey("team_workspaces.id"), nullable=False),
    string("created_by"), id_column("client_request_id", nullable=False),
    string("request_fingerprint"), string("source_type"),
    Column("input_payload", JSONB(), nullable=False), string("phase"),
    Column("current_attempt_no", Integer(), nullable=False), ts("created_at"), ts("updated_at"),
    UniqueConstraint("workspace_id", "created_by", "client_request_id"),
    UniqueConstraint("id", "workspace_id"),
    ForeignKeyConstraint(
        ["id", "current_attempt_no"], ["job_execution_logs.job_id", "job_execution_logs.attempt_no"],
        name="fk_generation_jobs_current_attempt", deferrable=True, initially="DEFERRED",
        use_alter=True,
    ),
    enum("source_type", "image_video", "text"),
    enum("phase", "queued", "ai_running", "needs_reconcile", "collecting", "delivered",
         "delivery_failed", "failed", "canceled"),
    *checks(("attempt_positive", "current_attempt_no > 0"),
            ("input_object", "jsonb_typeof(input_payload) = 'object'")),
)
Index("ix_generation_jobs_workspace_recent", generation_jobs.c.workspace_id,
      generation_jobs.c.created_at.desc(), generation_jobs.c.id.desc())

job_execution_logs = Table(
    "job_execution_logs", metadata, id_column(primary_key=True),
    id_column("job_id", nullable=False), id_column("workspace_id", nullable=False),
    Column("attempt_no", Integer(), nullable=False), string("execution_state"),
    id_column("provider_request_id", nullable=False, unique=True),
    string("provider_job_id", nullable=True), string("ai_slot_owner", nullable=True),
    ts("ai_slot_acquired_at", nullable=True), ts("ai_slot_released_at", nullable=True),
    ts("provider_finished_at", nullable=True), ts("due_at", nullable=True),
    string("lease_owner", nullable=True), ts("lease_until", nullable=True),
    Column("fence", BigInteger(), nullable=False, server_default=text("0")),
    Column("step_retry_count", Integer(), nullable=False, server_default=text("0")),
    ts("started_at", nullable=True), ts("finished_at", nullable=True),
    string("error_code", nullable=True), string("error_detail", nullable=True),
    UniqueConstraint("job_id", "attempt_no"), UniqueConstraint("id", "workspace_id"),
    ForeignKeyConstraint(["job_id", "workspace_id"], ["generation_jobs.id", "generation_jobs.workspace_id"]),
    enum("execution_state", "waiting_admission", "submitting", "running", "reconcile",
         "collecting", "delivery_failed", "delivered", "failed", "canceled"),
    *checks(
        ("nonnegative", "attempt_no > 0 AND fence >= 0 AND step_retry_count >= 0"),
        ("slot_owner", "(ai_slot_owner IS NULL) = (ai_slot_acquired_at IS NULL)"),
        ("slot_release", "ai_slot_released_at IS NULL OR "
                         "(ai_slot_acquired_at IS NOT NULL AND ai_slot_released_at >= ai_slot_acquired_at)"),
        ("lease_pair", "(lease_owner IS NULL) = (lease_until IS NULL)"),
    ),
)
Index("ux_job_execution_logs_current_nonterminal", job_execution_logs.c.job_id, unique=True,
      postgresql_where=text("execution_state NOT IN ('delivered','failed','canceled')"))
Index("ix_job_execution_logs_due", job_execution_logs.c.due_at, job_execution_logs.c.id,
      postgresql_where=text("due_at IS NOT NULL AND execution_state IN "
                            "('waiting_admission','submitting','running','reconcile','collecting')"))
Index("ix_job_execution_logs_ai_slots", job_execution_logs.c.ai_slot_owner,
      postgresql_where=text("ai_slot_acquired_at IS NOT NULL AND ai_slot_released_at IS NULL"))
Index("ix_job_execution_logs_admission_window", job_execution_logs.c.ai_slot_acquired_at,
      postgresql_where=text("ai_slot_acquired_at IS NOT NULL"))
# Provider remote IDs intentionally not assumed unique until its namespace is confirmed.

RUNTIME_DEFAULTS = {
    "worker_concurrency": 2, "worker_global_concurrency": 4, "admission_limit": 2,
    "admission_window_seconds": 60, "active_poll_seconds": 30,
    "callback_fallback_seconds": 300, "lease_seconds": 240, "heartbeat_seconds": 30,
    "provider_age_alert_seconds": 2700, "max_fetch_retries": 5,
}
RUNTIME_RANGES = {
    "worker_concurrency": (1, 100), "worker_global_concurrency": (1, 1000),
    "admission_limit": (0, 1000), "admission_window_seconds": (1, 3600),
    "active_poll_seconds": (1, 3600), "callback_fallback_seconds": (1, 86400),
    "lease_seconds": (2, 3600), "heartbeat_seconds": (1, 3599),
    "provider_age_alert_seconds": (1, 86400), "max_fetch_retries": (0, 20),
}
job_runtime_config = Table(
    "job_runtime_config", metadata, Column("config_id", Text(), primary_key=True),
    *(Column(key, Integer(), nullable=False) for key in RUNTIME_DEFAULTS),
    ts("updated_at"), string("updated_by"),
    *checks(("singleton", "config_id = 'generation'"),
            ("lease_heartbeat", "heartbeat_seconds < lease_seconds"),
            *[(key, f"{key} BETWEEN {low} AND {high}") for key, (low, high) in RUNTIME_RANGES.items()]),
)

assets = Table(
    "assets", metadata, id_column(primary_key=True),
    Column("workspace_id", UUID(), ForeignKey("team_workspaces.id"), nullable=False),
    string("created_by"), string("source"), string("kind"), string("state"),
    id_column("execution_id", unique=True), string("name"), string("bucket"), string("model_key"),
    string("format"), Column("size_bytes", BigInteger()), string("checksum", nullable=True),
    Column("preview_keys", JSONB(), nullable=False, server_default=text("'{}'::jsonb")),
    string("preview_status"),
    Column("scale_xyz", JSONB(), nullable=False, server_default=text("'[1,1,1]'::jsonb")),
    ts("deleted_at", nullable=True), ts("created_at"), ts("updated_at"),
    ForeignKeyConstraint(["execution_id", "workspace_id"], ["job_execution_logs.id", "job_execution_logs.workspace_id"]),
    UniqueConstraint("bucket", "model_key"),
    enum("source", "ai", "upload", "assembly"), enum("kind", "single", "assembly"),
    enum("state", "staging", "pending_review", "saved", "discarded"),
    enum("preview_status", "absent", "ready", "stale"),
    *checks(
        ("ai_execution", "(source = 'ai') = (execution_id IS NOT NULL)"),
        ("positive_size", "size_bytes IS NULL OR size_bytes > 0"),
        ("soft_delete_saved", "deleted_at IS NULL OR state = 'saved'"),
        ("preview_object", "jsonb_typeof(preview_keys) = 'object'"),
        ("pending_complete", "state <> 'pending_review' OR (source = 'ai' AND "
         "size_bytes IS NOT NULL AND checksum IS NOT NULL AND length(checksum) > 0 "
         "AND preview_status = 'ready' AND "
         "preview_keys - ARRAY['front','back','left','right','top','bottom'] = '{}'::jsonb AND "
         """jsonb_path_exists(preview_keys, '$ ? (exists(@.front) && exists(@.back)
           && exists(@.left) && exists(@.right) && exists(@.top) && exists(@.bottom))')
         AND NOT jsonb_path_exists(preview_keys, '$.* ? (@.type() != "string" || @ == "")'))"""),
        ("scale_triplet", """CASE WHEN jsonb_typeof(scale_xyz) = 'array' THEN
         jsonb_array_length(scale_xyz) = 3 AND
         NOT jsonb_path_exists(scale_xyz, 'strict $[*] ? (@.type() != "number" || @ <= 0)')
         ELSE false END"""),
    ),
)
Index("ix_assets_saved_recent", assets.c.workspace_id, assets.c.kind, assets.c.updated_at.desc(),
      assets.c.id.desc(), postgresql_where=text("state = 'saved' AND deleted_at IS NULL"))
Index("ix_assets_pending_review", assets.c.workspace_id,
      postgresql_where=text("state = 'pending_review' AND deleted_at IS NULL"))

asset_write_ops = Table(
    "asset_write_ops", metadata, id_column(primary_key=True),
    Column("asset_id", UUID(), ForeignKey("assets.id"), nullable=False),
    string("requested_by"), string("state"), string("expected_checksum"),
    string("previous_etag", nullable=True), string("staging_key", nullable=True),
    ts("created_at"), ts("finished_at", nullable=True),
    enum("state", "prepared", "writing", "done", "needs_reconcile", "failed"),
)
Index("ux_asset_write_ops_active", asset_write_ops.c.asset_id, unique=True,
      postgresql_where=text("state IN ('prepared','writing','needs_reconcile')"))
Index("ix_asset_write_ops_reconcile", asset_write_ops.c.state, asset_write_ops.c.created_at)

common_configs = Table(
    "common_configs", metadata, id_column(primary_key=True), string("config_group"),
    string("config_key"), Column("value_json", JSONB(), nullable=False),
    Column("sort_order", Integer(), nullable=False, server_default=text("0")),
    Column("is_active", Boolean(), nullable=False, server_default=text("true")),
    ts("deleted_at", nullable=True), ts("created_at"), ts("updated_at"), string("updated_by"),
    UniqueConstraint("config_group", "config_key"),
    *checks(("key_shape", "config_key ~ '^[a-z0-9][a-z0-9._-]*$'")),
)
Index("ix_common_configs_active_sort", common_configs.c.config_group, common_configs.c.sort_order,
      common_configs.c.config_key, postgresql_where=text("is_active AND deleted_at IS NULL"))

robot_library_assets = Table(
    "robot_library_assets", metadata, id_column(primary_key=True),
    Column("vendor_config_id", UUID(), ForeignKey("common_configs.id"), nullable=False),
    Column("category_config_id", UUID(), ForeignKey("common_configs.id"), nullable=False),
    string("model_name"), string("model_number", nullable=True), string("reference_url", nullable=True),
    string("status"), string("uploaded_by"), string("bucket"), string("model_key"), string("format"),
    Column("size_bytes", BigInteger(), nullable=False), string("checksum"),
    Column("preview_keys", JSONB(), nullable=False), ts("created_at"), ts("updated_at"),
    UniqueConstraint("bucket", "model_key"), enum("status", "draft", "published", "unlisted"),
    *checks(("positive_size", "size_bytes > 0"),
            ("preview_object", "jsonb_typeof(preview_keys) = 'object'"),
            ("distinct_taxonomy", "vendor_config_id <> category_config_id")),
)
Index("ix_robot_library_assets_published_facet", robot_library_assets.c.category_config_id,
      robot_library_assets.c.vendor_config_id, robot_library_assets.c.id,
      postgresql_where=text("status = 'published'"))
