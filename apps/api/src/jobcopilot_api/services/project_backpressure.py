"""项目对话提交时的队列容量检查。"""

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.errors import JobCopilotError
from jobcopilot_api.settings import settings


class QueueOverloadedError(JobCopilotError):
    """项目对话达到水位时拒绝提交，提示客户端稍后重试。"""

    status_code = 503
    code = "queue_overloaded"
    title = "任务队列已满,请稍后重试"

    def __init__(self, detail: str = "", **kwargs: Any) -> None:
        super().__init__(detail, **kwargs)
        self.headers["Retry-After"] = str(settings.queue_retry_after_seconds)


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
