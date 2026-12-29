"""历史通用任务与事件的只读响应。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class JobOut(BaseModel):
    id: int
    kind: str
    status: Literal[
        "queued",
        "running",
        "succeeded",
        "failed",
        "insufficient_balance",
        "deadline_exceeded",
    ]
    resource_kind: str | None = None
    resource_id: int | None = None
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_detail: str | None = None
    last_seq: int = 0
    created_at: datetime | None = None
    finished_at: datetime | None = None


class JobEventOut(BaseModel):
    seq: int
    event: str
    data: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class JobEventListOut(BaseModel):
    job_id: int
    status: str
    events: list[JobEventOut]
