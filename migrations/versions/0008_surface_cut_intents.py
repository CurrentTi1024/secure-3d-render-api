"""Short-lived server-owned destructive edit intents; no user-visible versions."""

from alembic import op

revision = "0008_surface_cut_intents"
down_revision = "0007_v24_role_watermark"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE workshop.surface_cut_intents (
          id uuid PRIMARY KEY,
          asset_id uuid NOT NULL REFERENCES workshop.assets(id) ON DELETE CASCADE,
          workspace_id uuid NOT NULL REFERENCES workshop.team_workspaces(id),
          actor_nt text NOT NULL CHECK(length(actor_nt) BETWEEN 1 AND 128),
          admin_grant_id uuid, -- Only delegated authority at preview time; not a separate authority source.
          source_revision bigint NOT NULL CHECK(source_revision>=0),
          source_sha text NOT NULL CHECK(source_sha ~ '^[a-f0-9]{64}$'),
          derived_sha text NOT NULL CHECK(derived_sha ~ '^[a-f0-9]{64}$' AND derived_sha<>source_sha),
          recipe jsonb NOT NULL CHECK(jsonb_typeof(recipe)='object' AND octet_length(recipe::text)<=2048),
          result_faces integer NOT NULL CHECK(result_faces BETWEEN 1 AND 1000000),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          expires_at timestamptz NOT NULL,
          UNIQUE(workspace_id,actor_nt),
          CHECK(expires_at>created_at AND expires_at<=created_at+interval '5 minutes')
        )
    """)
    op.execute(
        "CREATE INDEX surface_cut_intent_expiry ON workshop.surface_cut_intents(expires_at,id)"
    )


def downgrade():
    # Only ephemeral edit intents are dropped; authoritative assets and write receipts remain.
    op.execute("LOCK TABLE workshop.asset_write_ops IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN IF EXISTS(
        SELECT 1 FROM workshop.asset_write_ops WHERE finished_at IS NULL
          AND staging_map->>'operation'='surface-cut'
    ) THEN RAISE EXCEPTION 'Cannot downgrade while surface cut writes remain active';
    END IF; END $$""")
    op.execute("DROP TABLE workshop.surface_cut_intents RESTRICT")
