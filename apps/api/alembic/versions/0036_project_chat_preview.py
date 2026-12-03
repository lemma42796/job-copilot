"""保存对话当前输出及完成后的推理摘要。"""
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE coach_turn_runs ADD COLUMN preview jsonb")
    op.execute("""CREATE FUNCTION notify_project_turn_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('project_turn_change', NEW.id::text);
            RETURN NEW;
        END;
    $$""")
    op.execute("""CREATE TRIGGER project_turn_change AFTER UPDATE OF state, preview ON coach_turn_runs
        FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state OR OLD.preview IS DISTINCT FROM NEW.preview)
        EXECUTE FUNCTION notify_project_turn_change()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER project_turn_change ON coach_turn_runs")
    op.execute("DROP FUNCTION notify_project_turn_change()")
    op.execute("ALTER TABLE coach_turn_runs DROP COLUMN preview")
