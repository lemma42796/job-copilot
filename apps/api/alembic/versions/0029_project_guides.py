"""给已有面试项目补上文档规则和导航。"""
import sqlalchemy as sa
from alembic import op

from jobcopilot_api.project_memory import PROJECT_GUIDE_V1

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.get_bind().execute(sa.text("""
        INSERT INTO coach_documents (project_id, name, content)
        SELECT id, 'AGENTS.md', :guide FROM coach_projects
        ON CONFLICT (project_id, name) DO NOTHING
    """), {"guide": PROJECT_GUIDE_V1})


def downgrade() -> None:
    # 数据补全无需撤销，项目文档可能已经被用户编辑。
    pass
