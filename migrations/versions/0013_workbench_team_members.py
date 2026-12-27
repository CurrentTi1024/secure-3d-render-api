"""Consolidate team roster and audit fields into one workspace row.

Stop old application/worker instances, verify a backup, and reconcile any
previously inactive team with membership or unfinished work before upgrading.
"""
from alembic import op
from sqlalchemy import text

revision = "0013_workbench_team_members"
down_revision = "0012_workbench_user_roles"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    # Exclude concurrent old membership and work admission during cutover.
    op.execute("""LOCK TABLE workbench.team_workspaces, workbench.generation_jobs,
        workbench.job_execute_log, workbench.assets, workbench.asset_write_ops,
        workbench.surface_cut_intents IN ACCESS EXCLUSIVE MODE""")
    blocked = db.scalar(text("""SELECT EXISTS(
        SELECT 1 FROM workbench.team_workspaces w WHERE NOT w.is_active AND (
            cardinality(w.member_nt)>0
            OR EXISTS(SELECT 1 FROM workbench.generation_jobs j
                WHERE j.workspace_id=w.id AND (
                    j.input_state IN ('uploading','deleting')
                    OR (j.input_state='ready' AND NOT EXISTS(
                        SELECT 1 FROM workbench.job_execute_log e WHERE e.job_id=j.id
                    ))
                ))
            OR EXISTS(SELECT 1 FROM workbench.job_execute_log j
                WHERE j.workspace_id=w.id AND j.finished_at IS NULL)
            OR EXISTS(SELECT 1 FROM workbench.assets a
                WHERE a.workspace_id=w.id AND a.state IN ('staging','pending_review'))
            OR EXISTS(SELECT 1 FROM workbench.asset_write_ops o JOIN workbench.assets a
                ON a.id=o.asset_id WHERE a.workspace_id=w.id AND o.finished_at IS NULL)
            OR EXISTS(SELECT 1 FROM workbench.surface_cut_intents i
                WHERE i.workspace_id=w.id AND i.expires_at>clock_timestamp())
        ))"""))
    if blocked:
        raise RuntimeError(
            "Team cutover refused: previously inactive teams still have members or "
            "unfinished work. Verify backup and explicitly reconcile their roster/work "
            "before retrying; no inactive membership will be activated automatically."
        )

    # Python's Unicode printability rules are stricter than some PostgreSQL
    # locale-specific POSIX character classes. Do not silently migrate legacy
    # format/control characters or multidimensional arrays into authorization.
    for members in db.execute(text(
        "SELECT member_nt FROM workbench.team_workspaces"
    )).scalars().yield_per(100):
        if not isinstance(members, list) or len(members)>1000 or not all(
            isinstance(nt, str) and 1<=len(nt)<=128 and nt==nt.strip() and nt.isprintable()
            for nt in members
        ) or len(set(members))!=len(members):
            raise RuntimeError(
                "Team cutover refused: legacy NT roster is not unique, printable or bounded. "
                "Verify backup and reconcile the malformed roster before retrying."
            )

    # Reuse exactly the same JSON shape check for the migrated and future rows.
    # Function is immutable, bounded by the maximum number of roster entries.
    op.execute("""
        CREATE FUNCTION workbench.valid_team_members(v jsonb) RETURNS boolean
        LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
        DECLARE m jsonb; nt text; username text; seen text[]:=ARRAY[]::text[];
        BEGIN
          IF jsonb_typeof(v) IS DISTINCT FROM 'array' THEN RETURN false; END IF;
          IF jsonb_array_length(v)>1000 THEN RETURN false; END IF;
          FOR m IN SELECT value FROM jsonb_array_elements(v) LOOP
            IF jsonb_typeof(m) IS DISTINCT FROM 'object' THEN RETURN false; END IF;
            IF (SELECT count(*) FROM jsonb_object_keys(m))<>2
                OR NOT (m ?& ARRAY['nt','username'])
                OR jsonb_typeof(m->'nt') IS DISTINCT FROM 'string'
                OR jsonb_typeof(m->'username') NOT IN ('string','null')
                THEN RETURN false; END IF;
            nt:=m->>'nt';
            username:=m->>'username';
            IF length(nt) NOT BETWEEN 1 AND 128 OR nt ~ U&'[\\0001-\\001F\\007F-\\009F]'
                OR nt ~ '^[[:space:]]|[[:space:]]$'
                OR nt=ANY(seen) THEN RETURN false; END IF;
            IF username IS NOT NULL AND (
                length(username) NOT BETWEEN 1 AND 256 OR username ~ U&'[\\0001-\\001F\\007F-\\009F]'
                OR username ~ '^[[:space:]]|[[:space:]]$'
            ) THEN RETURN false; END IF;
            seen:=array_append(seen,nt);
          END LOOP;
          RETURN true;
        END $$
    """)
    invalid = db.scalar(text("""SELECT EXISTS(
        SELECT 1 FROM workbench.team_workspaces w
        WHERE NOT workbench.valid_team_members(COALESCE((
            SELECT jsonb_agg(jsonb_build_object('nt',n,'username',NULL) ORDER BY n COLLATE "C")
            FROM unnest(w.member_nt) AS n
        ),'[]'::jsonb)))"""))
    if invalid:
        raise RuntimeError(
            "Team cutover refused: legacy NT roster is not unique, printable or bounded. "
            "Verify backup and reconcile the malformed roster before retrying."
        )
    op.execute("""
        ALTER TABLE workbench.team_workspaces
            ADD COLUMN members jsonb,
            ADD COLUMN create_time timestamptz,
            ADD COLUMN update_time timestamptz,
            ADD COLUMN update_nt text
    """)
    # Legacy creation time and operator are genuinely unknown; do not fabricate.
    op.execute("""
        UPDATE workbench.team_workspaces w
        SET members=COALESCE((
                SELECT jsonb_agg(jsonb_build_object('nt',n,'username',NULL) ORDER BY n COLLATE "C")
                FROM unnest(w.member_nt) AS n
            ),'[]'::jsonb),
            update_time=w.roster_updated_at,
            read_only=w.read_only OR NOT w.is_active
    """)
    op.execute("""
        ALTER TABLE workbench.team_workspaces
            ALTER COLUMN members SET NOT NULL,
            ALTER COLUMN members SET DEFAULT '[]'::jsonb,
            ALTER COLUMN create_time SET DEFAULT clock_timestamp(),
            ALTER COLUMN update_time SET NOT NULL,
            ALTER COLUMN update_time SET DEFAULT clock_timestamp(),
            ADD CONSTRAINT team_valid_members CHECK(workbench.valid_team_members(members)),
            ADD CONSTRAINT team_update_nt_valid CHECK(update_nt IS NULL OR (
                length(update_nt) BETWEEN 1 AND 128
                AND update_nt !~ U&'[\\0001-\\001F\\007F-\\009F]'
                AND update_nt !~ '^[[:space:]]|[[:space:]]$'
            )),
            ADD CONSTRAINT team_audit_known_for_new CHECK(create_time IS NULL OR (
                update_nt IS NOT NULL AND update_time>=create_time
            )),
            DROP COLUMN member_nt RESTRICT,
            DROP COLUMN is_active RESTRICT,
            DROP COLUMN roster_revision RESTRICT,
            DROP COLUMN roster_updated_at RESTRICT
    """)
    op.execute("""CREATE INDEX team_members_json_idx ON workbench.team_workspaces
        USING gin(members jsonb_path_ops)""")


def downgrade():
    raise RuntimeError(
        "Team roster cutover is irreversible; restore a verified pre-cutover backup."
    )
