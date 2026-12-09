"""Transient RabbitMQ updates. PostgreSQL checkpoints recover missed updates."""
import asyncio
import json
from contextlib import asynccontextmanager
from time import monotonic

import aio_pika
import structlog

from jobcopilot_api.settings import settings

_lock = asyncio.Lock()
_connection = None
_exchange = None
_retry = 0.0
log = structlog.get_logger(__name__)


async def exchange():
    global _connection, _exchange, _retry
    async with _lock:
        if _connection and not _connection.is_closed and _exchange and not _exchange.channel.is_closed:
            return _exchange
        if monotonic() < _retry:
            raise ConnectionError("preview broker unavailable")
        try:
            async with asyncio.timeout(2):
                if not _connection or _connection.is_closed:
                    _connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=2)
                channel = await _connection.channel(publisher_confirms=False)
                _exchange = await channel.declare_exchange("project.live", aio_pika.ExchangeType.DIRECT)
        except Exception:
            _retry = monotonic() + 2
            raise
        return _exchange


async def publish(run_id, frame):
    try:
        async with asyncio.timeout(2):
            dest = await exchange()
            await dest.publish(aio_pika.Message(json.dumps(frame, ensure_ascii=False).encode()),
                               routing_key=str(run_id), mandatory=False)
    except Exception as exc:
        log.debug("preview_broker_unavailable", error=type(exc).__name__)


@asynccontextmanager
async def listen(run_id, wake):
    pending = asyncio.Queue(maxsize=128)
    queue = None

    async def receive(message):
        if pending.full():
            pending.get_nowait()
        pending.put_nowait(json.loads(message.body))
        wake.set()

    try:
        async with asyncio.timeout(2):
            dest = await exchange()
            queue = await dest.channel.declare_queue(exclusive=True, auto_delete=True,
                arguments={"x-expires": 60000, "x-max-length": 128})
            await queue.bind(dest, routing_key=str(run_id))
            await queue.consume(receive, no_ack=True)
    except Exception as exc:
        log.debug("preview_subscription_unavailable", error=type(exc).__name__)
    try:
        yield pending
    finally:
        if queue is not None:
            try:
                await queue.delete(if_unused=False, if_empty=False, timeout=2)
            except Exception:
                pass


async def close():
    global _connection, _exchange
    if _connection:
        await _connection.close()
    _connection = _exchange = None
