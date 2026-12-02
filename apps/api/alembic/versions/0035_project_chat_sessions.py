"""项目聊天会话、可恢复的教练回合与执行日志。"""
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE coach_sessions (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        project_id bigint NOT NULL REFERENCES coach_projects(id) ON DELETE CASCADE,
        title varchar(80) NOT NULL,
        is_default boolean NOT NULL DEFAULT false,
        UNIQUE (id, project_id)
    )""")
    op.execute("CREATE UNIQUE INDEX uq_coach_sessions_default ON coach_sessions(project_id) WHERE is_default")
    op.execute("CREATE INDEX ix_coach_sessions_project ON coach_sessions(project_id, id)")
    op.execute("""INSERT INTO coach_sessions(project_id, title, is_default)
        SELECT id, '默认会话', true FROM coach_projects""")
    op.execute("ALTER TABLE coach_messages ADD COLUMN session_id bigint")
    op.execute("""UPDATE coach_messages m SET session_id=s.id FROM coach_sessions s
        WHERE s.project_id=m.project_id""")
    op.execute("""ALTER TABLE coach_messages ALTER COLUMN session_id SET NOT NULL,
        ADD FOREIGN KEY (session_id, project_id) REFERENCES coach_sessions(id, project_id) ON DELETE CASCADE""")
    op.execute("CREATE INDEX ix_coach_messages_session ON coach_messages(session_id, id)")
    op.execute("""CREATE TABLE coach_turn_runs (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        session_id bigint NOT NULL REFERENCES coach_sessions(id) ON DELETE CASCADE,
        turn_id uuid NOT NULL UNIQUE,
        payload jsonb NOT NULL,
        state text NOT NULL CHECK (state IN ('queued','running','pausing','paused','interrupted','succeeded','failed')),
        error text,
        lease_key uuid,
        lease_until timestamptz,
        published boolean NOT NULL DEFAULT false,
        UNIQUE (id, session_id)
    )""")
    op.execute("""CREATE UNIQUE INDEX uq_coach_turn_runs_open ON coach_turn_runs(session_id)
        WHERE state IN ('queued','running','pausing','paused','interrupted')""")
    op.execute("CREATE INDEX ix_coach_turn_runs_session ON coach_turn_runs(session_id, id DESC)")
    op.execute("CREATE INDEX ix_coach_turn_runs_dispatch ON coach_turn_runs(id) WHERE state='queued' AND NOT published")
    op.execute("CREATE INDEX ix_coach_turn_runs_lease ON coach_turn_runs(lease_until) WHERE lease_until IS NOT NULL")
    op.execute("""CREATE TABLE coach_session_events (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        session_id bigint NOT NULL REFERENCES coach_sessions(id) ON DELETE CASCADE,
        run_id bigint,
        kind text NOT NULL,
        step_key text,
        data jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY (run_id, session_id) REFERENCES coach_turn_runs(id, session_id) ON DELETE CASCADE,
        UNIQUE (run_id, step_key)
    )""")
    op.execute("CREATE INDEX ix_coach_session_events_session ON coach_session_events(session_id, id DESC)")
    op.execute("""CREATE INDEX ix_coach_session_events_summary ON coach_session_events(session_id, id DESC)
        WHERE kind='history_summary'""")
    op.execute("""CREATE UNIQUE INDEX uq_coach_session_events_control ON coach_session_events(session_id, step_key)
        WHERE kind='user_control'""")
    op.execute("""INSERT INTO coach_session_events(session_id,kind,data)
        SELECT session_id, role || '_message', jsonb_build_object(
            'content',content,'turn_id',turn_id,'interview_id',interview_id,
            'interview_action',interview_action,'imported',true)
        FROM coach_messages ORDER BY id""")


def downgrade() -> None:
    op.execute("DROP TABLE coach_session_events")
    op.execute("DROP TABLE coach_turn_runs")
    op.execute("ALTER TABLE coach_messages DROP COLUMN session_id")
    op.execute("DROP TABLE coach_sessions")
