"""统一项目对话命名，保留任务、消息和提示词版本 ID。"""

from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None

_TABLES = (
    ("coach_projects", "projects"),
    ("coach_documents", "project_documents"),
    ("coach_messages", "project_messages"),
    ("coach_index_tasks", "project_index_tasks"),
    ("coach_index_chunks", "project_index_chunks"),
    ("coach_sessions", "project_sessions"),
    ("coach_turn_runs", "project_turn_runs"),
    ("coach_session_events", "project_session_events"),
)
_INDEXES = (
    "ix_coach_projects_owner",
    "ix_coach_messages_project",
    "ix_coach_index_outbox",
    "ix_coach_chunks_missing",
    "ix_coach_messages_interview",
    "uq_coach_sessions_default",
    "ix_coach_sessions_project",
    "ix_coach_messages_session",
    "uq_coach_turn_runs_open",
    "ix_coach_turn_runs_session",
    "ix_coach_turn_runs_dispatch",
    "ix_coach_turn_runs_lease",
    "ix_coach_session_events_session",
    "ix_coach_session_events_summary",
    "uq_coach_session_events_control",
)


def _rename_table(old: str, new: str) -> None:
    op.rename_table(old, new)
    # PostgreSQL 改表名会保留原约束名。重命名约束时关联的唯一索引会一起改名。
    op.execute(f"""
        DO $$
        DECLARE item record;
        BEGIN
            FOR item IN SELECT conname FROM pg_constraint
                WHERE conrelid = '{new}'::regclass AND starts_with(conname, '{old}_')
            LOOP
                EXECUTE format('ALTER TABLE %I RENAME CONSTRAINT %I TO %I',
                    '{new}', item.conname, '{new}' || substr(item.conname, length('{old}') + 1));
            END LOOP;
        END $$;
    """)
    if new not in ("project_index_chunks", "coach_index_chunks"):
        op.execute(f"ALTER SEQUENCE {old}_id_seq RENAME TO {new}_id_seq")


def _rename(*, reverse: bool) -> None:
    for old, new in _TABLES:
        if reverse:
            old, new = new, old
        _rename_table(old, new)

    for old in _INDEXES:
        new = old.replace("coach_projects", "projects").replace("coach_", "project_")
        if reverse:
            old, new = new, old
        op.execute(f"ALTER INDEX {old} RENAME TO {new}")

    for old, new in (("project_coach", "project_chat"), ("coach_session_summary", "project_session_summary")):
        if reverse:
            old, new = new, old
        op.execute(f"UPDATE prompt_versions SET agent_name='{new}' WHERE agent_name='{old}'")


def upgrade() -> None:
    _rename(reverse=False)
    op.alter_column("project_documents", "coach_memory", new_column_name="agent_writable")
    op.alter_column("session_answers", "coach_message", new_column_name="feedback_message")


def downgrade() -> None:
    op.alter_column("session_answers", "feedback_message", new_column_name="coach_message")
    op.alter_column("project_documents", "agent_writable", new_column_name="coach_memory")
    _rename(reverse=True)
