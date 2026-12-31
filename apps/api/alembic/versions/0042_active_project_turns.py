"""Allow new questions after a pause without deleting the original run."""
from alembic import op

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE UNIQUE INDEX uq_project_turn_runs_active ON project_turn_runs(session_id)
        WHERE state IN ('queued','running','pausing')""")
    op.drop_index("uq_project_turn_runs_open", table_name="project_turn_runs")


def downgrade() -> None:
    # Refuse downgrade if restoring the old constraint would require deleting history.
    op.execute("""CREATE UNIQUE INDEX uq_project_turn_runs_open ON project_turn_runs(session_id)
        WHERE state IN ('queued','running','pausing','paused','interrupted')""")
    op.drop_index("uq_project_turn_runs_active", table_name="project_turn_runs")
