"""记录项目模拟面试的场次与消息用途。"""
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE coach_messages
        ADD COLUMN interview_id uuid,
        ADD COLUMN interview_action text CHECK (interview_action IN ('start','answer','finish')),
        ADD CHECK ((interview_id IS NULL) = (interview_action IS NULL))""")
    op.execute("""CREATE INDEX ix_coach_messages_interview
        ON coach_messages(project_id, interview_id, id) WHERE interview_id IS NOT NULL""")


def downgrade() -> None:
    op.execute("ALTER TABLE coach_messages DROP COLUMN interview_action, DROP COLUMN interview_id")
