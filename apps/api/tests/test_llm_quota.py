import asyncio
import os
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from jobcopilot_api.infra.redis_client import close_redis, redis_client
from jobcopilot_api.llm.client import BaseLLMClient, ProviderRequest, ProviderResponse
from jobcopilot_api.llm.errors import LLMTimeoutError
from jobcopilot_api.llm.quota import Quota, Reservation
from jobcopilot_api.settings import settings

pytestmark = pytest.mark.asyncio


async def test_stream_failure_settles_visible_bytes_once() -> None:
    quota = AsyncMock(spec=Quota)
    ticket = Reservation(quota, "bucket", "ticket", 90)
    quota.acquire.return_value = ticket

    async def interrupted(request, *, on_token):
        await on_token("中文")
        raise LLMTimeoutError("stream lost")

    provider = AsyncMock()
    provider.complete.side_effect = interrupted
    client = BaseLLMClient(provider=provider, quota=quota, retry_attempts=1)
    request = ProviderRequest("model", "system", "user", None, False, 5)
    with pytest.raises(LLMTimeoutError):
        await client._call_with_admission(request, on_token=AsyncMock())
    await ticket.settle()
    quota.run.assert_awaited_once_with("bucket", "ticket", "settle", 2)


async def test_admission_timeout_does_not_retry() -> None:
    quota = AsyncMock(spec=Quota)
    quota.acquire.side_effect = TimeoutError
    provider = AsyncMock()
    client = BaseLLMClient(provider=provider, quota=quota)
    with pytest.raises(LLMTimeoutError):
        await client._call_with_admission(ProviderRequest("m", "", "", None, False, 5))
    quota.acquire.assert_awaited_once()
    provider.complete.assert_not_awaited()


async def test_retry_reserves_again_and_reconciles_actual_usage() -> None:
    quota = AsyncMock(spec=Quota)
    quota.acquire.side_effect = [Reservation(quota, "b", k, 10) for k in ("a", "c")]
    provider = AsyncMock()
    provider.complete.side_effect = [LLMTimeoutError("lost"), ProviderResponse("ok", 8, 5, 0)]
    client = BaseLLMClient(provider=provider, quota=quota, retry_attempts=2)
    await client._call_with_admission(ProviderRequest("m", "", "", None, False, 5))
    assert quota.acquire.await_count == 2
    quota.run.assert_awaited_with("b", "c", "settle", 3)


async def test_disconnect_releases_slot_until_shared_reservation(monkeypatch) -> None:
    monkeypatch.setattr(settings, "llm_redis_url", "redis://localhost")
    quota = Quota()
    run = AsyncMock(side_effect=[RedisConnectionError(), 0])
    monkeypatch.setattr(quota, "run", run)
    gate = asyncio.Semaphore(1)

    async def retry(delay):
        assert delay > 0
        assert not gate.locked()
        quota.retry_at = 0.01

    monkeypatch.setattr(asyncio, "sleep", retry)
    async with AsyncExitStack() as stack:
        ticket = await quota.acquire("m", 1, stack, gate)
        assert run.await_count == 2
        assert run.await_args_list[0] == run.await_args_list[1]
        assert ticket.ticket == run.await_args.args[1]
        assert gate.locked()
    assert not gate.locked()
    await close_redis(quota.redis)


async def test_redis_write_refusal_never_dispatches(monkeypatch) -> None:
    from redis.exceptions import ResponseError

    monkeypatch.setattr(settings, "llm_redis_url", "redis://localhost")
    monkeypatch.setattr(settings, "llm_wait_seconds", 0.05)
    quota = Quota()
    run = AsyncMock(side_effect=ResponseError("NOREPLICAS"))
    monkeypatch.setattr(quota, "run", run)
    provider = AsyncMock()
    client = BaseLLMClient(provider=provider, quota=quota)
    with pytest.raises(LLMTimeoutError):
        await client._call_with_admission(ProviderRequest("m", "", "", None, False, 5))
    run.assert_awaited_once()
    provider.complete.assert_not_awaited()
    await close_redis(quota.redis)


async def test_sentinel_discovers_new_primary_and_closes_pools(monkeypatch) -> None:
    client = redis_client("sentinel://s1:26379,s2:26379/jobcopilot", timeout=1.5, decode=True)
    pool = client.connection_pool
    nodes = list(pool.sentinel_manager.sentinels)
    assert pool.is_master and pool.connection_kwargs["decode_responses"]
    monkeypatch.setattr(nodes[0], "sentinel_masters", AsyncMock(side_effect=RedisConnectionError()))

    def state(host):
        return {"jobcopilot": {"is_master": True, "is_sdown": False, "is_odown": False,
                               "num-other-sentinels": 2, "ip": host, "port": 6379}}

    monkeypatch.setattr(nodes[1], "sentinel_masters",
                        AsyncMock(side_effect=[state("redis"), state("redis-2")]))
    for node in nodes:
        monkeypatch.setattr(node, "aclose", AsyncMock())
    assert await pool.get_master_address() == ("redis", 6379)
    assert await pool.get_master_address() == ("redis-2", 6379)
    await close_redis(client)
    for node in nodes:
        node.aclose.assert_awaited_once()


async def test_two_clients_share_send_gap_and_deduplicate_settlement(monkeypatch) -> None:
    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("requires an isolated TEST_REDIS_URL")
    monkeypatch.setattr(settings, "llm_redis_url", url)
    monkeypatch.setattr(settings, "llm_warmup_seconds", 0)
    monkeypatch.setattr(settings, "llm_rpm", 60)
    a, b = Quota(), Quota()
    key = f"test:{{{uuid4().hex}}}"
    try:
        await a.redis.hset(key, mapping={"balance": 100})
        waits = await asyncio.gather(
            a.run(key, key+"a", "reserve", 10), b.run(key, key+"b", "reserve", 10)
        )
        assert sorted(waits)[0] == 0 < max(waits)
        ticket = key + ("a" if waits[0] == 0 else "b")
        await a.run(key, ticket, "settle", 20)
        before = await a.redis.hget(key, "balance")
        await b.run(key, ticket, "settle", 20)
        assert await a.redis.hget(key, "balance") == before
    finally:
        await a.redis.delete(key, key+"a", key+"b")
        await a.redis.aclose()
        await b.redis.aclose()
