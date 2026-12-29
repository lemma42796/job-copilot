"""每个日志写入进程只保存最后提交的批号。"""

from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE llm_write_offsets (
            writer_id uuid PRIMARY KEY,
            batch_no bigint NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    op.drop_table("llm_write_offsets")
