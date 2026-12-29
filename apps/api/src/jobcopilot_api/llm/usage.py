"""无归属或免费向量请求的日志。付费请求由 model_billing 按次记录。"""

from __future__ import annotations

from decimal import Decimal

import structlog

from jobcopilot_api.infra.db import get_sessionmaker
from jobcopilot_api.models.llm_call import LlmCall

log = structlog.get_logger(__name__)

FEATURE_RERANK = "rerank"
FEATURE_EMBEDDING = "embedding"


async def record_usage(
    *,
    user_id: int | None,
    feature: str,
    channel: str,
    model: str,
    tokens_in: int,
    tokens_out: int = 0,
    cost_cny: Decimal,
    latency_ms: int,
    success: bool,
    error_code: str | None = None,
    related_entity: str | None = None,
    related_id: int | None = None,
    metadata: dict | None = None,
) -> None:
    try:
        from jobcopilot_api.infra.llm import get_llm_buffer

        record = LlmCall(
            user_id=user_id,
            feature=feature,
            tier="none",
            model=model,
            thinking_mode=False,
            tokens_in=tokens_in,
            cached_tokens=0,
            cache_creation_input_tokens=0,
            tokens_out=tokens_out,
            cost_cny=cost_cny,
            latency_ms=latency_ms,
            success=success,
            error_code=error_code,
            cached=False,
            metadata_json=metadata or {},
            related_entity=related_entity,
            related_id=related_id,
        )
        buffer = get_llm_buffer()
        if buffer is not None:
            await buffer.record(record)
            return
        async with get_sessionmaker()() as session:
            session.add(record)
            await session.commit()
    except Exception as exc:
        log.warning(
            "usage_log_failed",
            feature=feature,
            model=model,
            cost_cny=str(cost_cny),
            error=str(exc),
        )
