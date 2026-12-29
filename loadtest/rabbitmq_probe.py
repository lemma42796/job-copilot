"""在隔离 API 容器内运行。故障步骤由宿主机 rabbitmq_ha.py 控制。"""
import asyncio
import json
import sys
from collections import Counter
from time import monotonic
from uuid import uuid4

from aio_pika import connect
from aio_pika.connection import make_url

from jobcopilot_api.infra.queue import PublishFailed, RabbitMQJobQueue
from jobcopilot_api.settings import settings


async def step(action):
    print(f"CONTROL {action}", flush=True)
    return await asyncio.to_thread(input)


async def benchmark(queue):
    for i in range(1, 101):
        await queue.publish(i)
    samples = []
    start = monotonic()
    for i in range(101, 1101):
        before = monotonic()
        await queue.publish(i)
        samples.append((monotonic() - before) * 1000)
    elapsed = monotonic() - start
    print(json.dumps(dict(queue_type=settings.rabbitmq_queue_type, messages=len(samples),
                          confirm_p95_ms=sorted(samples)[949], confirms_per_second=len(samples) / elapsed)))


async def fault(name):
    leader = await step(f"leader {name}")
    primary = make_url(settings.rabbitmq_url).with_host(leader)
    hosts = [make_url(settings.rabbitmq_url).host, *settings.rabbitmq_fallback_hosts]
    settings.rabbitmq_fallback_hosts = [node for node in hosts if node != leader]
    queue = RabbitMQJobQueue(str(primary), name, prefetch=1)
    seen = Counter()
    started, release, completed, replay = (asyncio.Event() for _ in range(4))

    async def receive(job_id, redelivered):
        seen[job_id] += 1
        if job_id == 1:
            if redelivered:
                replay.set()
            else:
                started.set()
                await release.wait()
                completed.set()

    async def recover(job_id):
        async with asyncio.timeout(30):
            while True:
                try:
                    await queue.publish(job_id)
                    break
                except PublishFailed:
                    await asyncio.sleep(0.2)
            while not seen[job_id]:
                await asyncio.sleep(0.05)

    consumer = asyncio.create_task(queue.consume(receive))
    try:
        for i in range(1, 101):
            await queue.publish(i)
        await asyncio.wait_for(started.wait(), 10)
        # 确保实际切断原发布和消费连接，且有一条投递尚未 ACK。
        for link in (queue._publisher, queue._consumer):
            if not link.connection or link.connection.url.host != leader:
                raise RuntimeError("探针未连接 Leader")
        start = monotonic()
        await step("stop-leader")
        release.set()
        await recover(101)
        await asyncio.wait_for(replay.wait(), 5)
        elapsed = monotonic() - start
        missing = set(range(1, 102)) - seen.keys()
        print(json.dumps(dict(recovery_s=elapsed, missing=sorted(missing), first_deliveries=seen[1])))
        if missing or not completed.is_set() or seen[1] < 2 or elapsed > 30:
            raise RuntimeError("单节点故障验收失败")
        # 保留当前发布连接所在的节点，避免把单纯的断线误当成多数派拒写。
        connection = queue._publisher.connection
        await step(f"stop-second {connection.url.host}")
        if not connection.connected.is_set():
            raise RuntimeError("少数派探针连接已经断开")
        try:
            await queue.publish(102)
        except PublishFailed as exc:
            print(f"minority_unconfirmed={exc}")
        else:
            raise RuntimeError("失去多数派后仍收到发布确认")
        await step("restore-second")
        start = monotonic()
        await recover(103)
        print(f"majority_recovery_s={monotonic() - start:.3f}")
        await step("restore-leader")
        await recover(104)
        print(f"unconfirmed_id_102_deliveries={seen[102]}")
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await queue.close()


async def main():
    mode = sys.argv[1]
    if (settings.env != "test" or settings.llm_provider != "stub"
            or not settings.stub_project_chat_loadtest or make_url(settings.rabbitmq_url).host != "rabbitmq"):
        raise SystemExit("只允许在隔离 stub 环境运行")
    if mode == "fault" and (settings.rabbitmq_queue_type != "quorum"
                            or settings.rabbitmq_fallback_hosts != ["rabbitmq-2", "rabbitmq-3"]):
        raise SystemExit("预期三节点仲裁队列")
    name = f"probe.{uuid4().hex}"
    queue = RabbitMQJobQueue(settings.rabbitmq_url, name)
    try:
        if mode == "bench":
            await benchmark(queue)
        else:
            await queue._publisher.get()
            await queue.close()
            await fault(name)
    finally:
        await queue.close()
    # 失败时保留探针现场。成功只清理本次随机生成的两个队列。
    async with await connect(settings.rabbitmq_url) as connection:
        channel = await connection.channel()
        for key in (name, name + ".dead"):
            await channel.queue_delete(key, timeout=5)


asyncio.run(main())
