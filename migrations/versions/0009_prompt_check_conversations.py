"""Bounded, authoritative multi-turn PromptCheck receipts."""

from alembic import op

revision = "0009_prompt_check_conversations"
down_revision = "0008_surface_cut_intents"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE workshop.prompt_check_conversations (
          id uuid PRIMARY KEY,
          workspace_id uuid NOT NULL REFERENCES workshop.team_workspaces(id),
          actor_nt text NOT NULL CHECK(length(actor_nt) BETWEEN 1 AND 128),
          model_name text NOT NULL CHECK(length(model_name) BETWEEN 1 AND 128),
          locale text NOT NULL,
          last_request_id uuid NOT NULL,
          request_ids uuid[] NOT NULL CHECK(cardinality(request_ids) BETWEEN 1 AND 65),
          input_sha text NOT NULL CHECK(input_sha ~ '^[a-f0-9]{64}$'),
          history_sha text NOT NULL CHECK(history_sha ~ '^[a-f0-9]{64}$'),
          response jsonb NOT NULL CHECK(jsonb_typeof(response)='object'
             AND octet_length(response::text)<=131072),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          expires_at timestamptz NOT NULL,
          UNIQUE(workspace_id,actor_nt,last_request_id),
          CHECK(expires_at>created_at)
        )
    """)
    op.execute("CREATE INDEX prompt_check_conversation_expiry ON workshop.prompt_check_conversations(expires_at,id)")


def downgrade():
    # Conversation receipts are ephemeral; jobs and their durable receipts are not.
    op.execute("DROP TABLE workshop.prompt_check_conversations RESTRICT")
