"""缓存命中与无用户归属的模型调用日志。付费请求由 model_billing 按次记录。"""

from __future__ import annotations

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobcopilot_api.llm.client import LLMResult
from jobcopilot_api.llm.write_buffer import WriteBuffer
from jobcopilot_api.models.llm_call import LlmCall

log = structlog.get_logger(__name__)


class DBCallLogger:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        buffer: WriteBuffer | None = None,
    ) -> None:
        self._buffer = buffer
        self._sessionmaker = sessionmaker

    def _get_sessionmaker(self) -> async_sessionmaker[AsyncSession]:
        if self._sessionmaker is not None:
            return self._sessionmaker
        from jobcopilot_api.infra.db import get_sessionmaker

        return get_sessionmaker()

    async def log(self, result: LLMResult) -> None:
        try:
            if self._buffer is not None:
                await self._buffer.record(_to_record(result))
                return
            async with self._get_sessionmaker()() as session:
                record = _to_record(result)
                session.add(record)
                await session.commit()
        except Exception as exc:
            log.warning(
                "llm_call_log_failed",
                feature=result.feature,
                tier=result.tier.value,
                model=result.model,
                error=str(exc),
            )


def _to_record(result: LLMResult) -> LlmCall:
    return LlmCall(
        user_id=result.user_id,
        feature=result.feature,
        tier=result.tier.value,
        model=result.model,
        thinking_mode=result.thinking_mode,
        tokens_in=result.tokens_in,
        cached_tokens=result.cached_tokens,
        cache_creation_input_tokens=result.cache_creation_input_tokens,
        tokens_out=result.tokens_out,
        cost_cny=result.cost_cny,
        latency_ms=result.latency_ms,
        success=result.success,
        error_code=result.error_code,
        cached=result.cached,
        metadata_json=result.metadata,
        trace_id=result.trace_id,
        related_entity=result.related_entity,
        related_id=result.related_id,
        prompt_version_id=result.prompt_version_id,
    )
