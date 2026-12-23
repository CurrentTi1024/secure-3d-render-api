"""V2.4 Text callback extends two runtime scope checks; keeps nine domain tables."""

from alembic import op

revision = "0006_text_callback_scope"
down_revision = "0005_v24_iso_views"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE workshop.job_runtime_config DROP CONSTRAINT v24_protocol_scope")
    # 0004's inline admission_open check was assigned a name by PostgreSQL.
    op.execute("""DO $$ DECLARE cname text; n integer; BEGIN
        SELECT count(*), min(conname::text) INTO n,cname FROM pg_constraint
        WHERE conrelid='workshop.job_runtime_config'::regclass AND contype='c'
          AND pg_get_constraintdef(oid) LIKE '%admission_open%';
        IF n<>1 THEN RAISE EXCEPTION 'Unexpected admission_open scope constraint'; END IF;
        EXECUTE format('ALTER TABLE workshop.job_runtime_config DROP CONSTRAINT %I',cname);
    END $$""")
    op.execute("""ALTER TABLE workshop.job_runtime_config
       ADD CONSTRAINT v24_protocol_scope CHECK(scope IN ('image_video','text') OR provider_protocol='receipt_v23'),
       ADD CONSTRAINT v24_admission_scope CHECK(scope IN ('image_video','text') OR admission_open)""")


def downgrade():
    op.execute(
        "LOCK TABLE workshop.job_runtime_config, workshop.job_execute_log, workshop.generation_jobs IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM workshop.job_runtime_config
        WHERE scope='text' AND (provider_protocol<>'receipt_v23' OR NOT admission_open))
        OR EXISTS(SELECT 1 FROM workshop.job_execute_log e JOIN workshop.generation_jobs j ON j.id=e.job_id
          WHERE j.source_type='text' AND e.receipt_key IS NOT NULL)
        THEN RAISE EXCEPTION 'Cannot downgrade while Text callback evidence or gate exists'; END IF; END $$""")
    op.execute("""ALTER TABLE workshop.job_runtime_config DROP CONSTRAINT v24_protocol_scope,
      DROP CONSTRAINT v24_admission_scope,
      ADD CONSTRAINT v24_protocol_scope CHECK(scope='image_video' OR provider_protocol='receipt_v23'),
      ADD CONSTRAINT v24_admission_scope CHECK(scope='image_video' OR admission_open)""")
