"""独立的面试项目、Markdown 原文和对话记录。"""
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE coach_projects (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name varchar(120) NOT NULL
        )
    """)
    op.create_index("ix_coach_projects_owner", "coach_projects", ["user_id", "id"])
    op.execute("""
        CREATE TABLE coach_documents (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            project_id bigint NOT NULL REFERENCES coach_projects(id) ON DELETE CASCADE,
            name varchar(255) NOT NULL,
            content text NOT NULL,
            version integer NOT NULL DEFAULT 1,
            UNIQUE(project_id, name)
        )
    """)
    op.execute("""
        CREATE TABLE coach_messages (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            project_id bigint NOT NULL REFERENCES coach_projects(id) ON DELETE CASCADE,
            content text NOT NULL
        )
    """)
    op.create_index("ix_coach_messages_project", "coach_messages", ["project_id", "id"])


def downgrade() -> None:
    op.drop_table("coach_messages")
    op.drop_table("coach_documents")
    op.drop_table("coach_projects")
