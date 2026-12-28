"""模型请求冻结、结算与对账。历史调用不参与补扣。"""
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE user_balances ADD COLUMN frozen_cny numeric(14,6) NOT NULL DEFAULT 0
        CHECK (frozen_cny >= 0 AND (frozen_cny = 0 OR frozen_cny <= balance_cny))""")
    op.execute("""ALTER TABLE llm_calls
        ADD COLUMN reserved_cny numeric(14,6) NOT NULL DEFAULT 0 CHECK (reserved_cny >= 0),
        ADD COLUMN billing_status text CHECK (billing_status IN
            ('reserved','review','pending','charged','released')),
        ADD COLUMN billing_channel text""")
    op.execute("""CREATE INDEX ix_llm_calls_unsettled ON llm_calls(billing_status, id)
        WHERE billing_status IN ('reserved','pending','review')""")
    op.execute("""CREATE UNIQUE INDEX uq_charge_per_call ON balance_transactions(llm_call_id)
        WHERE kind='charge' AND llm_call_id IS NOT NULL""")
    op.execute("""CREATE INDEX ix_project_turn_runs_active ON project_turn_runs(id)
        WHERE state IN ('queued','running','pausing')""")


def downgrade() -> None:
    op.execute("LOCK TABLE user_balances, llm_calls IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM user_balances WHERE frozen_cny <> 0) THEN
            RAISE EXCEPTION 'Unsettled model requests remain';
        END IF;
    END $$""")
    op.execute("DROP INDEX ix_project_turn_runs_active")
    op.execute("DROP INDEX uq_charge_per_call")
    op.execute("ALTER TABLE llm_calls DROP COLUMN billing_status, DROP COLUMN billing_channel, DROP COLUMN reserved_cny")
    op.execute("ALTER TABLE user_balances DROP COLUMN frozen_cny")
