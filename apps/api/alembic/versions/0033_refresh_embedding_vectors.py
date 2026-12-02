"""使笔记、项目索引和语义缓存切换到新模型的向量空间。"""

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def _invalidate_vectors() -> None:
    op.execute("""
        UPDATE note_chunks
        SET embedding = NULL, embed_model = NULL, embed_version = NULL
        WHERE embedding IS NOT NULL
    """)
    op.execute("""
        WITH invalidated AS (
            UPDATE coach_index_chunks
            SET embedding = NULL
            WHERE embedding IS NOT NULL
            RETURNING task_id
        )
        UPDATE coach_index_tasks AS task
        SET state = 'building', published = false, attempts = 0, available_at = now()
        FROM coach_documents AS document
        WHERE task.document_id = document.id AND task.version = document.version
          AND task.id IN (SELECT task_id FROM invalidated)
    """)
    op.execute("""
        UPDATE llm_response_cache
        SET request_embedding = NULL
        WHERE request_embedding IS NOT NULL
    """)


def upgrade() -> None:
    _invalidate_vectors()


def downgrade() -> None:
    _invalidate_vectors()
