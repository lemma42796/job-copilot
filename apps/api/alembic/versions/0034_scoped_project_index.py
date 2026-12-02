"""改为按需生成项目向量，退役旧刷题任务与全文索引。"""

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TRIGGER coach_document_index ON coach_documents")
    op.execute("DROP FUNCTION enqueue_coach_document()")
    op.execute("ALTER TABLE coach_index_tasks ADD COLUMN whole_document boolean NOT NULL DEFAULT false")
    # 已发布的整份索引可继续使用，旧任务只保留已经写入的向量。
    op.execute("UPDATE coach_index_tasks SET whole_document=true WHERE state='ready'")
    op.execute("DELETE FROM coach_index_chunks WHERE embedding IS NULL")
    op.execute("""
        DELETE FROM coach_index_tasks t WHERE t.state<>'ready'
        AND NOT EXISTS (SELECT 1 FROM coach_index_chunks c WHERE c.task_id=t.id)
    """)
    op.execute("""
        UPDATE coach_index_tasks SET state='ready', published=true WHERE state<>'ready'
    """)
    op.execute("""
        UPDATE jobs SET status='failed', finished_at=now(), updated_at=now(),
            error_code='feature_retired', error_detail='旧刷题功能已下线'
        WHERE kind IN ('quiz_create','answer_turn','session_finish','session_submit')
            AND status IN ('queued','running')
    """)
    op.drop_index("ix_note_chunks_content_tsv", table_name="note_chunks")
    op.drop_column("note_chunks", "content_tsv")


def downgrade() -> None:
    op.execute("""
        ALTER TABLE note_chunks ADD COLUMN content_tsv tsvector
        GENERATED ALWAYS AS (to_tsvector('simple', public.char_ngrams(content))) STORED
    """)
    op.create_index("ix_note_chunks_content_tsv", "note_chunks", ["content_tsv"], postgresql_using="gin")
    # 部分索引不能被旧版视为整份，再次请求时由旧版重建。
    op.execute("DELETE FROM coach_index_tasks WHERE NOT whole_document")
    op.drop_column("coach_index_tasks", "whole_document")
    op.execute("""
        CREATE FUNCTION enqueue_coach_document() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO coach_index_tasks(document_id,version) VALUES (NEW.id,NEW.version);
            RETURN NEW;
        END; $$
    """)
    op.execute("""
        CREATE TRIGGER coach_document_index AFTER INSERT OR UPDATE OF version
        ON coach_documents FOR EACH ROW EXECUTE FUNCTION enqueue_coach_document()
    """)
    op.execute("""
        INSERT INTO coach_index_tasks(document_id,version) SELECT id,version FROM coach_documents
        ON CONFLICT DO NOTHING
    """)
