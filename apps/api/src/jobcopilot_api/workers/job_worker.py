"""处理通用队列中的遗留消息、补发和超期回收。"""

from __future__ import annotations

import asyncio

import structlog

from jobcopilot_api.infra.queue import DeadLetter, RabbitMQJobQueue
from jobcopilot_api.models.job import DEADLINE_EXCEEDED, FAILED, RUNNING
from jobcopilot_api.services import job_service
from jobcopilot_api.settings import settings

logger = structlog.get_logger(__name__)


async def _handle_delivery(job_id: int, redelivered: bool) -> None:
    job = await job_service.claim(job_id)
    if job is not None:
        try:
            async with asyncio.timeout(job_service.remaining_seconds(job)):
                # 旧业务已下线。只处理本次领取成功的记录，不覆盖历史终态。
                await job_service.finish(
                    job_id=job.id,
                    status=FAILED,
                    error_code="unknown_job_kind",
                    error_detail=f"未注册的 job kind: {job.kind}",
                )
        except TimeoutError:
            await job_service.finish(
                job_id=job_id, status=DEADLINE_EXCEEDED, error_code="deadline_exceeded"
            )
    status = await job_service.job_status(job_id)
    if status in (FAILED, DEADLINE_EXCEEDED) or status is None:
        raise DeadLetter(status or "unknown_job")
    if job is None and status == RUNNING and redelivered:
        raise DeadLetter("redelivered_while_running")


async def _relay_pending(queue: RabbitMQJobQueue, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if await job_service.publish_pending(queue):
                continue
        except Exception:
            logger.exception("job_publication_retry_failed")
        await asyncio.sleep(settings.job_poll_interval_s)


async def run_forever(stop: asyncio.Event) -> None:
    queue = RabbitMQJobQueue(settings.rabbitmq_url.strip(), settings.job_queue_name)
    try:
        async with asyncio.TaskGroup() as tasks:
            consumer = tasks.create_task(queue.consume(_handle_delivery))
            relay = tasks.create_task(_relay_pending(queue, stop))
            await stop.wait()
            consumer.cancel()
            relay.cancel()
    finally:
        await queue.close()


async def reap_forever(stop: asyncio.Event) -> None:
    interval = max(5.0, settings.job_poll_interval_s * 30)
    while not stop.is_set():
        try:
            reaped = await job_service.reap_expired_jobs()
            if reaped:
                logger.info("jobs_reaped", count=reaped)
        except Exception as exc:  # noqa: BLE001
            logger.exception("job_reaper_error", error=str(exc))
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
