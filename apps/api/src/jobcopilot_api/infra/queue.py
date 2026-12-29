"""任务队列只传 job_id，任务参数和状态保存在 PostgreSQL。"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Awaitable, Callable
from functools import cache

import aio_pika
import structlog
from aio_pika.abc import AbstractConnection, AbstractIncomingMessage, AbstractQueue
from aio_pika.connection import make_url
from pamqp import encode
from pamqp.commands import Basic
from pamqp.common import Arguments

from jobcopilot_api.settings import settings

logger = structlog.get_logger(__name__)

BROKER_TIMEOUT_S = 5.0


class PublishFailed(ConnectionError):
    """本次发布没有收到成功确认，调用方保留待投递状态。"""


async def _close(connection: AbstractConnection | None) -> None:
    if connection is None:
        return
    try:
        async with asyncio.timeout(1):
            await connection.close()
    except Exception as exc:
        logger.warning("rabbitmq_close_failed", error_type=type(exc).__name__)


@cache
def _ensure_signed_table_integers() -> None:
    # aiormq 锁定的 pamqp 3.3.0 把 AMQP 有符号 byte 交给无符号 octet 编码。
    # 仅在复现缺陷时修正字段表的小负数，协议中的普通 octet 仍按无符号编码。
    original = encode.table_integer
    try:
        original(-1)
    except struct.error:
        def signed_integer(value: int) -> bytes:
            if -128 <= value < 0:
                return b"s" + encode.short_int(value)
            return original(value)

        encode.table_integer = signed_integer


def _queue_arguments(*, quorum: bool = False) -> Arguments:
    if not quorum and settings.rabbitmq_queue_type == "classic":
        return None
    _ensure_signed_table_integers()
    # 避免在重复断线后由 broker 直接丢弃消息。业务异常另有有限重试和死信处理。
    return {"x-queue-type": "quorum", "x-quorum-initial-group-size": 3, "x-delivery-limit": -1}


class _Link:
    """连接失效后从下一个节点开始。消费和发布各自持有连接。"""

    def __init__(self, url: str, name: str, *, quorum: bool = False) -> None:
        self.quorum = quorum
        primary = make_url(url)
        if settings.rabbitmq_fallback_hosts and "heartbeat" not in primary.query:
            primary = primary.update_query(heartbeat="5")
        self.urls = [primary, *(primary.with_host(host) for host in settings.rabbitmq_fallback_hosts)]
        self.name = name
        self.next_node = 0
        self.lock = asyncio.Lock()
        self.connection: AbstractConnection | None = None
        self.queue: AbstractQueue | None = None

    async def get(self) -> AbstractQueue:
        async with self.lock:
            if self.queue is not None and not self.queue.channel.is_closed:
                return self.queue
            await self.close()
            for attempt in range(len(self.urls)):
                url = self.urls[self.next_node]
                self.next_node = (self.next_node + 1) % len(self.urls)
                connection = None
                try:
                    async with asyncio.timeout(2 if len(self.urls) > 1 else BROKER_TIMEOUT_S):
                        connection = await aio_pika.connect(url)
                        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
                        args = _queue_arguments(quorum=self.quorum)
                        await channel.declare_queue(f"{self.name}.dead", durable=True, arguments=args)
                        queue = await channel.declare_queue(self.name, durable=True, arguments=args)
                except asyncio.CancelledError:
                    await _close(connection)
                    raise
                except Exception as exc:
                    await _close(connection)
                    logger.warning("rabbitmq_node_unavailable", node=url.host, queue=self.name,
                                   error_type=type(exc).__name__)
                    if attempt == len(self.urls) - 1:
                        raise
                    continue
                self.connection, self.queue = connection, queue
                logger.info("rabbitmq_connected", node=url.host, queue=self.name)
                return queue
            raise ConnectionError("no RabbitMQ endpoints")

    async def close(self, expected: AbstractQueue | None = None) -> None:
        # 旧发布失败时，不能关闭其他协程刚建好的连接。
        if expected is not None and self.queue is not expected:
            return
        connection = self.connection
        self.connection = self.queue = None
        await _close(connection)


class RabbitMQQueue:
    def __init__(self, url: str, name: str, *, quorum: bool = False) -> None:
        self._name = name
        self._publisher = _Link(url, name, quorum=quorum)
        self._consumer = _Link(url, name, quorum=quorum)

    async def _send(self, message: aio_pika.Message, routing_key: str) -> None:
        queue = None
        try:
            async with asyncio.timeout(BROKER_TIMEOUT_S):
                queue = await self._publisher.get()
                confirmed = await queue.channel.default_exchange.publish(
                    message, routing_key=routing_key, mandatory=True,
                )
                if not isinstance(confirmed, Basic.Ack):
                    raise ConnectionError("publisher confirmation missing")
        except (Exception, asyncio.CancelledError) as exc:
            # 确认超时也可能已经投递，由调用方处理幂等。
            if queue is not None:
                await self._publisher.close(queue)
            task = asyncio.current_task()
            if isinstance(exc, asyncio.CancelledError) and (task is None or task.cancelling()):
                raise
            raise PublishFailed(type(exc).__name__) from exc

    async def close(self) -> None:
        await asyncio.gather(self._consumer.close(), self._publisher.close())


class RabbitMQJobQueue(RabbitMQQueue):
    def __init__(self, url: str, name: str, prefetch: int | None = None) -> None:
        super().__init__(url, name)
        self._prefetch = prefetch or settings.job_worker_concurrency

    async def publish(self, job_id: int) -> None:
        await self._send(aio_pika.Message(
            body=str(job_id).encode("ascii"), delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        ), self._name)

    async def run_dispatch(
        self,
        dispatch: Callable[[RabbitMQJobQueue, asyncio.Event], Awaitable[None]],
        stop: asyncio.Event,
    ) -> None:
        """发布事务已回滚后再轮询，避免断线连带取消正在执行的任务。"""
        while not stop.is_set():
            try:
                await dispatch(self, stop)
            except PublishFailed as exc:
                logger.warning("rabbitmq_dispatch_pending", queue=self._name, error_type=str(exc))
                await asyncio.sleep(settings.job_poll_interval_s)

    async def consume(
        self,
        handle: Callable[[int, bool], Awaitable[None]],
        stop: asyncio.Event | None = None,
        ready: asyncio.Event | None = None,
    ) -> None:
        stop = stop or asyncio.Event()
        ready = ready or asyncio.Event()
        # 断线时旧任务继续运行。新连接和旧任务共享并发上限。
        slots = asyncio.Semaphore(self._prefetch)

        async def process(message: AbstractIncomingMessage) -> None:
            try:
                await self._process(message, handle)
            finally:
                slots.release()

        async def receive(tasks: asyncio.TaskGroup) -> None:
            while not stop.is_set():
                try:
                    queue = await self._consumer.get()
                    await queue.channel.set_qos(prefetch_count=self._prefetch, timeout=BROKER_TIMEOUT_S)
                    async with queue.iterator() as messages:
                        ready.set()
                        async for message in messages:
                            await slots.acquire()
                            if stop.is_set():
                                slots.release()
                                await message.nack(requeue=True)
                                return
                            tasks.create_task(process(message))
                except (Exception, asyncio.CancelledError) as exc:
                    # 连接中断可能取消底层 AMQP Future。只向外传播任务本身的取消。
                    task = asyncio.current_task()
                    if isinstance(exc, asyncio.CancelledError) and (task is None or task.cancelling()):
                        raise
                    logger.warning(
                        "rabbitmq_consumer_disconnected", queue=self._name, error_type=type(exc).__name__
                    )
                finally:
                    ready.clear()
                    if not stop.is_set():
                        await self._consumer.close()
                await asyncio.sleep(settings.job_poll_interval_s)

        # 只取消取消息的协程，已交给处理器的消息仍需在原连接上确认。
        try:
            async with asyncio.TaskGroup() as tasks:
                receiver = tasks.create_task(receive(tasks))
                await stop.wait()
                receiver.cancel()
        finally:
            await self._consumer.close()

    async def _process(
        self, message: AbstractIncomingMessage, handle: Callable[[int, bool], Awaitable[None]]
    ) -> None:
        try:
            async with message.process(requeue=True):
                try:
                    job_id = int(message.body)
                    if job_id <= 0 or job_id > 2**63 - 1:
                        raise ValueError
                except ValueError:
                    reason = "invalid_job_id"
                else:
                    for attempt in range(4):
                        try:
                            await handle(job_id, message.redelivered or attempt > 0)
                            return
                        except Exception as exc:
                            logger.exception("job_delivery_failed", job_id=job_id, attempt=attempt + 1)
                            reason = type(exc).__name__
                            if attempt < 3:
                                await asyncio.sleep(2**attempt)

                # 先确认死信持久投递，再由上下文确认原消息。
                await self._send(
                    aio_pika.Message(body=message.body,
                                     headers={"failure": reason},
                                     delivery_mode=aio_pika.DeliveryMode.PERSISTENT),
                    routing_key=f"{self._name}.dead",
                )
                logger.warning("job_dead_lettered", reason=reason)
        except Exception:
            logger.exception("queue_message_processing_error", delivery_tag=message.delivery_tag)
