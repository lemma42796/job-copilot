"""按事件去重，兼容滚动升级期间仍使用 0040 的旧进程。"""

from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE llm_write_events (
            event_id uuid PRIMARY KEY,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    op.drop_table("llm_write_events")
