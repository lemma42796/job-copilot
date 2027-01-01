"""Integration test: DBCallLogger writes through to `llm_calls`.

Spins a real `pgvector/pgvector:pg16` container, runs alembic to head,
then drives `BaseLLMClient + DBCallLogger + DummyProvider` end-to-end
and asserts the row count + critical columns. The fourth test exercises
the load-bearing isolation guarantee (ADR-0004 D4): a business
transaction that rolls back must NOT take the cost log down with it.

Tagged `integration`; CI excludes it from the unit-coverage path the
same way `test_migrations.py` is.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from tenacity.wait import wait_none
from testcontainers.postgres import PostgresContainer

from jobcopilot_api.llm.client import BaseLLMClient
from jobcopilot_api.llm.db_logger import DBCallLogger
from jobcopilot_api.llm.errors import LLMSchemaInvalidError, LLMTimeoutError
from jobcopilot_api.llm.providers.dummy import DummyProvider
from jobcopilot_api.llm.tiers import Tier

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


class _Schema(BaseModel):
    title: str


@pytest.fixture(scope="module")
def _container() -> Iterator[str]:
    container = (
        PostgresContainer(image="pgvector/pgvector:pg16")
        .with_env("POSTGRES_USER", "jobcopilot")
        .with_env("POSTGRES_PASSWORD", "jobcopilot")
        .with_env("POSTGRES_DB", "jobcopilot")
    )
    container.start()
    try:
        sync_url = container.get_connection_url()
        async_url = sync_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://").replace(
            "postgresql://", "postgresql+asyncpg://"
        )

        cfg = Config(str(ALEMBIC_INI))
        cfg.set_main_option("script_location", str(ALEMBIC_INI.parent / "alembic"))
        cfg.set_main_option("sqlalchemy.url", async_url)
        command.upgrade(cfg, "head")

        yield async_url
    finally:
        container.stop()


@pytest.fixture
async def engine(_container: str) -> AsyncIterator[AsyncEngine]:
    """Function-scope on purpose: pytest-asyncio gives each test its own
    event loop, and asyncpg connections cannot cross loops. Container is
    still module-scope so we don't restart Postgres per test.
    """
    eng = create_async_engine(_container, future=True)
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
async def _truncate_llm_calls(engine: AsyncEngine) -> AsyncIterator[None]:
    yield
    async with engine.begin() as conn:
        # 重置调用 ID 时同步清除扣费流水，避免下一用例复用已有扣费记录的 ID。
        await conn.execute(
            sa.text("TRUNCATE TABLE balance_transactions, llm_calls RESTART IDENTITY CASCADE")
        )


@pytest.fixture
def sessionmaker_(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def client_pair(
    sessionmaker_: async_sessionmaker[AsyncSession],
) -> tuple[BaseLLMClient, DummyProvider]:
    dummy = DummyProvider()
    db_logger = DBCallLogger(sessionmaker=sessionmaker_)
    client = BaseLLMClient(provider=dummy, logger=db_logger, retry_wait=wait_none())
    return client, dummy


async def _llm_call_count(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        cur = await conn.execute(sa.text("SELECT count(*) FROM llm_calls"))
        return int(cur.scalar_one())


async def _user_count_by_email(engine: AsyncEngine, email: str) -> int:
    async with engine.connect() as conn:
        cur = await conn.execute(
            sa.text("SELECT count(*) FROM users WHERE email = :email"), {"email": email}
        )
        return int(cur.scalar_one())


@pytest.mark.integration
async def test_success_call_writes_one_success_row(
    engine: AsyncEngine, client_pair: tuple[BaseLLMClient, DummyProvider]
) -> None:
    client, dummy = client_pair
    dummy.queue(content="hello", tokens_in=120, tokens_out=18, cached_tokens=10)

    result = await client.complete(
        feature="jd_parse",
        tier=Tier.CHEAP,
        system="sys",
        user="usr",
        user_id=None,
        trace_id="trace-success",
        related_entity="jd",
        related_id=42,
    )
    assert result.success is True

    assert await _llm_call_count(engine) == 1
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                sa.text(
                    "SELECT feature, tier, model, success, tokens_in, "
                    "       cached_tokens, tokens_out, error_code, "
                    "       trace_id, related_entity, related_id "
                    "FROM llm_calls"
                )
            )
        ).one()
    assert row.feature == "jd_parse"
    assert row.tier == "cheap"
    assert row.model == "qwen3.8-flash"
    assert row.success is True
    assert row.tokens_in == 120
    assert row.cached_tokens == 10
    assert row.tokens_out == 18
    assert row.error_code is None
    assert row.trace_id == "trace-success"
    assert row.related_entity == "jd"
    assert row.related_id == 42


@pytest.mark.integration
async def test_timeout_writes_failed_row_with_zero_cost(
    engine: AsyncEngine, client_pair: tuple[BaseLLMClient, DummyProvider]
) -> None:
    client, dummy = client_pair
    for _ in range(3):  # tenacity max_attempts=3
        dummy.queue_error(LLMTimeoutError("simulated"))

    with pytest.raises(LLMTimeoutError):
        await client.complete(
            feature="jd_parse",
            tier=Tier.CHEAP,
            system="sys",
            user="usr",
        )

    async with engine.connect() as conn:
        row = (
            await conn.execute(
                sa.text(
                    "SELECT success, error_code, cost_cny, tokens_in, tokens_out FROM llm_calls"
                )
            )
        ).one()
    assert row.success is False
    assert row.error_code == "timeout"
    assert row.cost_cny == 0
    assert row.tokens_in == 0
    assert row.tokens_out == 0


@pytest.mark.integration
async def test_schema_invalid_writes_failed_row(
    engine: AsyncEngine, client_pair: tuple[BaseLLMClient, DummyProvider]
) -> None:
    client, dummy = client_pair
    dummy.queue(content="not-json", tokens_in=20, tokens_out=4)
    dummy.queue(content="also-not-json", tokens_in=30, tokens_out=10)

    with pytest.raises(LLMSchemaInvalidError):
        await client.complete(
            feature="jd_parse",
            tier=Tier.CHEAP,
            system="sys",
            user="usr",
            response_schema=_Schema,
        )

    async with engine.connect() as conn:
        row = (
            await conn.execute(
                sa.text("SELECT success, error_code, tokens_in, tokens_out FROM llm_calls")
            )
        ).one()
    assert row.success is False
    assert row.error_code == "schema_invalid"
    # Both attempts billed (Schema repair retry tokens accumulated):
    assert row.tokens_in == 50
    assert row.tokens_out == 14


async def _do_business_work_then_rollback(
    *,
    sessionmaker_: async_sessionmaker[AsyncSession],
    client: BaseLLMClient,
    sentinel_email: str,
) -> None:
    async with sessionmaker_() as biz, biz.begin():
        await biz.execute(
            sa.text(
                "INSERT INTO users (email, locale, password_hash) VALUES (:email, 'zh-CN', 'test')"
            ),
            {"email": sentinel_email},
        )
        await client.complete(
            feature="jd_parse",
            tier=Tier.CHEAP,
            system="sys",
            user="usr",
        )
        # Trigger rollback of the business transaction.
        raise RuntimeError("forced rollback")


@pytest.mark.integration
async def test_business_rollback_does_not_drop_cost_log(
    engine: AsyncEngine,
    sessionmaker_: async_sessionmaker[AsyncSession],
    client_pair: tuple[BaseLLMClient, DummyProvider],
) -> None:
    """The load-bearing assertion of ADR-0004 D4.

    Sequence:
      1. Open a business transaction.
      2. INSERT into users.
      3. Call LLMClient (which writes llm_calls on its own session).
      4. raise -> business rollback.
      5. Assert: users row gone, llm_calls row present.
    """
    client, dummy = client_pair
    dummy.queue(content="ok", tokens_in=5, tokens_out=2)

    sentinel_email = "rollback-sentinel@test"

    with pytest.raises(RuntimeError, match="forced rollback"):
        await _do_business_work_then_rollback(
            sessionmaker_=sessionmaker_,
            client=client,
            sentinel_email=sentinel_email,
        )

    # users insert was rolled back:
    assert await _user_count_by_email(engine, sentinel_email) == 0
    # but llm_calls survived because DBCallLogger committed on its own session:
    assert await _llm_call_count(engine) == 1


@pytest.fixture
async def funded_user(sessionmaker_, monkeypatch):
    from uuid import uuid4
    from jobcopilot_api.services import model_billing

    monkeypatch.setattr(model_billing, "get_sessionmaker", lambda: sessionmaker_)
    async with sessionmaker_.begin() as db:
        owner = await db.scalar(sa.text("""
            INSERT INTO users(email,password_hash) VALUES (:email,'test') RETURNING id
        """), {"email": f"{uuid4()}@example.org"})
        await db.execute(sa.text("INSERT INTO user_balances(user_id,balance_cny) VALUES (:u,1)"), {"u": owner})
    yield owner
    async with sessionmaker_.begin() as db:
        await db.execute(sa.text("DELETE FROM users WHERE id=:u"), {"u": owner})


@pytest.mark.integration
async def test_reserve_and_settle_concurrently(funded_user, sessionmaker_):
    import asyncio
    from decimal import Decimal
    from jobcopilot_api.models.llm_call import LlmCall
    from jobcopilot_api.services import model_billing as billing
    from jobcopilot_api.services.billing_service import InsufficientBalanceError, get_balance

    async def reserve():
        call = LlmCall(user_id=funded_user, model="test", feature="test", tier="cheap",
                       billing_channel="generation")
        return await billing.reserve(call, Decimal("0.8"))

    results = await asyncio.gather(reserve(), reserve(), return_exceptions=True)
    assert sum(isinstance(r, InsufficientBalanceError) for r in results) == 1
    call_id, = [r for r in results if isinstance(r, int)]
    async with sessionmaker_.begin() as db:
        account = await get_balance(db, funded_user)
        assert (account.balance_cny, account.frozen_cny) == (Decimal("0.2"), Decimal("0.8"))
        # 模拟用量已落库，进程在结算前退出。
        await db.execute(sa.text("UPDATE llm_calls SET cost_cny=0.5,billing_status='pending' WHERE id=:id"),
                         {"id": call_id})
    assert sum(await asyncio.gather(*(billing.settle(call_id) for _ in range(8)))) == 1
    async with sessionmaker_.begin() as db:
        account = await get_balance(db, funded_user)
        assert (account.balance_cny, account.frozen_cny, account.total_spent_cny) == (Decimal("0.5"), 0, Decimal("0.5"))
        assert await db.scalar(sa.text("SELECT count(*) FROM balance_transactions WHERE user_id=:u"),
                               {"u": funded_user}) == 1


@pytest.mark.integration
async def test_timeout_requires_reconciliation(funded_user, sessionmaker_):
    from decimal import Decimal
    from jobcopilot_api.services.model_billing import reconcile

    dummy = DummyProvider()
    dummy.queue_error(LLMTimeoutError("timeout"))
    client = BaseLLMClient(provider=dummy, meter_requests=True, retry_attempts=1)
    with pytest.raises(LLMTimeoutError):
        await client.complete(feature="test", tier=Tier.CHEAP, user="hello", user_id=funded_user)
    async with sessionmaker_.begin() as db:
        call_id = await db.scalar(sa.text("SELECT id FROM llm_calls WHERE billing_status='review' AND user_id=:u"),
                                  {"u": funded_user})
        assert call_id is not None
    assert await reconcile(call_id, Decimal(0), "confirmed unbilled")
    assert not await reconcile(call_id, Decimal("0.2"), "duplicate")
    async with sessionmaker_.begin() as db:
        assert (await db.execute(sa.text("SELECT balance_cny,frozen_cny FROM user_balances WHERE user_id=:u"),
                                 {"u": funded_user})).one() == (1, 0)


@pytest.mark.integration
async def test_semantic_search_queues_missing_chunks_once(funded_user, sessionmaker_, monkeypatch):
    from jobcopilot_api.llm.embedders import StubEmbedder
    from jobcopilot_api.services import project_vectors
    from jobcopilot_api.services.project_search import SemanticSearch

    monkeypatch.setattr(project_vectors, "get_embedder", StubEmbedder)
    async with sessionmaker_() as db:
        project = await db.scalar(sa.text("""
            INSERT INTO projects(user_id,name) VALUES (:owner,'index') RETURNING id
        """), {"owner": funded_user})
        doc = await db.scalar(sa.text("""
            INSERT INTO project_documents(project_id,name,content)
            VALUES (:project,'queue.md','消息确认和补发') RETURNING id
        """), {"project": project})
        request = SemanticSearch(name="queue.md", query="消息确认")
        for _ in range(2):
            result = await project_vectors.semantic_search(db, project, funded_user, request)
            assert result["status"] == "indexing"
        assert await db.scalar(sa.text("""
            SELECT count(*) FROM project_index_tasks t JOIN project_index_chunks c ON c.task_id=t.id
            WHERE t.document_id=:doc AND t.state='building' AND NOT t.published
        """), {"doc": doc}) == 1


@pytest.mark.integration
async def test_project_queue_last_slot(funded_user, sessionmaker_, monkeypatch):
    import asyncio
    from uuid import uuid4
    from jobcopilot_api.services.project_backpressure import QueueOverloadedError
    from jobcopilot_api.services.project_sessions import TurnInput, queue_turn
    from jobcopilot_api.settings import settings

    monkeypatch.setattr(settings, "queue_high_watermark", 1)
    async with sessionmaker_.begin() as db:
        project = await db.scalar(sa.text("INSERT INTO projects(user_id,name) VALUES (:u,'test') RETURNING id"),
                                  {"u": funded_user})
        sessions = (await db.scalars(sa.text("""
            INSERT INTO project_sessions(project_id,title) VALUES (:p,'a'),(:p,'b') RETURNING id
        """), {"p": project})).all()

    async def submit(session_id, token):
        async with sessionmaker_.begin() as db:
            return await queue_turn(db, project, session_id, TurnInput(content="test", turn_id=token))

    args = [(sid, uuid4()) for sid in sessions]
    results = await asyncio.gather(*(submit(*pair) for pair in args), return_exceptions=True)
    rejected, = [i for i, row in enumerate(results) if isinstance(row, QueueOverloadedError)]
    assert results[rejected].status_code == 503
    winner = 1 - rejected
    assert (await submit(*args[winner]))["id"] == results[winner]["id"]


@pytest.mark.integration
async def test_schema_retry_bills_each_send_once(funded_user, sessionmaker_):
    dummy = DummyProvider()
    dummy.queue(content="invalid", tokens_in=100, tokens_out=30)
    dummy.queue(content='{"title":"ok"}', tokens_in=150, tokens_out=20)
    client = BaseLLMClient(provider=dummy, meter_requests=True, logger=DBCallLogger(sessionmaker_))
    await client.complete(feature="test", tier=Tier.CHEAP, user="hello",
                          user_id=funded_user, response_schema=_Schema)
    async with sessionmaker_.begin() as db:
        rows = (await db.execute(sa.text("""
            SELECT c.billing_status, c.cost_cny, t.amount_cny FROM llm_calls c
            LEFT JOIN balance_transactions t ON t.llm_call_id=c.id
            WHERE c.user_id=:u ORDER BY c.id
        """), {"u": funded_user})).all()
        assert len(rows) == 2
        assert all(state == "charged" and cost == -amount > 0 for state, cost, amount in rows)
        balance, frozen = (await db.execute(sa.text(
            "SELECT balance_cny,frozen_cny FROM user_balances WHERE user_id=:u"
        ), {"u": funded_user})).one()
        assert balance == 1 - sum(row.cost_cny for row in rows)
        assert frozen == 0


@pytest.mark.integration
async def test_shortfall_preserves_other_hold_until_topup(funded_user, sessionmaker_):
    from decimal import Decimal
    from jobcopilot_api.models.llm_call import LlmCall
    from jobcopilot_api.services import model_billing as billing
    from jobcopilot_api.services.billing_service import get_balance, topup

    def request():
        return LlmCall(user_id=funded_user, model="test", feature="test", tier="cheap",
                       billing_channel="generation")

    first = await billing.reserve(request(), Decimal("0.4"))
    other = await billing.reserve(request(), Decimal("0.6"))
    await billing.record_result(first, Decimal("0.5"), success=True)
    async with sessionmaker_.begin() as db:
        account = await get_balance(db, funded_user)
        assert (account.balance_cny, account.frozen_cny, account.total_spent_cny) == (0, 1, 0)
        assert await db.scalar(sa.text("SELECT billing_status FROM llm_calls WHERE id=:id"),
                               {"id": first}) == "pending"
        await topup(db, user_id=funded_user, amount_cny="0.1")
    assert await billing.settle(first)
    assert not await billing.settle(first)
    async with sessionmaker_.begin() as db:
        account = await get_balance(db, funded_user)
        assert (account.balance_cny, account.frozen_cny) == (0, Decimal("0.6"))
    await billing.record_result(other, Decimal(0), success=False)
    async with sessionmaker_.begin() as db:
        account = await get_balance(db, funded_user)
        assert (account.balance_cny, account.frozen_cny, account.total_spent_cny) == (Decimal("0.6"), 0, Decimal("0.5"))


@pytest.mark.integration
async def test_buffer_concurrent_hits_and_lost_commit_ack(sessionmaker_, monkeypatch):
    import asyncio

    from jobcopilot_api.llm.cache_store import PostgresCacheStore
    from jobcopilot_api.llm.write_buffer import WriteBuffer
    from jobcopilot_api.models.llm_call import LlmCall

    writers = [WriteBuffer(sessionmaker_) for _ in range(2)]
    stores = [PostgresCacheStore(sessionmaker_, writer) for writer in writers]
    key = "b" * 64
    await stores[0].put(
        cache_key=key, model="stub", feature="test", prompt_version_id=None,
        request={}, response={"content": "ok"},
    )
    from unittest.mock import AsyncMock, Mock

    from jobcopilot_api.infra.queue import PublishFailed

    messages = []

    async def capture(message, routing_key):
        messages.append(Mock(body=message.body, message_id=message.message_id,
                             channel=Mock(is_closed=False), ack=AsyncMock()))
        if len(messages) == 1:
            # 消息已送达但生产端未收到确认，同一个事件同步补写。
            raise PublishFailed("lost publisher confirmation")

    for writer in writers:
        monkeypatch.setattr(writer, "_send", capture)

    async def run(store, writer):
        for _ in range(3):
            result = await store.get(key)
            assert result is not None and result.content == "ok"
            await writer.record(LlmCall(
                feature="test", model="stub", tier="none", thinking_mode=False,
                tokens_in=0, tokens_out=0, cached_tokens=0, cache_creation_input_tokens=0,
                cost_cny=0, latency_ms=1, success=True, cached=True, metadata_json={},
            ))

    await asyncio.gather(*(run(s, w) for s, w in zip(stores, writers, strict=True)))
    assert len(messages) == 12
    await asyncio.gather(writers[0]._flush(messages[:5]), writers[1]._flush(messages[5:]))
    for message in messages:
        message.ack.assert_awaited_once()
    # 提交后 ACK 丢失，重投时更换消费者、重新分批，且同批有重复项。
    await writers[1]._flush(messages[::-1] + messages[:1])
    for writer in writers:
        await writer.close()
    async with sessionmaker_() as db:
        assert await db.scalar(sa.text(
            "SELECT hit_count FROM llm_response_cache WHERE cache_key=:key"
        ), {"key": key}) == 6
        assert await db.scalar(sa.text("SELECT count(*) FROM llm_calls WHERE cached")) == 6


@pytest.mark.integration
async def test_rag_scope_index_and_settlement(funded_user, sessionmaker_, monkeypatch):
    from decimal import Decimal
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import HTTPException

    from jobcopilot_api.llm.embedders import DummyEmbedder
    from jobcopilot_api.services import model_billing, project_vectors, reranker
    from jobcopilot_api.services.project_rag import rag_search
    from jobcopilot_api.services.project_search import SearchNotes, SemanticSearch, search_notes

    monkeypatch.setattr(project_vectors, "get_embedder", DummyEmbedder)
    monkeypatch.setattr(reranker.settings, "llm_provider", "dashscope")
    monkeypatch.setattr(reranker.settings, "dashscope_api_key", "test")
    monkeypatch.setattr(reranker, "get_quota", lambda: None)
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json={
        "usage": {"total_tokens": 1000}, "results": [{"index": 1}, {"index": 0}],
    })
    monkeypatch.setattr(reranker, "get_rerank_client", lambda: client)
    async with sessionmaker_() as db:
        project, other = (await db.scalars(sa.text("""
            INSERT INTO projects(user_id,name) VALUES (:u,'one'), (:u,'two') RETURNING id
        """), {"u": funded_user})).all()
        await db.execute(sa.text("""
            INSERT INTO project_documents(project_id,name,content) VALUES
                (:p,'a.md',:source), (:other,'a.md','消息跨项目')
        """), {"p": project, "other": other,
               "source": "# 目标\n消息确认\n## 补发\n消息重发\n# 其他\n消息越界"})
        await db.commit()
        req = SemanticSearch(query="消息", name="a.md", heading="目标")
        with pytest.raises(HTTPException) as exc:
            await rag_search(db, project, -1, req, revision=0)
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            await rag_search(db, project, funded_user, req, revision=1)
        assert exc.value.status_code == 409
        first = await search_notes(db, project, funded_user, SearchNotes(groups=[["消息"]], limit=1))
        assert first["next_offset"] == 1 and first["matches"][0]["line"] == 2
        rest = await search_notes(db, project, funded_user, SearchNotes(groups=[["消息"]], offset=1))
        assert rest["next_offset"] is None and [m["line"] for m in rest["matches"]] == [4, 6]
        scoped = await search_notes(db, project, funded_user, SearchNotes(groups=[["消息"]], heading="目标"))
        assert [m["line"] for m in scoped["matches"]] == [2, 4]
        from jobcopilot_api.services.project_tools import model_result

        compact = model_result("search_notes", scoped)
        assert compact["matches"][1]["excerpt_ref"] == 0
        assert "excerpt" not in compact["matches"][1] and compact["matches"][1]["line"] == 4
        for filters, expected in [({"name": "missing.md"}, "file_not_found"),
                                  ({"heading": "缺失"}, "section_not_found"),
                                  ({"heading": "目标"}, "no_match"), ({"offset": 1}, "exhausted")]:
            page = await search_notes(db, project, funded_user, SearchNotes(groups=[["越界"]], **filters))
            assert page.get("code", page.get("outcome")) == expected
        full = await search_notes(db, project, funded_user, SearchNotes(groups=[["越界"]]))
        assert full["scope"] == "project" and full["matches"][0]["line"] == 6
        client.post.assert_not_awaited()

        result = await rag_search(db, project, funded_user, req, revision=0)
        assert result["vector_status"] == "indexing"
        assert result["ranking"] == "rerank"
        sent = client.post.await_args.kwargs["json"]["documents"]
        assert sent == ["# 目标\n消息确认", "## 补发\n消息重发"]
        assert [m["excerpt"] for m in result["matches"]] == sent[::-1]
        call_id = await db.scalar(sa.text("""
            SELECT id FROM llm_calls WHERE user_id=:u AND feature='rerank' AND billing_status='charged'
        """), {"u": funded_user})
        assert call_id is not None
        assert not await model_billing.settle(call_id)
        assert (await db.scalars(sa.text("""
            SELECT amount_cny FROM balance_transactions WHERE llm_call_id=:id
        """), {"id": call_id})).all() == [Decimal("-0.000500")]

        # 只为原版本补齐向量。向量不可用时仍有关键词，换版后不得复用原片段。
        await db.execute(sa.text("""
            UPDATE project_index_chunks SET embedding=CAST(:v AS vector)
            WHERE task_id IN (SELECT t.id FROM project_index_tasks t
                JOIN project_documents d ON t.document_id=d.id WHERE d.project_id=:p)
        """), {"p": project, "v": str([1] * 1024)})
        await db.commit()
        monkeypatch.setattr(reranker.settings, "dashscope_api_key", "")
        embed = AsyncMock(side_effect=ValueError("unavailable"))
        monkeypatch.setattr(project_vectors, "embed_query_cached", embed)
        result = await rag_search(db, project, funded_user, req, revision=0)
        assert result["vector_status"] == "unavailable"
        assert [m["excerpt"] for m in result["matches"]] == sent
        embed.side_effect = None
        embed.return_value = await DummyEmbedder().embed(["消息"])
        result = await rag_search(db, project, funded_user, req, revision=0)
        assert [m["vector_rank"] for m in result["matches"]] == [1, 2]
        await db.execute(sa.text("""
            UPDATE project_documents SET version=version+1,content='# 目标 消息新版' WHERE project_id=:p
        """), {"p": project})
        await db.execute(sa.text("UPDATE projects SET revision=revision+1 WHERE id=:p"), {"p": project})
        await db.commit()
        result = await rag_search(db, project, funded_user, SemanticSearch(query="消息", name="a.md"), revision=1)
        assert [m["excerpt"] for m in result["matches"]] == ["# 目标 消息新版"]
        assert result["vector_status"] == "indexing"
        client.post.assert_awaited_once()


@pytest.mark.integration
async def test_rag_project_scope(funded_user, sessionmaker_, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from jobcopilot_api.llm.embedders import DummyEmbedder
    from jobcopilot_api.services import project_rag, project_vectors
    from jobcopilot_api.services.project_search import SemanticSearch

    monkeypatch.setattr(project_vectors, "get_embedder", DummyEmbedder)
    embed = AsyncMock(return_value=await DummyEmbedder().embed(["消息"]))
    monkeypatch.setattr(project_vectors, "embed_query_cached", embed)
    monkeypatch.setattr(project_rag, "rerank", AsyncMock(return_value=None))
    async with sessionmaker_() as db:
        project, other = (await db.scalars(sa.text("""
            INSERT INTO projects(user_id,name) VALUES (:u,'all'), (:u,'other') RETURNING id
        """), {"u": funded_user})).all()
        req = SemanticSearch(query="消息")
        search = project_rag.rag_search
        assert (await search(db, project, funded_user, req, revision=0))["status"] == "empty_scope"
        await db.execute(sa.text("""
            INSERT INTO project_documents(project_id,name,content) VALUES
                (:p,'a.md',:a), (:p,'b.md',:b), (:p,'c.md','幂等性设计'), (:other,'d.md','消息跨项目')
        """), {"p": project, "other": other, "a": "# 确认\n消息确认\n# 共用\n消息重发",
               "b": "# 共用\n消息重发\n# 队列\n消息积压"})
        await db.commit()
        with pytest.raises(HTTPException) as exc:
            await search(db, project, -1, req, revision=0)
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            await search(db, project, funded_user, req, revision=1)
        assert exc.value.status_code == 409
        assert (await project_vectors.semantic_search(db, project, funded_user, req))["status"] == "scope_required"
        section = SemanticSearch(query="消息", heading="共用")
        assert (await search(db, project, funded_user, section, revision=0))["status"] == "ambiguous_section"
        section = SemanticSearch(query="消息", heading="确认")
        first = await search(db, project, funded_user, section, revision=0)
        assert [m["excerpt"] for m in first["matches"]] == ["# 确认\n消息确认"]
        for _ in range(2):
            result = await search(db, project, funded_user, req, revision=0)
            assert result["vector_status"] == "indexing"
            assert sorted(m["name"] for m in result["matches"]) == ["a.md", "a.md", "b.md"]
        embed.assert_not_awaited()
        counts = (await db.execute(sa.text("""
            SELECT d.name,count(*) FROM project_index_chunks c JOIN project_index_tasks t ON t.id=c.task_id
            JOIN project_documents d ON d.id=t.document_id WHERE d.project_id IN (:p,:other)
            GROUP BY d.name ORDER BY d.name
        """), {"p": project, "other": other})).all()
        assert counts == [("a.md", 2), ("b.md", 2), ("c.md", 1)]
        await db.execute(sa.text("""
            UPDATE project_index_chunks SET embedding=CAST(:v AS vector)
            WHERE task_id IN (SELECT t.id FROM project_index_tasks t
                JOIN project_documents d ON t.document_id=d.id WHERE d.project_id=:p)
        """), {"p": project, "v": str([1] * 1024)})
        await db.commit()
        result = await search(db, project, funded_user, req, revision=0)
        embed.assert_awaited_once_with("消息", user_id=funded_user)
        assert result["vector_status"] == "ready"
        assert len(result["matches"]) == 4
        semantic = next(m for m in result["matches"] if m["name"] == "c.md")
        assert semantic["lexical_rank"] is None and semantic["vector_rank"] is not None
        narrowed = await search(db, project, funded_user, section, revision=0)
        assert [m["excerpt"] for m in narrowed["matches"]] == ["# 确认\n消息确认"]


@pytest.mark.integration
@pytest.mark.parametrize("hour,period,amount,minimum", [
    (10, "peak", "0.001820", "0.524288"),
    (13, "off_peak", "0.000910", "0.262144"),
])
async def test_deepseek_usage_charge(funded_user, sessionmaker_, monkeypatch, hour, period, amount, minimum):
    from datetime import datetime
    from decimal import Decimal
    from jobcopilot_api.llm.pricing import deepseek_quote

    quote = deepseek_quote(datetime.fromisoformat(f"2027-01-04T{hour}:00:00+08:00"))
    monkeypatch.setattr("jobcopilot_api.llm.client.deepseek_quote", lambda: quote)

    dummy = DummyProvider()
    dummy.queue(content="ok", tokens_in=1000, cached_tokens=500, tokens_out=100)
    client = BaseLLMClient(provider=dummy, meter_requests=True)
    await client.complete(feature="project_chat", tier=Tier.STANDARD, user="hello", user_id=funded_user,
                          model="deepseek-flash", reasoning_effort="high")
    async with sessionmaker_.begin() as db:
        row = (await db.execute(sa.text("""
            SELECT model, billing_status, cost_cny, cached_tokens, reserved_cny, metadata
            FROM llm_calls WHERE user_id=:u
        """), {"u": funded_user})).one()
        assert row[:4] == ("deepseek-flash", "charged", Decimal(amount), 500)
        assert row.metadata["pricing"]["period"] == period
        assert Decimal(minimum) <= row.reserved_cny < Decimal(minimum) + Decimal("0.001")
        assert (await db.execute(sa.text("SELECT balance_cny, frozen_cny FROM user_balances WHERE user_id=:u"),
                                 {"u": funded_user})).one() == (1 - Decimal(amount), 0)


@pytest.mark.integration
async def test_new_project_memory(funded_user, sessionmaker_):
    from jobcopilot_api.project_memory import PROJECT_GUIDE
    from jobcopilot_api.routers.projects import ProjectInput, create_project

    async with sessionmaker_() as db:
        project = await create_project(ProjectInput(name="复习"), db, funded_user)
    async with sessionmaker_() as db:
        documents = await db.execute(sa.text("""
            SELECT name, content, agent_writable FROM project_documents WHERE project_id=:project
        """), {"project": project["id"]})
        assert documents.all() == [("AGENTS.md", PROJECT_GUIDE, True)]
        assert await db.scalar(sa.text("""
            SELECT count(*) FROM project_sessions WHERE project_id=:project AND is_default
        """), {"project": project["id"]}) == 1
