"""历史通用任务与事件表。保留原有状态和事件序号，支持查询和断线续读。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, func
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from jobcopilot_api.models.base import Base, IDMixin

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
INSUFFICIENT_BALANCE = "insufficient_balance"
DEADLINE_EXCEEDED = "deadline_exceeded"

TERMINAL_JOB_STATUSES: frozenset[str] = frozenset(
    {SUCCEEDED, FAILED, INSUFFICIENT_BALANCE, DEADLINE_EXCEEDED}
)


class Job(Base, IDMixin):
    __tablename__ = "jobs"

    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default=QUEUED
    )

    dedupe_key: Mapped[str | None] = mapped_column(String(200))
    """同一逻辑任务的去重键;唯一索引只在非终态行上生效。"""

    payload: Mapped[dict[str, Any]] = mapped_column(
        postgresql.JSONB,
        nullable=False,
        server_default=func.cast("{}", postgresql.JSONB),
    )
    result: Mapped[dict[str, Any] | None] = mapped_column(postgresql.JSONB)

    # 业务资源关联,让前端从 job 跳回 session / analysis 详情。
    resource_kind: Mapped[str | None] = mapped_column(String(40))
    resource_id: Mapped[int | None] = mapped_column(BigInteger)

    error_code: Mapped[str | None] = mapped_column(String(60))
    error_detail: Mapped[str | None] = mapped_column(Text())

    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    last_seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    """已写入的最大 job_events.seq。"""

    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class JobEvent(Base, IDMixin):
    __tablename__ = "job_events"

    job_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(
        postgresql.JSONB,
        nullable=False,
        server_default=func.cast("{}", postgresql.JSONB),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
