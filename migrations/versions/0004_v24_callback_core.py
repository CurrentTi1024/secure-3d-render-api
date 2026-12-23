"""V2.4 callback fencing and bounded admission accounting, no new business table."""

from alembic import op

revision = "0004_v24_callback_core"
down_revision = "0003_legacy_cutover_guard"
branch_labels = None
depends_on = None

ATTEMPT_COLUMNS = (
    "dispatch_id",
    "dispatch_deadline",
    "execution_id",
    "claimed_at",
    "dispatch_retry_count",
    "busy_since",
    "last_busy_at",
    "callback_state",
    "receipt_key",
    "dispatch_history",
)

CONFIG_COLUMNS = (
    "provider_protocol",
    "busy_base_seconds",
    "busy_max_seconds",
    "busy_alert_seconds",
    "busy_cooldown_seconds",
    "execute_deadline_seconds",
    "dispatch_grant_window_seconds",
    "reconcile_after_seconds",
    "reconcile_interval_seconds",
    "admission_timestamps",
    "cooldown_until",
    "rate_paused_until",
    "admission_open",
)


def upgrade():
    # Old limits were much larger than what a bounded JSON window can safely retain.
    # Operators must explicitly reduce such settings; never silently truncate history.
    op.execute("""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM workshop.job_runtime_config WHERE max_starts > 1000) THEN
        RAISE EXCEPTION 'V2.4 requires max_starts <= 1000; adjust runtime config before migration';
      END IF;
    END $$;
    """)
    op.execute("""
    ALTER TABLE workshop.job_execute_log
      ADD COLUMN dispatch_id uuid,
      ADD COLUMN dispatch_deadline timestamptz,
      ADD COLUMN execution_id uuid,
      ADD COLUMN claimed_at timestamptz,
      ADD COLUMN dispatch_retry_count integer NOT NULL DEFAULT 0 CHECK(dispatch_retry_count >= 0),
      ADD COLUMN busy_since timestamptz,
      ADD COLUMN last_busy_at timestamptz,
      ADD COLUMN callback_state jsonb NOT NULL DEFAULT '{}' CHECK(
        jsonb_typeof(callback_state)='object' AND octet_length(callback_state::text)<=98304),
      ADD COLUMN receipt_key text CHECK(receipt_key IS NULL OR workshop.safe_key(receipt_key)),
      ADD COLUMN dispatch_history jsonb NOT NULL DEFAULT '[]' CHECK(
        jsonb_typeof(dispatch_history)='array' AND jsonb_array_length(dispatch_history)<=32),
      ADD CONSTRAINT v24_dispatch_identity CHECK(
        (dispatch_id IS NULL)=(dispatch_deadline IS NULL)
        AND (execution_id IS NULL)=(claimed_at IS NULL)
        AND (dispatch_id IS NULL OR receipt_key IS NOT NULL AND admitted_at IS NOT NULL)
        AND (execution_id IS NULL OR dispatch_id IS NOT NULL AND sent_at IS NOT NULL)
        AND (receipt_key IS NULL OR state<>'queued' OR dispatch_id IS NULL AND execution_id IS NULL)
      );
    """)
    op.execute("""
    CREATE UNIQUE INDEX v24_current_dispatch_unique
      ON workshop.job_execute_log(dispatch_id) WHERE dispatch_id IS NOT NULL;
    """)
    op.execute("""
    CREATE UNIQUE INDEX v24_execution_unique
      ON workshop.job_execute_log(execution_id) WHERE execution_id IS NOT NULL;
    """)
    op.execute("""
    CREATE UNIQUE INDEX v24_receipt_unique
      ON workshop.job_execute_log(receipt_key) WHERE receipt_key IS NOT NULL;
    """)
    op.execute("""
    ALTER TABLE workshop.job_runtime_config
      ADD CONSTRAINT v24_max_starts_bound CHECK(max_starts BETWEEN 0 AND 1000),
      ADD COLUMN provider_protocol text NOT NULL DEFAULT 'receipt_v23'
        CHECK(provider_protocol IN ('receipt_v23','callback_v24')),
      ADD CONSTRAINT v24_protocol_scope CHECK(scope='image_video' OR provider_protocol='receipt_v23'),
      ADD COLUMN busy_base_seconds integer NOT NULL DEFAULT 5 CHECK(busy_base_seconds BETWEEN 1 AND 60),
      ADD COLUMN busy_max_seconds integer NOT NULL DEFAULT 60 CHECK(busy_max_seconds BETWEEN 1 AND 60),
      ADD COLUMN busy_alert_seconds integer NOT NULL DEFAULT 300 CHECK(busy_alert_seconds BETWEEN 1 AND 86400),
      ADD COLUMN busy_cooldown_seconds integer NOT NULL DEFAULT 60 CHECK(busy_cooldown_seconds BETWEEN 1 AND 3600),
      ADD COLUMN execute_deadline_seconds integer NOT NULL DEFAULT 15 CHECK(execute_deadline_seconds BETWEEN 1 AND 120),
      ADD COLUMN dispatch_grant_window_seconds integer NOT NULL DEFAULT 45 CHECK(dispatch_grant_window_seconds BETWEEN 2 AND 300),
      ADD COLUMN reconcile_after_seconds integer NOT NULL DEFAULT 900 CHECK(reconcile_after_seconds BETWEEN 1 AND 86400),
      ADD COLUMN reconcile_interval_seconds integer NOT NULL DEFAULT 60 CHECK(reconcile_interval_seconds BETWEEN 1 AND 3600),
      ADD COLUMN admission_timestamps jsonb NOT NULL DEFAULT '[]' CHECK(
        jsonb_typeof(admission_timestamps)='array' AND jsonb_array_length(admission_timestamps)<=1000),
      ADD COLUMN admission_open boolean NOT NULL DEFAULT true CHECK(scope='image_video' OR admission_open),
      ADD COLUMN cooldown_until timestamptz,
      ADD COLUMN rate_paused_until timestamptz,
      ADD CONSTRAINT v24_runtime_intervals CHECK(
        busy_base_seconds<=busy_max_seconds AND execute_deadline_seconds<dispatch_grant_window_seconds
      );
    """)
    op.execute(
        "UPDATE workshop.job_runtime_config SET rate_paused_until=clock_timestamp()+make_interval(secs=>window_seconds)"
    )


def downgrade():
    # Removing callback/receipt identity or rate evidence would lose execution history.
    op.execute("""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM workshop.job_execute_log WHERE receipt_key IS NOT NULL)
        OR EXISTS (SELECT 1 FROM workshop.job_runtime_config
          WHERE provider_protocol<>'receipt_v23' OR admission_timestamps<>'[]'::jsonb
            OR NOT admission_open OR cooldown_until IS NOT NULL
            OR busy_base_seconds<>5 OR busy_max_seconds<>60 OR busy_alert_seconds<>300
            OR busy_cooldown_seconds<>60 OR execute_deadline_seconds<>15
            OR dispatch_grant_window_seconds<>45 OR reconcile_after_seconds<>900
            OR reconcile_interval_seconds<>60)
      THEN RAISE EXCEPTION 'destructive downgrade refused: V2.4 state exists';
      END IF;
    END $$;
    """)
    op.execute("DROP INDEX workshop.v24_receipt_unique")
    op.execute("DROP INDEX workshop.v24_execution_unique")
    op.execute("DROP INDEX workshop.v24_current_dispatch_unique")
    op.execute("ALTER TABLE workshop.job_execute_log DROP CONSTRAINT v24_dispatch_identity")
    for name in ATTEMPT_COLUMNS:
        op.execute(f"ALTER TABLE workshop.job_execute_log DROP COLUMN {name}")
    op.execute("ALTER TABLE workshop.job_runtime_config DROP CONSTRAINT v24_runtime_intervals")
    op.execute("ALTER TABLE workshop.job_runtime_config DROP CONSTRAINT v24_protocol_scope")
    op.execute("ALTER TABLE workshop.job_runtime_config DROP CONSTRAINT v24_max_starts_bound")
    for name in CONFIG_COLUMNS:
        op.execute(f"ALTER TABLE workshop.job_runtime_config DROP COLUMN {name}")
