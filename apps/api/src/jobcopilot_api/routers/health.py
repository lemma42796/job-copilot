"""Health check router."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from jobcopilot_api import __version__
from jobcopilot_api.infra.db import get_engine

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    version: str = Field(description="API package version")
    env: str = Field(description="Runtime environment")
    timestamp: datetime = Field(description="Server time (UTC)")


@router.get("/health", response_model=HealthResponse, summary="Liveness probe")
async def get_health() -> HealthResponse:
    from jobcopilot_api.settings import settings

    return HealthResponse(
        status="ok",
        version=__version__,
        env=settings.env,
        timestamp=datetime.now(UTC),
    )


@router.get("/ready", include_in_schema=False)
async def readiness() -> dict[str, str]:
    try:
        async with asyncio.timeout(2), get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
    except (TimeoutError, OSError, SQLAlchemyError) as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ready"}
