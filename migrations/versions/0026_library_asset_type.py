"""Distinguish standard robots from resizable static Fab library instances."""
from alembic import op

revision = "0026_library_asset_type"
down_revision = "0025_job_delete"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE workbench.robot_library_assets
        ADD COLUMN asset_type text NOT NULL DEFAULT 'robot'
    """)
    op.execute("""
        ALTER TABLE workbench.robot_library_assets
        ADD CONSTRAINT robot_library_assets_asset_type_check
        CHECK (asset_type='robot' OR (asset_type='fab_static' AND format='glb'))
    """)
    op.execute("""
        COMMENT ON COLUMN workbench.robot_library_assets.asset_type IS
          'robot: calibrated standard library model (default); fab_static: static GLB, instance resizing only; never modifies original library model.'
    """)


def downgrade():
    raise RuntimeError("Forward-only migration; static library types and pinned instance permissions must not be erased.")
