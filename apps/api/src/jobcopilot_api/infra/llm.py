"""LLMClient assembly + FastAPI dependency.

Mirrors the lazy-cache style of `infra.db`: a process-level singleton built
on first access, so endpoints share one underlying connection pool. Tests
override via `app.dependency_overrides[get_llm_client]`.

Non-billable logs and exact cache hits publish to a separate durable queue.
"""

from __future__ import annotations

import httpx

from jobcopilot_api.infra.db import get_sessionmaker
from jobcopilot_api.infra.redis_client import close_redis
from jobcopilot_api.llm.admission import get_llm_admission_gate
from jobcopilot_api.llm.cache_store import CacheStore, NoopCacheStore, PostgresCacheStore
from jobcopilot_api.llm.client import (
    BaseLLMClient, CallLogger, LLMClient, OnTokenCallback, Provider, ProviderRequest, ProviderResponse,
)
from jobcopilot_api.llm.db_logger import DBCallLogger
from jobcopilot_api.llm.errors import LLMAuthError
from jobcopilot_api.llm.providers.chat_completions import ChatCompletionsProvider
from jobcopilot_api.llm.providers.dashscope import DashscopeProvider
from jobcopilot_api.llm.tiers import DEEPSEEK, QWEN
from jobcopilot_api.llm.providers.stub import StubProvider
from jobcopilot_api.llm.quota import Quota
from jobcopilot_api.llm.write_buffer import WriteBuffer
from jobcopilot_api.settings import settings

_quota: Quota | None = None
_rerank_client: httpx.AsyncClient | None = None
_buffer: WriteBuffer | None = None


def start_llm_buffer() -> WriteBuffer:
    global _buffer
    if _buffer is None:
        _buffer = WriteBuffer(get_sessionmaker())
        reset_client()
    return _buffer


def get_llm_buffer() -> WriteBuffer | None:
    return _buffer


async def close_llm() -> None:
    global _buffer, _rerank_client
    reset_client()
    if _rerank_client is not None:
        await _rerank_client.aclose()
        _rerank_client = None
    if _buffer is not None:
        await _buffer.close()
        _buffer = None
    await close_quota()


async def close_quota() -> None:
    global _quota
    if _quota is not None:
        await close_redis(_quota.redis)
        _quota = None
        reset_client()


_client: LLMClient | None = None


class ModelRouter:
    def __init__(self, providers: dict[str, Provider]) -> None:
        self.providers = providers

    async def complete(self, request: ProviderRequest, *, on_token: OnTokenCallback | None = None) -> ProviderResponse:
        provider = self.providers.get(request.model)
        if provider is None:
            raise LLMAuthError("所选模型未配置")
        return await provider.complete(request, on_token=on_token)


def _build_default_provider() -> Provider:
    # P8 压测:JOBCOPILOT_LLM_PROVIDER=stub 时上游换为固定延迟 / 固定并发
    # 上限的假实现,零真实调用零真实余额。
    if settings.llm_provider == "stub":
        return StubProvider()
    providers: dict[str, Provider] = {QWEN: DashscopeProvider(api_key=settings.dashscope_api_key)}
    if settings.deepseek_api_key:
        providers[DEEPSEEK] = ChatCompletionsProvider(
            api_key=settings.deepseek_api_key, base_url="https://api.deepseek.com",
        )
    return ModelRouter(providers)


def get_rerank_client() -> httpx.AsyncClient:
    global _rerank_client
    if _rerank_client is None:
        _rerank_client = httpx.AsyncClient(base_url=settings.dashscope_origin, timeout=30)
    return _rerank_client


def get_quota() -> Quota | None:
    global _quota
    if settings.llm_redis_url and _quota is None:
        _quota = Quota()
    return _quota


def _build_default_client() -> LLMClient:
    provider = _build_default_provider()
    sessionmaker = get_sessionmaker()
    logger: CallLogger = DBCallLogger(sessionmaker, buffer=_buffer)
    cache_store: CacheStore = (
        PostgresCacheStore(sessionmaker, _buffer)
        if settings.llm_cache_enabled
        else NoopCacheStore()
    )
    return BaseLLMClient(
        provider=provider,
        meter_requests=True,
        quota=get_quota(),
        logger=logger,
        cache_store=cache_store,
        concurrency_gate_factory=get_llm_admission_gate,
    )


def get_llm_client() -> LLMClient:
    """FastAPI dependency. First call constructs the singleton; later calls
    re-use it. Raises `ValueError` if `JOBCOPILOT_DASHSCOPE_API_KEY` is empty."""
    global _client
    if _client is None:
        _client = _build_default_client()
    return _client


def reset_client() -> None:
    """Test helper: drop the cached client so the next `get_llm_client()`
    rebuilds with current settings (or with a test-injected provider)."""
    global _client
    _client = None
