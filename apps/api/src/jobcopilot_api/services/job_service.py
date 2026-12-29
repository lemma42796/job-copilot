"""历史通用任务的查询、事件订阅、补发和回收，以及项目对话的队列容量检查。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobcopilot_api.errors import JobCopilotError, NotFoundError
from jobcopilot_api.infra.db import get_sessionmaker
from jobcopilot_api.infra.queue import RabbitMQJobQueue
from jobcopilot_api.models.job import (
    DEADLINE_EXCEEDED,
    QUEUED,
    RUNNING,
    TERMINAL_JOB_STATUSES,
    Job,
    JobEvent,
)
from jobcopilot_api.settings import settings


class QueueOverloadedError(JobCopilotError):
    """P7:待执行队列超过水位,拒绝新任务而不是让队列无限增长。

    响应带 `Retry-After: settings.queue_retry_after_seconds`。
    """

    status_code = 503
    code = "queue_overloaded"
    title = "任务队列已满,请稍后重试"

    def __init__(self, detail: str = "", **kwargs: Any) -> None:
        super().__init__(detail, **kwargs)
        self.headers["Retry-After"] = str(settings.queue_retry_after_seconds)


@dataclass(frozen=True)
class JobSnapshot:
    id: int
    user_id: int
    kind: str
    status: str
    resource_kind: str | None
    resource_id: int | None
    result: dict[str, Any] | None
    error_code: str | None
    error_detail: str | None
    last_seq: int
    created_at: datetime
    finished_at: datetime | None


# ---------- 在线侧 ----------


async def assert_queue_has_room(session: AsyncSession) -> None:
    """同一事务内串行检查和写入，避免多个 API 同时占用最后一个名额。"""
    await session.execute(sa.text("SELECT pg_advisory_xact_lock(7123, 1)"))
    active = await session.scalar(sa.text("""
        SELECT count(*) FROM (
            SELECT 1 FROM project_turn_runs
            WHERE state IN ('queued', 'running', 'pausing') LIMIT :limit
        ) AS active_runs
    """), {"limit": settings.queue_high_watermark})
    if active >= settings.queue_high_watermark:
        raise QueueOverloadedError(f"项目对话任务数已达上限 {settings.queue_high_watermark}")


async def get_job(
    session: AsyncSession, job_id: int, *, user_id: int
) -> JobSnapshot:
    job = (
        await session.execute(
            sa.select(Job).where(Job.id == job_id).where(Job.user_id == user_id)
        )
    ).scalar_one_or_none()
    if job is None:
        raise NotFoundError(f"job {job_id} 不存在")
    return _to_snapshot(job)


async def read_events(
    session: AsyncSession,
    *,
    job_id: int,
    user_id: int,
    after_seq: int = 0,
    limit: int = 200,
) -> list[JobEvent]:
    return list(
        (
            await session.execute(
                sa.select(JobEvent)
                .where(JobEvent.job_id == job_id)
                .where(JobEvent.user_id == user_id)
                .where(JobEvent.seq > after_seq)
                .order_by(JobEvent.seq)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


async def observe_job_sse(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    job_id: int,
    user_id: int,
    after_seq: int = 0,
):
    """只读的进度订阅。

    每轮只做一次索引查询(`job_events` 按 `(job_id, seq)` 有唯一索引),
    拿完就把 session 还回池 —— 单个在线请求持有数据库 session 的时间等于
    一次查询,而不是整个任务时长。
    """
    # 先确认归属,避免任何人拿别人的 job_id 订阅事件。
    async with sessionmaker() as session:
        snapshot = await get_job(session, job_id, user_id=user_id)

    yield _sse(
        "started",
        {
            "job_id": job_id,
            "status": snapshot.status,
            "kind": snapshot.kind,
            "resource_id": snapshot.resource_id,
            "resource_kind": snapshot.resource_kind,
        },
    )

    seq = after_seq
    deadline = asyncio.get_running_loop().time() + settings.job_sse_idle_timeout_s
    while True:
        async with sessionmaker() as session:
            events = await read_events(
                session, job_id=job_id, user_id=user_id, after_seq=seq
            )
            status = (
                await session.execute(
                    sa.select(Job.status)
                    .where(Job.id == job_id)
                    .where(Job.user_id == user_id)
                )
            ).scalar_one()

        for event in events:
            seq = event.seq
            yield _sse(event.event, {**dict(event.data or {}), "seq": event.seq})

        if status in TERMINAL_JOB_STATUSES and not events:
            yield _sse(
                "job_finished", {"job_id": job_id, "status": status, "seq": seq}
            )
            return

        if asyncio.get_running_loop().time() > deadline:
            yield _sse(
                "timeout",
                {"job_id": job_id, "status": status, "seq": seq},
            )
            return

        if not events:
            await asyncio.sleep(settings.job_event_poll_interval_s)


# ---------- worker 侧 ----------


async def publish_pending(queue: RabbitMQJobQueue) -> bool:
    """按行加锁补发未确认的旧任务，收到发布确认后再标记。"""
    query = (sa.select(Job)
             .where(Job.status == QUEUED, Job.published_at.is_(None))
             .where(sa.or_(Job.deadline_at.is_(None), Job.deadline_at > sa.func.now()))
             .order_by(Job.id).limit(1).with_for_update(skip_locked=True))
    async with get_sessionmaker()() as session, session.begin():
        job = (await session.execute(query)).scalar_one_or_none()
        if job is None:
            return False
        await queue.publish(job.id)
        job.published_at = datetime.now(UTC)
    return True


async def claim(job_id: int) -> Job | None:
    """条件写领取。返回 None 表示这条 job 已被别人领走或已终态。"""
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        job = (
            await session.execute(
                sa.update(Job)
                .where(Job.id == job_id)
                .where(Job.status == QUEUED)
                .where(sa.or_(Job.deadline_at.is_(None), Job.deadline_at > now))
                .values(
                    status=RUNNING,
                    started_at=now,
                    heartbeat_at=now,
                    attempt_count=Job.attempt_count + 1,
                    updated_at=now,
                )
                .returning(Job)
            )
        ).scalar_one_or_none()
        await session.commit()
        return job


def remaining_seconds(job: Job) -> float | None:
    if job.deadline_at is None:
        return None
    return max(0.0, (job.deadline_at - datetime.now(UTC)).total_seconds())


async def job_status(job_id: int) -> str | None:
    async with get_sessionmaker()() as session:
        return await session.scalar(sa.select(Job.status).where(Job.id == job_id))


async def finish(
    *,
    job_id: int,
    status: str,
    error_code: str | None = None,
    error_detail: str | None = None,
) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            sa.update(Job)
            .where(Job.id == job_id, Job.status == RUNNING)
            .values(
                status=status,
                result=None,
                error_code=error_code,
                error_detail=error_detail,
                finished_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def reap_expired_jobs() -> int:
    """把超期仍在 running / queued 的 job 判死。已消耗的部分照常已扣费。"""
    async with get_sessionmaker()() as session:
        result = await session.execute(
            sa.update(Job)
            .where(Job.status.in_((QUEUED, RUNNING)))
            .where(Job.deadline_at.is_not(None))
            .where(Job.deadline_at < datetime.now(UTC))
            .values(
                status=DEADLINE_EXCEEDED,
                error_code="deadline_exceeded",
                error_detail="任务超过 deadline,已判死并释放 worker",
                finished_at=datetime.now(UTC),
            )
        )
        await session.commit()
        return int(result.rowcount or 0)


# ---------- helpers ----------

def _to_snapshot(job: Job) -> JobSnapshot:
    return JobSnapshot(
        id=job.id,
        user_id=job.user_id,
        kind=job.kind,
        status=job.status,
        resource_kind=job.resource_kind,
        resource_id=job.resource_id,
        result=job.result,
        error_code=job.error_code,
        error_detail=job.error_detail,
        last_seq=job.last_seq,
        created_at=job.created_at,
        finished_at=job.finished_at,
    )


def _sse(event: str, data: dict[str, Any]) -> dict[str, str]:
    return {
        "event": event,
        "data": json.dumps(data, ensure_ascii=False, default=str),
    }
