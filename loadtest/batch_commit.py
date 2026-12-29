"""One warmup and one measured run per isolated database."""

import asyncio
import json
import math
import time
import uuid
from dataclasses import replace
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from jobcopilot_api.llm.cache_store import PostgresCacheStore
from jobcopilot_api.llm.client import LLMResult
from jobcopilot_api.llm.db_logger import DBCallLogger
from jobcopilot_api.llm.tiers import Tier
from jobcopilot_api.llm.write_buffer import WriteBuffer

now = time.perf_counter


async def run(host):
    url = f"postgresql+asyncpg://jobcopilot:jobcopilot@{host}/jobcopilot"
    engine = create_async_engine(url, pool_pre_ping=True)
    we = create_async_engine(url, pool_pre_ping=True)
    # Only the batch writer uses this engine. Exclude flush, queue wait and ACK.
    samples = []
    dialect = we.sync_engine.dialect
    original = dialect.do_commit

    def timed_commit(connection):
        start = now()
        original(connection)
        samples.append((now() - start) * 1000)

    dialect.do_commit = timed_commit
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    buf = WriteBuffer(sessions)
    consumer = WriteBuffer(async_sessionmaker(we, expire_on_commit=False))
    store = PostgresCacheStore(sessions, buf)
    logger = DBCallLogger(sessions, buf)
    acked = 0
    flush = consumer._flush

    async def measured(batch):
        nonlocal acked
        await flush(batch)
        acked += len(batch)

    consumer._flush = measured
    q = await consumer._consumer.get()
    task = asyncio.create_task(consumer.consume())
    for seconds in (3, 15):
        key = uuid.uuid4().hex * 2
        trace = uuid.uuid4().hex
        await store.put(
            cache_key=key,
            model="stub",
            feature="test",
            prompt_version_id=None,
            request={},
            response={"content": "a" * 256},
        )

        async def hits():
            async with sessions() as db:
                return await db.scalar(
                    text("select hit_count from llm_response_cache where cache_key=:k"), {"k": key}
                )

        before = await hits()
        result = LLMResult(
            content="",
            parsed=None,
            tokens_in=0,
            tokens_out=0,
            cached_tokens=0,
            cost_cny=Decimal(0),
            latency_ms=1,
            model="stub",
            feature="test",
            tier=Tier.CHEAP,
            thinking_mode=False,
            success=True,
            error_code=None,
            user_id=None,
            trace_id=trace,
            related_entity="lab",
            related_id=None,
            prompt_version_id=None,
            cached=True,
        )
        samples.clear()
        n = acked = 0

        async def worker():
            nonlocal n
            while now() < end:
                n += 1
                i = n
                hit = await store.get(key)
                assert hit and hit.content == "a" * 256
                await logger.log(replace(result, related_id=i))

        start = now()
        end = start + seconds
        await asyncio.gather(*(worker() for _ in range(8)))
        sent = now()
        async with asyncio.timeout(60):
            while acked < 2 * n:
                await asyncio.sleep(0.001)
            check = await q.channel.declare_queue(q.name, passive=True)
            ready = check.declaration_result.message_count
        elapsed = now() - start
        delta = await hits() - before
        async with sessions() as db:
            logs, ids, valid = (
                await db.execute(
                    text(
                        "select count(*),count(distinct related_id),count(*) filter(where cached and cost_cny=0 and related_id between 1 and :n) from llm_calls where trace_id=:t"
                    ),
                    dict(t=trace, n=n),
                )
            ).one()
        print(
            json.dumps(
                dict(
                    host=host,
                    commit_ms=samples,
                    p95_ms=sorted(samples)[math.ceil(len(samples) * 0.95) - 1],
                    seconds=seconds,
                    trace=trace,
                    n=n,
                    elapsed=elapsed,
                    drain=elapsed - (sent - start),
                    qps=n / elapsed,
                    acked=acked,
                    ready=ready,
                    delta=delta,
                    logs=logs,
                    ids=ids,
                    valid=valid,
                )
            ),
            flush=True,
        )
        assert n == delta == logs == ids == valid and acked == 2 * n and ready == 0
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await consumer.close()
    await buf.close()
    await engine.dispose()
    await we.dispose()


async def main():
    for host in ("baseline", "postgres"):
        await run(host)


asyncio.run(main())
