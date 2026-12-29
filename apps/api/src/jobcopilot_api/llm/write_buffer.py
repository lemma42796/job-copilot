"""非计费日志和精确缓存统计。每条消息独立去重，整批提交后确认。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import aio_pika
import structlog
from aio_pika.abc import AbstractIncomingMessage, AbstractMessage
from sqlalchemy import text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobcopilot_api.infra.queue import PublishFailed, RabbitMQQueue
from jobcopilot_api.models.llm_call import LlmCall
from jobcopilot_api.settings import settings

log = structlog.get_logger(__name__)
_BATCH = 128
_INTERVAL = 0.1
_Event = tuple[UUID, str | dict, datetime]
_COLUMNS = {
    attr.columns[0].name: attr.key for attr in LlmCall.__mapper__.column_attrs
    if attr.key not in {"id", "billing_status", "billing_channel", "reserved_cny"}
}
_CLAIM = text("""
    INSERT INTO llm_write_events (event_id)
    SELECT DISTINCT id FROM unnest(CAST(:ids AS uuid[])) AS t(id) ORDER BY id
    ON CONFLICT DO NOTHING RETURNING event_id
""")
_HITS = text("""
    UPDATE llm_response_cache AS c
    SET hit_count = c.hit_count + h.n,
        last_hit_at = greatest(c.last_hit_at, h.latest)
    FROM unnest(CAST(:keys AS text[]), CAST(:counts AS integer[]),
                CAST(:times AS timestamptz[])) AS h(key, n, latest)
    WHERE c.cache_key = h.key
""")


def _decode(message: AbstractMessage) -> _Event:
    event_id = UUID(str(message.message_id))
    payload = json.loads(message.body)
    if not isinstance(payload, dict) or "at" not in payload or "data" not in payload:
        raise ValueError("invalid event")
    at = datetime.fromisoformat(payload["at"])
    data = payload["data"]
    if isinstance(data, str) and data:
        return event_id, data, at
    if not isinstance(data, dict) or data.keys() != _COLUMNS.keys():
        raise ValueError("invalid log fields")
    data["created_at"] = datetime.fromisoformat(data["created_at"])
    data["cost_cny"] = Decimal(data["cost_cny"])
    return event_id, data, at


class WriteBuffer(RabbitMQQueue):
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(settings.rabbitmq_url.strip(), settings.job_queue_name + ".llm-writes.v1",
                         quorum=True)
        self._sessions = sessions

    async def hit(self, key: str) -> None:
        await self._publish(key)

    async def record(self, call: LlmCall) -> None:
        call.created_at = datetime.now(UTC)
        row = {name: getattr(call, attr) for name, attr in _COLUMNS.items()}
        row["created_at"] = call.created_at.isoformat()
        row["cost_cny"] = str(call.cost_cny)
        await self._publish(row)

    async def _publish(self, data: str | dict) -> None:
        message = aio_pika.Message(
            body=json.dumps({"at": datetime.now(UTC).isoformat(), "data": data}).encode(),
            message_id=str(uuid4()),
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        )
        try:
            await self._send(message, self._name)
        except PublishFailed:
            # 确认丢失时 broker 可能已经收到了消息。同步补写必须使用同一个 ID。
            log.warning("llm_publish_unconfirmed", event_id=message.message_id)
            try:
                async with asyncio.timeout(5):
                    await self._write([_decode(message)])
            except Exception as exc:
                log.error("llm_write_unconfirmed", event_id=message.message_id,
                          error=type(exc).__name__)

    async def consume(self) -> None:
        while True:
            try:
                queue = await self._consumer.get()
                await queue.channel.set_qos(prefetch_count=_BATCH)
                pending: asyncio.Queue[AbstractIncomingMessage] = asyncio.Queue()
                await queue.consume(pending.put, no_ack=False)
                while not queue.channel.is_closed:
                    try:
                        first = await asyncio.wait_for(pending.get(), 1)
                    except TimeoutError:
                        continue
                    batch = [first]
                    try:
                        async with asyncio.timeout(_INTERVAL):
                            while len(batch) < _BATCH:
                                batch.append(await pending.get())
                    except TimeoutError:
                        pass
                    await self._flush(batch)
            except (Exception, asyncio.CancelledError) as exc:
                task = asyncio.current_task()
                if isinstance(exc, asyncio.CancelledError) and (task is None or task.cancelling()):
                    raise
                log.warning("llm_consumer_disconnected", error=type(exc).__name__)
            finally:
                # 未确认的消息由 RabbitMQ 重新投递，包括进程退出时尚未提交的批次。
                await self._consumer.close()
            await asyncio.sleep(1)

    async def _flush(self, batch: list[AbstractIncomingMessage]) -> None:
        delay = 0.2
        while True:
            try:
                events = [_decode(msg) for msg in batch]
                async with asyncio.timeout(5):
                    await self._write(events)
                break
            except (DataError, IntegrityError, ValueError, TypeError, ArithmeticError) as exc:
                # 隔离坏消息，避免一条非法记录永久阻塞其余消息。
                if len(batch) > 1:
                    mid = len(batch) // 2
                    await self._flush(batch[:mid])
                    await self._flush(batch[mid:])
                    return
                msg = batch[0]
                await self._send(aio_pika.Message(
                    body=msg.body, message_id=msg.message_id, timestamp=msg.timestamp,
                    headers={"failure": type(exc).__name__},
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                ), self._name + ".dead")
                log.error("llm_write_dead_lettered", event_id=msg.message_id)
                break
            except Exception as exc:
                log.warning("llm_write_retry", size=len(batch), error=type(exc).__name__)
                if batch[0].channel.is_closed:
                    raise
                await asyncio.sleep(delay)
                delay = min(5, delay * 2)
        for msg in batch:
            await msg.ack()

    async def _write(self, events: list[_Event]) -> None:
        unique = {eid: (data, at) for eid, data, at in events}
        hits: dict[str, tuple[int, datetime]] = {}
        rows = []
        async with self._sessions.begin() as db:
            claimed = await db.scalars(_CLAIM, {"ids": list(unique)})
            for eid in claimed:
                data, at = unique[eid]
                if isinstance(data, str):
                    n, latest = hits.get(data, (0, at))
                    hits[data] = n + 1, max(latest, at)
                else:
                    rows.append(data)
            if hits:
                await db.execute(_HITS, {
                    "keys": list(hits),
                    "counts": [n for n, _ in hits.values()],
                    "times": [at for _, at in hits.values()],
                })
            if rows:
                await db.execute(LlmCall.__table__.insert().values(rows))
