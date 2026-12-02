"""项目教练的岗位选择、简历和对话轮次。"""
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE coach_documents ADD COLUMN coach_memory boolean NOT NULL DEFAULT false")
    op.execute("""UPDATE coach_documents SET coach_memory=true
        WHERE name IN ('AGENTS.md', '岗位要求.md', '学习计划.md', '学习进度.md')""")
    op.execute("""ALTER TABLE coach_projects
        ADD COLUMN resume_id bigint REFERENCES resumes(id) ON DELETE SET NULL,
        ADD COLUMN targets jsonb NOT NULL DEFAULT '[]',
        ADD COLUMN revision bigint NOT NULL DEFAULT 0""")
    op.execute("""ALTER TABLE coach_messages
        ADD COLUMN role text NOT NULL DEFAULT 'user' CHECK (role IN ('user','assistant')),
        ADD COLUMN turn_id uuid,
        ADD UNIQUE(project_id, turn_id, role)""")


def downgrade() -> None:
    op.execute("ALTER TABLE coach_documents DROP COLUMN coach_memory")
    op.execute("ALTER TABLE coach_messages DROP COLUMN turn_id, DROP COLUMN role")
    op.execute("ALTER TABLE coach_projects DROP COLUMN revision, DROP COLUMN targets, DROP COLUMN resume_id")
