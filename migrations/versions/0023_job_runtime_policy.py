"""Consolidate formal job settings in their existing scoped runtime rows."""
from alembic import op
from sqlalchemy import text

revision = "0023_job_runtime_policy"
down_revision = "0022_vendor_links"
branch_labels = None
depends_on = None

GLOBAL = {
    "delivery_timeout_seconds": "Result verification budget after delivery; integer seconds, 1–3600.",
    "reconcile_grace_seconds": "Final reconciliation after deadline; integer seconds, 1–300.",
    "busy_alert_seconds": "Continuous BUSY alert window; integer seconds, 1–86400.",
    "busy_cooldown_seconds": "Pause new admissions for BUSY source; integer seconds, 1–86400.",
}
SOURCE = {
    "generation_timeout_seconds": "Compute deadline from claim, no queue time; integer seconds, 1–3600.",
    "max_dispatch_retries": "Ungrantable dispatch retries, excluding first attempt; integer 0–10.",
    "dispatch_retry_base_seconds": "Linear dispatch backoff base; integer seconds, 1–86400.",
    "dispatch_retry_max_seconds": "Linear dispatch backoff cap; integer seconds, 1–86400, at least base.",
}
FOREGROUND = ("prompt_check_timeout_seconds", "interactive_retry_base_seconds")
RETIRED = ("reconcile_after_seconds","reconcile_interval_seconds","max_dispatch_retries","busy_base_seconds","busy_max_seconds")


def upgrade():
    db = op.get_bind()
    # Migration must never delete an old policy unless its destination exists.
    db.execute(text("LOCK TABLE workbench.job_runtime_config IN SHARE ROW EXCLUSIVE MODE"))
    db.execute(text("LOCK TABLE workbench.common_configs IN SHARE ROW EXCLUSIVE MODE"))
    scopes = db.execute(text("SELECT scope FROM workbench.job_runtime_config ORDER BY scope")).scalars().all()
    if list(scopes) != ["global", "image_video", "text"]:
        raise RuntimeError("Generation runtime configuration must contain exactly global, image_video and text scopes before migration; correct missing/extra rows and retry.")
    for key, comment in {**GLOBAL, **SOURCE}.items():
        op.execute(f"ALTER TABLE workbench.job_runtime_config ADD COLUMN {key} integer")
        op.execute(f"COMMENT ON COLUMN workbench.job_runtime_config.{key} IS '{comment} NULL outside applicable scope or unavailable; do not duplicate in Common Config.'")
    def move(scope, column, old_key):
        # Noninteger live values must be corrected by the operator before
        # migration; NULL preserves missing/inactive policy's fail-closed behavior.
        result = db.execute(text("""
            SELECT config_value,is_active FROM workbench.common_configs
            WHERE config_group='job_policy' AND config_key=:key
        """), {"key":old_key}).mappings().one_or_none()
        if result and result["is_active"]:
            value = result["config_value"]
            if type(value) is not int or not -(2**31) <= value < 2**31:
                raise RuntimeError(f"Correct invalid job policy before migration: {old_key}")
            changed = db.execute(text(f"UPDATE workbench.job_runtime_config SET {column}=:value WHERE scope=:scope"),
                                 {"value":value,"scope":scope})
            if changed.rowcount != 1:
                raise RuntimeError(f"Cannot safely migrate job policy {old_key}: missing destination {scope}")
        db.execute(text("DELETE FROM workbench.common_configs WHERE config_group='job_policy' AND config_key=:key"), {"key":old_key})
    for col in GLOBAL:
        move("global",col,col)
    for scope in ("image_video","text"):
        for col in SOURCE:
            key = ("image" if scope=="image_video" else "text")+"_generation_timeout_seconds" if col=="generation_timeout_seconds" else scope+"_"+col
            move(scope,col,key)
    for key in FOREGROUND:
        # Preserve row IDs, active flags, audit and remarks. Refuse ambiguous
        # duplicates instead of choosing an operator setting silently.
        db.execute(text("UPDATE workbench.common_configs SET config_group='workbench_policy' WHERE config_group='job_policy' AND config_key=:key"), {"key":key})
    db.execute(text("DELETE FROM workbench.common_configs WHERE config_group='job_policy' AND NOT is_active AND config_key=ANY(:keys)"), {"keys":list(RETIRED)})
    op.execute("""
      COMMENT ON COLUMN workbench.common_configs.config_value IS
      'jsonb, typed by group/key; DBA business and foreground policies, maintenance and taxonomy; robot_library_link/links ordered array {key,label,url,is_active,id?}. Formal execution deadlines, dispatch retry/cooldown belong to job_runtime_config. See current PG schema.'
    """)


def downgrade():
    raise RuntimeError("Forward-only migration; runtime policy may contain operator edits.")
