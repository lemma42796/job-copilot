"""删除旧通用任务和事件。降级只能恢复空表。"""

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE jobs, job_events IN ACCESS EXCLUSIVE MODE NOWAIT")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM jobs WHERE status IN ('queued', 'running')) THEN
            RAISE EXCEPTION 'Drain legacy jobs before upgrading to 0039';
        END IF;
    END $$""")
    op.drop_table("job_events")
    op.drop_table("jobs")


def downgrade() -> None:
    # 只复用旧任务表的建表逻辑，避免重新执行 0025 的用户迁移。
    script = op.get_context().script
    script.get_revision("0025").module._create_jobs()
    script.get_revision("0027").module.upgrade()
