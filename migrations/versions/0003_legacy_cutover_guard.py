"""Add a least-privilege legacy count-only cutover inventory.

This is an operational readiness helper, not a tenth business table.
Existing public data is neither inspected outside aggregate counts nor changed.
"""

from alembic import op

revision = "0003_legacy_cutover_guard"
down_revision = "0002_workshop_v23"
branch_labels = None
depends_on = None

CREATE_COUNTER = """
CREATE FUNCTION workshop.legacy_source_counts() RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog
AS $function$
DECLARE
    names CONSTANT text[] := ARRAY[
        'team_workspaces','generation_jobs','job_execution_logs','assets',
        'asset_write_ops','common_configs','robot_library_assets','job_runtime_config'
    ];
    present_count integer;
    regular_count integer;
    project_count bigint;
    counts jsonb;
    bootstrap_only boolean := false;
BEGIN
    -- Do not evaluate a malicious view, partition or row-filtered legacy
    -- substitution as if it were the intact historical table.
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname='projects'
          AND c.relkind='r' AND NOT c.relispartition AND NOT c.relrowsecurity
    ) THEN
        RAISE EXCEPTION 'Historical projects source schema is invalid.';
    END IF;
    SELECT count(*) INTO project_count FROM public.projects;
    SELECT count(*), count(*) FILTER (
        WHERE c.relkind='r' AND NOT c.relispartition AND NOT c.relrowsecurity
    ) INTO present_count,regular_count
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relname=ANY(names);
    IF present_count=0 THEN
        -- Original V2.3 RC-only test databases did not create the historical
        -- phase-one public schema. Missing all eight is not partial presence.
        counts:=jsonb_build_object(
            'team_workspaces',0,'generation_jobs',0,'job_execution_logs',0,
            'assets',0,'asset_write_ops',0,'common_configs',0,
            'robot_library_assets',0,'job_runtime_config',0
        );
    ELSIF present_count=cardinality(names) AND regular_count=present_count THEN
        -- Every identifier is a fixed, schema-qualified statement. No dynamic
        -- SQL or caller-controlled identifier/argument is ever used.
        counts:=jsonb_build_object(
            'team_workspaces',(SELECT count(*) FROM public.team_workspaces),
            'generation_jobs',(SELECT count(*) FROM public.generation_jobs),
            'job_execution_logs',(SELECT count(*) FROM public.job_execution_logs),
            'assets',(SELECT count(*) FROM public.assets),
            'asset_write_ops',(SELECT count(*) FROM public.asset_write_ops),
            'common_configs',(SELECT count(*) FROM public.common_configs),
            'robot_library_assets',(SELECT count(*) FROM public.robot_library_assets),
            'job_runtime_config',(SELECT count(*) FROM public.job_runtime_config)
        );
        IF (counts->>'job_runtime_config')::bigint=1 THEN
            SELECT EXISTS(
                SELECT 1 FROM public.job_runtime_config
                WHERE config_id='generation' AND worker_concurrency=2
                AND worker_global_concurrency=4 AND admission_limit=2
                AND admission_window_seconds=60 AND active_poll_seconds=30
                AND callback_fallback_seconds=300 AND lease_seconds=240
                AND heartbeat_seconds=30 AND provider_age_alert_seconds=2700
                AND max_fetch_retries=5 AND updated_by='alembic'
            ) INTO bootstrap_only;
        END IF;
    ELSE
        RAISE EXCEPTION 'Historical phase-one source schema is incomplete.';
    END IF;
    RETURN jsonb_build_object(
        'legacyProjectCount',project_count,
        'legacyPhaseOnePresent',present_count>0,
        'legacyPhaseOneCounts',counts,
        'legacyPhaseOneRuntimeBootstrapOnly',bootstrap_only
    );
END
$function$
"""


def upgrade():
    conn = op.get_bind()
    conn.exec_driver_sql(CREATE_COUNTER)
    conn.exec_driver_sql("REVOKE ALL ON FUNCTION workshop.legacy_source_counts() FROM PUBLIC")


def downgrade():
    # Removing this operational helper neither changes old/new rows nor drops
    # other schema objects; the previous migration still owns its safe guard.
    op.execute("DROP FUNCTION workshop.legacy_source_counts() RESTRICT")
