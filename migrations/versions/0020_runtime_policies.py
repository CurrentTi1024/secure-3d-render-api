"""Move operational generation/editor settings to existing common_configs.

Migration copies deployment overrides if supplied to the migration Job. It
never overwrites DBA rows. No schema/table/column inventory changes.
"""
import json
import math
import os
import re

from alembic import op
from sqlalchemy import text

revision = "0020_runtime_policies"
down_revision = "0019_dispatch_backoff"
branch_labels = None
depends_on = None


def seconds(name, default, maximum, *, fractional=False):
    value = os.getenv(name, str(default))
    if fractional:
        try:
            parsed = float(value)
        except ValueError:
            raise ValueError(f"Invalid legacy setting {name}") from None
        if not math.isfinite(parsed) or not 1 <= parsed <= maximum:
            raise ValueError(f"Invalid legacy setting {name}")
        return parsed
    if not re.fullmatch(r"[1-9][0-9]{0,3}", value) or not 1 <= int(value) <= maximum:
        raise ValueError(f"Invalid legacy setting {name}")
    return int(value)


def upgrade():
    timing = {
        "image_generation_timeout_seconds": seconds("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", 600, 3600),
        "text_generation_timeout_seconds": seconds("TEXT_CAD_GENERATION_TIMEOUT_SECONDS", 900, 3600),
        "delivery_timeout_seconds": seconds("GENERATION_DELIVERY_TIMEOUT_SECONDS", 120, 3600),
        "reconcile_grace_seconds": seconds("GENERATION_RECONCILE_GRACE_SECONDS", 60, 300),
        "prompt_check_timeout_seconds": seconds("WORKSHOP_PROMPT_CHECK_TIMEOUT_SECONDS", 300, 900),
        "interactive_retry_base_seconds": seconds("IMAGE_CAD_INTERACTIVE_RETRY_BASE_SECONDS", 10, 30),
    }
    surface_flag = os.getenv("WORKSHOP_SURFACE_EDIT", "1")
    if surface_flag not in ("0", "1"):
        raise ValueError("Invalid legacy WORKSHOP_SURFACE_EDIT")
    flags = {
        # Deployment capability remains independent; these true defaults do
        # not enable any provider or Render feature absent its capability.
        "surface_edit_enabled": surface_flag == "1",
        "multi_image_enabled": True,
        "editor_frame_timeout_seconds": seconds("WORKSHOP_RENDER_FRAME_DEADLINE_SECONDS", 60, 300, fractional=True),
        "editor_save_timeout_seconds": seconds("WORKSHOP_RENDER_SAVE_DEADLINE_SECONDS", 90, 300, fractional=True),
    }
    conn = op.get_bind()
    for group, policy in (("job_policy", timing), ("workbench_policy", flags)):
        for key, value in policy.items():
            conn.execute(text("""
                INSERT INTO workbench.common_configs
                (id,config_group,config_key,config_value,updated_by)
                VALUES(gen_random_uuid(),:group,:key,CAST(:value AS jsonb),'migration:runtime_policies')
                ON CONFLICT(config_group,config_key) DO NOTHING
            """), {"group": group, "key": key, "value": json.dumps(value)})

    conn.execute(text("""
        COMMENT ON COLUMN workbench.common_configs.config_value IS
        '依 group/key 定義的 jsonb；robot_library_link={label,url}；workbench_policy:image_max_mb=1..20（預設10），video_max_mb=1..200（預設200），各為十進 MB×1000000 bytes；multi_image_max_count=2..16（預設16），video_max_seconds=1..180（預設180 秒），surface_edit_enabled/multi_image_enabled 為業務 Boolean；editor_frame_timeout_seconds/editor_save_timeout_seconds 為 1..300 秒；job_policy 下 generation/delivery/reconcile/prompt_check timeout 與互動退避由 DBA 維護，配置表非憑證庫'
    """))

    # For pre-ledger in-flight attempts do not derive a NEW deadline from the
    # now-mutable DB policy. Their old deployment clocks still govern.
    conn.execute(text("""
        WITH old AS (
          SELECT e.id,e.claimed_at,e.released_at,e.state,
            e.claimed_at+make_interval(secs=>CASE WHEN j.source_type='text'
              THEN CAST(:text_seconds AS double precision) ELSE CAST(:image_seconds AS double precision) END) AS generation_deadline
          FROM workbench.job_execute_log e JOIN workbench.generation_jobs j ON j.id=e.job_id
          WHERE e.state IN ('running','verifying') AND e.execution_id IS NOT NULL
            AND e.claimed_at IS NOT NULL AND NOT (e.callback_receipt ? 'timing')
        ), deadlines AS (
          SELECT *,
            CASE WHEN released_at IS NULL THEN generation_deadline
              ELSE least(generation_deadline,released_at+make_interval(secs=>CAST(:delivery AS double precision))) END AS deadline,
            coalesce(released_at,claimed_at)+make_interval(secs=>CAST(:delivery AS double precision)) AS verify_deadline
          FROM old
        )
        UPDATE workbench.job_execute_log e
        SET callback_receipt=e.callback_receipt||jsonb_build_object('timing',
          jsonb_build_object('generationDeadlineAt',d.generation_deadline,'deadlineAt',d.deadline,
            'graceSeconds',CAST(:grace AS integer),'deliverySeconds',CAST(:delivery AS integer))
          ||CASE WHEN d.state='verifying' THEN jsonb_build_object('verifyDeadlineAt',d.verify_deadline)
            ELSE '{}'::jsonb END),
          due_at=least(e.due_at,CASE WHEN d.state='verifying' THEN d.verify_deadline ELSE d.deadline END)
        FROM deadlines d WHERE e.id=d.id
          AND NOT (e.callback_receipt ? 'timing')
    """), {
        "text_seconds": timing["text_generation_timeout_seconds"],
        "image_seconds": timing["image_generation_timeout_seconds"],
        "delivery": timing["delivery_timeout_seconds"],
        "grace": timing["reconcile_grace_seconds"],
    })


def downgrade():
    raise RuntimeError("Runtime policy migration is forward-only.")
