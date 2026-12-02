"""项目 Markdown 的版本索引和持久投递任务。"""
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE coach_index_tasks (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        document_id bigint NOT NULL REFERENCES coach_documents(id) ON DELETE CASCADE,
        version integer NOT NULL,
        state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','building','ready','failed')),
        published boolean NOT NULL DEFAULT false,
        attempts integer NOT NULL DEFAULT 0,
        available_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE(document_id,version)
    )""")
    op.execute("""CREATE INDEX ix_coach_index_outbox ON coach_index_tasks(available_at,id)
        WHERE NOT published AND state IN ('pending','building')""")
    op.execute("""CREATE TABLE coach_index_chunks (
        task_id bigint NOT NULL REFERENCES coach_index_tasks(id) ON DELETE CASCADE,
        ordinal integer NOT NULL, heading text NOT NULL, content text NOT NULL,
        embedding vector(1024), PRIMARY KEY(task_id,ordinal)
    )""")
    op.execute("""CREATE INDEX ix_coach_chunks_missing ON coach_index_chunks(task_id, ordinal)
        WHERE embedding IS NULL""")
    op.execute("""CREATE FUNCTION enqueue_coach_document() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO coach_index_tasks(document_id,version) VALUES (NEW.id,NEW.version);
            RETURN NEW;
        END; $$""")
    op.execute("""CREATE TRIGGER coach_document_index AFTER INSERT OR UPDATE OF version
        ON coach_documents FOR EACH ROW EXECUTE FUNCTION enqueue_coach_document()""")
    op.execute("INSERT INTO coach_index_tasks(document_id,version) SELECT id,version FROM coach_documents")


def downgrade() -> None:
    op.execute("DROP TRIGGER coach_document_index ON coach_documents")
    op.execute("DROP FUNCTION enqueue_coach_document()")
    op.drop_table("coach_index_chunks")
    op.drop_table("coach_index_tasks")
