import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, call

import pytest
from pamqp import decode, encode
from pamqp.commands import Basic

from jobcopilot_api.infra import queue as broker


@pytest.fixture(autouse=True)
def configure(monkeypatch):
    monkeypatch.setattr(broker.settings, "rabbitmq_queue_type", "quorum")
    monkeypatch.setattr(broker.settings, "rabbitmq_fallback_hosts", ["b", "c"])
    monkeypatch.setattr(broker.settings, "job_poll_interval_s", 0.001)


def test_quorum_arguments_round_trip():
    args = broker._queue_arguments()
    assert args is not None
    payload = encode.field_table(args)
    size, decoded = decode.field_table(payload)
    assert size == len(payload)
    assert decoded == args
    assert decoded["x-delivery-limit"] == -1
    assert encode.octet(255) == b"\xff"


def node():
    channel = Mock(is_closed=False, set_qos=AsyncMock())
    channel.default_exchange.publish = AsyncMock(return_value=Basic.Ack())
    channel.declare_queue = AsyncMock(return_value=Mock(channel=channel))
    return Mock(channel=AsyncMock(return_value=channel), close=AsyncMock()), channel


async def test_fallback_declares_both_queues_and_reuses_connection(monkeypatch):
    connection, channel = node()
    connect = AsyncMock(side_effect=[TimeoutError(), OSError(), connection])
    monkeypatch.setattr(broker.aio_pika, "connect", connect)
    queue = broker.RabbitMQJobQueue("amqps://guest@a:5671/jobs?heartbeat=10", "jobs")
    await queue.publish(1)
    await queue.publish(2)
    assert [str(c.args[0]) for c in connect.await_args_list] == [
        f"amqps://guest@{host}:5671/jobs?heartbeat=10" for host in "abc"
    ]
    args = {"x-queue-type": "quorum", "x-quorum-initial-group-size": 3, "x-delivery-limit": -1}
    assert channel.declare_queue.await_args_list == [
        call("jobs.dead", durable=True, arguments=args), call("jobs", durable=True, arguments=args),
    ]
    connection.channel.assert_awaited_once_with(publisher_confirms=True, on_return_raises=True)
    await queue.close()
    connection.close.assert_awaited_once()


@pytest.mark.parametrize("confirmation", [None, Basic.Nack(), TimeoutError(), asyncio.CancelledError()])
async def test_uncertain_publish_waits_for_relay(monkeypatch, confirmation):
    first, channel = node()
    second, recovered = node()
    channel.default_exchange.publish.side_effect = [confirmation]
    connect = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(broker.aio_pika, "connect", connect)
    queue = broker.RabbitMQJobQueue("amqp://a/", "jobs")
    with pytest.raises(broker.PublishFailed):
        await queue.publish(7)
    first.close.assert_awaited_once()
    assert connect.await_count == 1
    await queue.publish(7)
    assert connect.await_args.args[0].host == "b"
    recovered.default_exchange.publish.assert_awaited_once()
    await queue.close()


async def test_classic_compatibility(monkeypatch):
    monkeypatch.setattr(broker.settings, "rabbitmq_queue_type", "classic")
    monkeypatch.setattr(broker.settings, "rabbitmq_fallback_hosts", [])
    connection, channel = node()
    monkeypatch.setattr(broker.aio_pika, "connect", AsyncMock(return_value=connection))
    queue = broker.RabbitMQJobQueue("amqp://a/", "jobs")
    await queue.publish(9)
    channel.declare_queue.assert_awaited_with("jobs", durable=True, arguments=None)
    await queue.close()


async def test_dispatch_retries_after_transaction_unwinds():
    queue = broker.RabbitMQJobQueue("amqp://a/", "jobs")
    stop = asyncio.Event()
    attempts = []

    async def dispatch(target, event):
        attempts.append(target)
        if len(attempts) == 1:
            raise broker.PublishFailed("lost confirm")
        event.set()

    await asyncio.wait_for(queue.run_dispatch(dispatch, stop), 1)
    assert attempts == [queue, queue]


async def test_reconnect_preserves_inflight_task_and_limits_concurrency(monkeypatch):
    first, old = node()
    second, new = node()
    connect = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(broker.aio_pika, "connect", connect)
    queue = broker.RabbitMQJobQueue("amqp://a/", "jobs", prefetch=1)
    entered, reconnected, release, finished = (asyncio.Event() for _ in range(4))
    calls = []

    @asynccontextmanager
    async def iterator(message):
        async def deliver():
            if message == 2:
                reconnected.set()
            yield message
            if message == 1:
                await entered.wait()
            else:
                await asyncio.Event().wait()
        yield deliver()

    old.declare_queue.return_value.iterator.side_effect = lambda: iterator(1)
    new.declare_queue.return_value.iterator.side_effect = lambda: iterator(2)

    async def process(message, handle):
        calls.append(message)
        if message == 1:
            entered.set()
            await release.wait()
        else:
            finished.set()

    monkeypatch.setattr(queue, "_process", process)
    consumer = asyncio.create_task(queue.consume(AsyncMock()))
    try:
        await asyncio.wait_for(reconnected.wait(), 1)
        assert calls == [1]
        release.set()
        await asyncio.wait_for(finished.wait(), 1)
        assert calls == [1, 2]
        new.set_qos.assert_awaited_once_with(prefetch_count=1, timeout=broker.BROKER_TIMEOUT_S)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await queue.close()


async def test_llm_queue_retries_until_commit_before_ack(monkeypatch):
    from jobcopilot_api.llm.write_buffer import WriteBuffer

    monkeypatch.setattr(broker.settings, "rabbitmq_queue_type", "classic")
    connection, channel = node()
    monkeypatch.setattr(broker.aio_pika, "connect", AsyncMock(return_value=connection))
    writer = WriteBuffer(Mock())
    await writer.hit("a" * 64)
    assert channel.declare_queue.await_args.kwargs["arguments"]["x-queue-type"] == "quorum"
    sent = channel.default_exchange.publish.await_args.args[0]
    assert sent.delivery_mode == broker.aio_pika.DeliveryMode.PERSISTENT
    received = Mock(body=sent.body, message_id=sent.message_id, channel=channel, ack=AsyncMock())
    attempts = []

    async def write(events):
        received.ack.assert_not_awaited()
        attempts.append(events)
        if len(attempts) < 5:
            raise ConnectionError("failover")

    monkeypatch.setattr(writer, "_write", write)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await writer._flush([received])
    assert attempts == [attempts[0]] * 5
    received.ack.assert_awaited_once()
    await writer.close()


async def test_stop_drains_delivery_before_closing_connection(monkeypatch):
    connection, channel = node()
    monkeypatch.setattr(broker.aio_pika, "connect", AsyncMock(return_value=connection))
    queue = broker.RabbitMQJobQueue("amqp://a/", "jobs", prefetch=1)
    stop, ready, entered, detached, release = (asyncio.Event() for _ in range(5))

    @asynccontextmanager
    async def iterator():
        async def deliver():
            yield 1
            await asyncio.Event().wait()

        try:
            yield deliver()
        finally:
            detached.set()

    async def process(message, handle):
        entered.set()
        await release.wait()
        connection.close.assert_not_awaited()

    channel.declare_queue.return_value.iterator.side_effect = iterator
    processed = AsyncMock(side_effect=process)
    monkeypatch.setattr(queue, "_process", processed)
    consumer = asyncio.create_task(queue.consume(AsyncMock(), stop, ready))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert ready.is_set()
        stop.set()
        await asyncio.wait_for(detached.wait(), 1)
        assert not ready.is_set()
        connection.close.assert_not_awaited()
        assert not consumer.done()
        release.set()
        await asyncio.wait_for(consumer, 1)
        processed.assert_awaited_once()
        connection.close.assert_awaited_once()
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
