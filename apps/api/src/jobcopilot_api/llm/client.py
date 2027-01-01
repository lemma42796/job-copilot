"""LLMClient + Provider Protocols + BaseLLMClient (ADR-0004).

Layering:

  Agent  ──>  LLMClient (Protocol)  ──>  BaseLLMClient (concrete)
                                              │
                                              ├─> Provider (Protocol)
                                              │     └─> Dashscope / Dummy
                                              └─> CallLogger (Protocol)
                                                    └─> Noop / Memory / DB

Agents only see `LLMClient`. Tests inject a `BaseLLMClient` whose Provider
is a `DummyProvider` and whose CallLogger is `MemoryCallLogger` — that way
the entire client logic (retry, JSON repair, cost) is exercised end-to-end
without touching the network.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from time import monotonic, time_ns
from typing import Any, Protocol

import structlog
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)
from tenacity.wait import wait_base

from jobcopilot_api.infra import telemetry
from jobcopilot_api.llm.quota import Quota
from jobcopilot_api.settings import settings
from jobcopilot_api.llm import breaker, web
from jobcopilot_api.llm.cache_key import compute_cache_key
from jobcopilot_api.llm import semantic_cache
from jobcopilot_api.llm.cache_store import CacheStore, NoopCacheStore
from jobcopilot_api.llm.errors import (
    LLMAuthError,
    LLMSchemaInvalidError,
    LLMTimeoutError,
    LLMUpstreamError,
)
from jobcopilot_api.llm.pricing import cost_for, deepseek_quote, generation_rates, web_cost
from jobcopilot_api.llm.tiers import DEEPSEEK, ChatModel, ReasoningEffort, Tier, generation_config

logger = structlog.get_logger(__name__)

# ---------- Streaming ----------

OnTokenCallback = Callable[[str], Awaitable[None]]
"""Per-delta async callback for streaming generation. Provider implementations
that support streaming will invoke this for every token chunk; the final
`ProviderResponse` returned from `Provider.complete` still contains the full
content + usage so existing aggregation (cost / logger) is unaffected.

Structured previews reset their buffers between generation attempts."""

OnStreamReset = Callable[[], Awaitable[None]]

ChatMessage = dict[str, Any]

# ---------- Provider layer (thin SDK wrapper) ----------


@dataclass(frozen=True)
class ProviderRequest:
    model: str
    system: str
    user: str
    response_format: dict[str, Any] | None  # {"type": "json_object"} or None
    thinking_mode: bool
    timeout_s: float
    max_tokens: int = 4096
    temperature: float | None = None  # docs/TECH_DESIGN.md:agent 显式传不依赖默认
    # 调用方 feature 名(query_rewriter / quiz_generator / ...)。生产
    # 用于区分项目对话和其他调用。
    feature: str = ""
    billing: dict[str, Any] | None = None
    messages: list[ChatMessage] | None = None
    reasoning_effort: str | None = None
    # None 为普通请求，空字典为新会话，非空字典用于验证服务端续接点。
    continuation: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None

    @property
    def breaker_name(self) -> str:
        return "deepseek" if self.model == DEEPSEEK else "upstream"


@dataclass(frozen=True)
class ProviderResponse:
    content: str
    tokens_in: int
    tokens_out: int
    cached_tokens: int
    cache_creation_input_tokens: int = 0
    provider_id: str | None = None
    cost_cny: Decimal = Decimal(0)
    continuation: dict[str, Any] | None = None
    assistant: ChatMessage | None = None
    input_transport: dict[str, Any] | None = None
    web_usage: dict[str, int | None] | None = None


class Provider(Protocol):
    """SDK-level wrapper. Maps provider errors to LLM* exceptions.

    `on_token`(可选)非 None 时 provider 走 streaming 路径,每个 delta
    回调一次;返回值仍是完整 `ProviderResponse`(content + usage),与非流
    式语义一致。Provider 不支持流式时**也允许**忽略 `on_token`,但 ADR-0004
    生产路径上的 DashScope 必须实现。"""

    async def complete(
        self,
        request: ProviderRequest,
        *,
        on_token: OnTokenCallback | None = None,
    ) -> ProviderResponse: ...


# ---------- LLMClient layer (agent-facing) ----------


@dataclass(frozen=True)
class LLMResult:
    content: str
    parsed: BaseModel | None
    tokens_in: int
    tokens_out: int
    cached_tokens: int
    cost_cny: Decimal
    latency_ms: int
    model: str
    feature: str
    tier: Tier
    thinking_mode: bool
    success: bool
    error_code: str | None
    user_id: int | None
    trace_id: str | None
    related_entity: str | None
    related_id: int | None
    prompt_version_id: int | None
    cached: bool = False
    """True iff this result came from `CacheStore` (no upstream call). On
    cache hit `cost_cny`/`tokens_*` are zeroed — analytics that want
    "would-have-cost" should reconstruct from `llm_response_cache.response`."""
    cache_creation_input_tokens: int = 0
    """Provider-side explicit cache creation input tokens, if reported."""
    metadata: dict[str, Any] = field(default_factory=dict)
    """Agent-specific runtime metadata that should not be persisted in
    `llm_calls`, e.g. tool ref-id maps used by a service post-processor."""
    first_input_tokens: int = 0  # 原始请求的用量，不含结构化输出修复。
    continuation: dict[str, Any] | None = None
    assistant: ChatMessage | None = None


@dataclass
class LLMRequest:
    """Bundled keyword args for `LLMClient.complete`. Kept as a dataclass so
    callers can build it once and re-use for retry-style flows; agents that
    only call once should use the keyword-only `complete(...)` form."""

    feature: str
    tier: Tier
    system: str
    user: str
    messages: list[ChatMessage] | None = None
    response_schema: type[BaseModel] | None = None
    cache_system: bool = True
    timeout_s: float | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    user_id: int | None = None
    trace_id: str | None = None
    related_entity: str | None = None
    related_id: int | None = None
    prompt_version_id: int | None = None
    reasoning_effort: ReasoningEffort | None = None
    model: ChatModel | None = None


class LLMClient(Protocol):
    """Agent-facing surface. Implementations: `BaseLLMClient`.

    结构化预览使用 `on_stream_reset` 区分重试，最终结果仍通过 schema 校验。"""

    async def complete(
        self,
        *,
        feature: str,
        tier: Tier,
        system: str,
        user: str,
        messages: list[ChatMessage] | None = None,
        continuation: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        cache_system: bool = True,
        cache_response: bool = True,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: ChatModel | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        user_id: int | None = None,
        trace_id: str | None = None,
        related_entity: str | None = None,
        related_id: int | None = None,
        prompt_version_id: int | None = None,
        on_token: OnTokenCallback | None = None,
        on_stream_reset: OnStreamReset | None = None,
    ) -> LLMResult: ...


# ---------- CallLogger (commit D ships Noop + Memory; commit E adds DB) ----------


class CallLogger(Protocol):
    async def log(self, result: LLMResult) -> None: ...


class NoopCallLogger:
    """Default — drops the result. Used in environments where llm_calls is
    not wired (e.g. CLI scripts, ad-hoc REPLs)."""

    async def log(self, result: LLMResult) -> None:
        return None


@dataclass
class MemoryCallLogger:
    """In-memory accumulator for tests."""

    calls: list[LLMResult] = field(default_factory=list)

    async def log(self, result: LLMResult) -> None:
        self.calls.append(result)


# ---------- BaseLLMClient ----------


_SCHEMA_RETRY_PREAMBLE = (
    "Your previous response was not valid JSON matching the expected schema. "
    "Strictly conform to this JSON Schema and return a single JSON object only:\n"
)


@lru_cache(maxsize=64)
def schema_instruction(schema: type[BaseModel]) -> str:
    """Keep the inline JSON schema identical for budgeting and both request formats."""
    schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, indent=2)
    return f"Respond with a single JSON object that matches this schema:\n{schema_json}"


def _augment_with_schema(user: str, schema: type[BaseModel]) -> str:
    return f"{user}\n\n{schema_instruction(schema)}"


def _augment_messages_with_schema(
    messages: list[ChatMessage],
    schema: type[BaseModel],
) -> list[ChatMessage]:
    return [*messages, {"role": "user", "content": schema_instruction(schema)}]


def _retry_prompt(user: str, schema: type[BaseModel], bad_content: str) -> str:
    schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, indent=2)
    return (
        f"{user}\n\n"
        f"{_SCHEMA_RETRY_PREAMBLE}{schema_json}\n\n"
        f"Your previous (invalid) response was:\n{bad_content}"
    )


def _retry_messages(
    messages: list[ChatMessage],
    schema: type[BaseModel],
    bad_content: str,
) -> list[ChatMessage]:
    schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, indent=2)
    return [
        *messages,
        {
            "role": "user",
            "content": (
                f"{_SCHEMA_RETRY_PREAMBLE}{schema_json}\n\n"
                f"Your previous (invalid) response was:\n{bad_content}"
            ),
        },
    ]


def _messages_cache_key_text(messages: list[ChatMessage]) -> str:
    return json.dumps(
        messages,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _parse(content: str, schema: type[BaseModel]) -> BaseModel:
    data = json.loads(content)
    return schema.model_validate(data)


def _error_code_of(exc: BaseException) -> str:
    if isinstance(exc, LLMTimeoutError):
        return "timeout"
    if isinstance(exc, LLMUpstreamError):
        return f"upstream_{exc.upstream_status_code}"
    if isinstance(exc, LLMAuthError):
        return "auth"
    if isinstance(exc, LLMSchemaInvalidError):
        return "schema_invalid"
    return "unknown"


@dataclass
class _CallAccumulator:
    """Mutable scratch space carried through the call so `finally` can build
    the final LLMResult even on failure."""

    tokens_in: int = 0
    tokens_out: int = 0
    cached_tokens: int = 0
    cache_creation_input_tokens: int = 0
    content: str = ""
    parsed: BaseModel | None = None
    cost_cny: Decimal = Decimal(0)
    first_input_tokens: int = 0
    schema_attempt: int = 0  # 0 first try, 1 retry-with-schema-reminder
    continuation: dict[str, Any] | None = None
    assistant: ChatMessage | None = None


DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_WAIT: wait_base = wait_exponential(multiplier=0.5, max=4) + wait_random(0, 0.5)


class _AdmissionTimeout(Exception):
    pass


class BaseLLMClient:
    """Default `LLMClient` implementation.

    Behavior follows ADR-0004:
    - tier → (model, thinking_mode, timeout) via `tiers.tier_to_model`
    - tenacity retry on `LLMTimeoutError` / `LLMUpstreamError`
      (3 attempts, exp backoff + jitter)
    - JSON-schema repair: 1 single retry with the schema appended,
      *outside* tenacity (re-prompting is not the same as retrying)
    - cost: local computation via `pricing.cost_for`
    - logging: every call writes exactly one row through `CallLogger`,
      regardless of how many tenacity / schema attempts were made

    `retry_attempts` / `retry_wait` are injectable so tests can disable the
    backoff. Production callers should leave them at the ADR-0004 defaults.
    """

    def __init__(
        self,
        *,
        provider: Provider,
        meter_requests: bool = False,
        quota: Quota | None = None,
        logger: CallLogger | None = None,
        cache_store: CacheStore | None = None,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_wait: wait_base = DEFAULT_RETRY_WAIT,
        max_concurrency: int | None = None,
        concurrency_gate_factory: Callable[[], asyncio.Semaphore] | None = None,
    ) -> None:
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        if max_concurrency is not None and concurrency_gate_factory is not None:
            raise ValueError(
                "pass max_concurrency or concurrency_gate_factory, not both"
            )
        self._quota = quota
        self._provider = provider
        self._meter_requests = meter_requests
        self._logger: CallLogger = logger if logger is not None else NoopCallLogger()
        self._cache_store: CacheStore = (
            cache_store if cache_store is not None else NoopCacheStore()
        )
        self._retry_attempts = retry_attempts
        self._retry_wait = retry_wait
        local_gate = (
            asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None
        )
        self._concurrency_gate_factory = concurrency_gate_factory or (
            (lambda: local_gate) if local_gate is not None else None
        )

    async def complete(
        self,
        *,
        feature: str,
        tier: Tier,
        system: str = "",
        user: str = "",
        messages: list[ChatMessage] | None = None,
        continuation: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        cache_system: bool = True,
        cache_response: bool = True,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: ChatModel | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        user_id: int | None = None,
        trace_id: str | None = None,
        related_entity: str | None = None,
        related_id: int | None = None,
        prompt_version_id: int | None = None,
        on_token: OnTokenCallback | None = None,
        on_stream_reset: OnStreamReset | None = None,
    ) -> LLMResult:
        del cache_system  # ADR-0004 D2: explicit cache markers live in messages.
        cfg = generation_config(tier, model, reasoning_effort)
        billing: dict[str, Any] | None = None
        if self._meter_requests and user_id is not None:
            billing = dict(user_id=user_id, tier=tier.value, trace_id=trace_id, related_entity=related_entity,
                           related_id=related_id, prompt_version_id=prompt_version_id)
        effective_timeout = timeout_s if timeout_s is not None else cfg.default_timeout_s
        effective_max_tokens = max_tokens if max_tokens is not None else cfg.default_max_tokens
        started = monotonic()
        acc = _CallAccumulator()
        response_format: dict[str, Any] | None = (
            {"type": "json_object"} if response_schema is not None else None
        )
        first_messages = messages
        if messages is not None and response_schema is not None:
            if continuation is not None and messages and messages[0]["role"] == "system":
                # 固定约束放在开头，避免每步在工具结果后追加一条 schema。
                first_messages = [
                    {**messages[0], "content": _augment_with_schema(messages[0]["content"], response_schema)},
                    *messages[1:],
                ]
            else:
                first_messages = _augment_messages_with_schema(messages, response_schema)
        first_user = (
            _augment_with_schema(user, response_schema)
            if messages is None and response_schema is not None
            else user
        )
        # 结构化预览可用完整的缓存结果更新页面。纯文本流仍跳过缓存。
        if tools and response_schema:
            raise ValueError("工具调用不能同时使用结构化回复模板")
        can_cache = not tools and cache_response and (
            on_token is None or (response_schema is not None and on_stream_reset is not None)
        )
        cache_key_user = cache_key = ""
        if can_cache:
            cache_key_user = _messages_cache_key_text(first_messages) if first_messages is not None else first_user
            cache_key = compute_cache_key(
                model=cfg.model,
                system="" if first_messages is not None else system,
                user=cache_key_user,
                response_format=response_format,
                thinking_mode=cfg.thinking_mode,
                reasoning_effort=cfg.reasoning_effort,
                prompt_version_id=prompt_version_id,
                temperature=temperature,
                user_id=user_id,
            )

        success = False
        error_code: str | None = None
        cached = False
        try:
            cached_resp = await self._cache_store.get(cache_key) if can_cache else None
            if (
                cached_resp is None
                and can_cache
                and reasoning_effort is None
                and feature != "project_chat"
            ):
                # 项目对话的回复包含版本相关的写入指令，只能复用完全相同的上下文。
                # 思考档位也只由精确缓存键区分。
                # P6:精确 key 未命中时再试语义近似命中(默认关闭)。
                # 只在同一 user_id 的历史缓存里找,跨用户复用会泄露笔记内容。
                cached_resp = await semantic_cache.lookup(
                    user_id=user_id,
                    feature=feature,
                    model=cfg.model,
                    semantic_text=cache_key_user or "",
                )
            if cached_resp is not None:
                acc.content = cached_resp.content
                if response_schema is not None:
                    try:
                        acc.parsed = _parse(acc.content, response_schema)
                        cached = True
                    except (json.JSONDecodeError, PydanticValidationError):
                        # Cached payload 与当前 schema 不兼容(写入后 schema
                        # 被加了 required 字段等)→ 降级为 miss,继续走 LLM。
                        acc = _CallAccumulator()
                else:
                    cached = True

            if not cached:
                if billing is None:
                    await self._assert_can_spend(user_id)
                resp = await self._call_with_admission(
                    ProviderRequest(
                        billing=billing, model=cfg.model,
                        system=system,
                        user=first_user,
                        response_format=response_format,
                        thinking_mode=cfg.thinking_mode,
                        reasoning_effort=cfg.reasoning_effort,
                        timeout_s=effective_timeout,
                        max_tokens=effective_max_tokens,
                        temperature=temperature,
                        messages=first_messages,
                        continuation=continuation, tools=tools,
                        feature=feature,
                    ),
                    on_token=on_token,
                    on_stream_reset=on_stream_reset,
                )
                acc.first_input_tokens = resp.tokens_in
                self._absorb(acc, resp)

                if response_schema is not None:
                    try:
                        acc.parsed = _parse(acc.content, response_schema)
                    except (json.JSONDecodeError, PydanticValidationError):
                        acc.schema_attempt = 1
                        retry_resp = await self._call_with_admission(
                            ProviderRequest(
                                billing=billing, model=cfg.model,
                                system=system,
                                user=(
                                    _retry_prompt(user, response_schema, acc.content)
                                    if messages is None
                                    else ""
                                ),
                                response_format=response_format,
                                thinking_mode=cfg.thinking_mode,
                                reasoning_effort=cfg.reasoning_effort,
                                timeout_s=effective_timeout,
                                max_tokens=effective_max_tokens,
                                temperature=temperature,
                                messages=(
                                    _retry_messages(messages, response_schema, acc.content)
                                    if messages is not None
                                    else None
                                ),
                                feature=feature,
                            ),
                            on_token=on_token,
                            on_stream_reset=on_stream_reset,
                        )
                        self._absorb(acc, retry_resp)
                        try:
                            acc.parsed = _parse(acc.content, response_schema)
                        except (json.JSONDecodeError, PydanticValidationError) as e2:
                            raise LLMSchemaInvalidError(
                                f"schema validation failed after 1 retry: {e2}"
                            ) from e2

            success = True
        except (
            LLMTimeoutError,
            LLMUpstreamError,
            LLMAuthError,
            LLMSchemaInvalidError,
        ) as exc:
            error_code = _error_code_of(exc)
            result = self._build_result(
                acc=acc,
                cfg=cfg,
                started=started,
                feature=feature,
                tier=tier,
                user_id=user_id,
                trace_id=trace_id,
                related_entity=related_entity,
                related_id=related_id,
                prompt_version_id=prompt_version_id,
                success=False,
                error_code=error_code,
                cached=False,
            )
            if billing is None:
                await self._logger.log(result)
            logger.warning(
                "llm_call_completed",
                feature=feature,
                model=result.model,
                tier=tier.value,
                trace_id=trace_id,
                related_entity=related_entity,
                related_id=related_id,
                latency_ms=result.latency_ms,
                tokens_in=result.tokens_in,
                tokens_out=result.tokens_out,
                cost_cny=str(result.cost_cny),
                cached=False,
                success=False,
                error_code=result.error_code,
            )
            raise

        result = self._build_result(
            acc=acc,
            cfg=cfg,
            started=started,
            feature=feature,
            tier=tier,
            user_id=user_id,
            trace_id=trace_id,
            related_entity=related_entity,
            related_id=related_id,
            prompt_version_id=prompt_version_id,
            success=success,
            error_code=None,
            cached=cached,
        )
        if billing is None or cached:
            await self._logger.log(result)
        logger.info(
            "llm_call_completed",
            feature=feature,
            model=result.model,
            tier=tier.value,
            trace_id=trace_id,
            related_entity=related_entity,
            related_id=related_id,
            latency_ms=result.latency_ms,
            tokens_in=result.tokens_in,
            tokens_out=result.tokens_out,
            cost_cny=str(result.cost_cny),
            cached=result.cached,
            success=True,
            error_code=None,
        )

        # 只缓存完成并通过校验的结果。
        if not cached and can_cache:
            await self._cache_store.put(
                cache_key=cache_key,
                model=cfg.model,
                feature=feature,
                prompt_version_id=prompt_version_id,
                request={
                    "system": system if first_messages is None else "",
                    "user": first_user if first_messages is None else "",
                    "messages": first_messages,
                    "response_format": response_format,
                    "thinking_mode": cfg.thinking_mode,
                    "reasoning_effort": cfg.reasoning_effort,
                },
                response={
                    "content": acc.content,
                    "tokens_in": acc.tokens_in,
                    "tokens_out": acc.tokens_out,
                    "cached_tokens": acc.cached_tokens,
                    "cache_creation_input_tokens": acc.cache_creation_input_tokens,
                },
            )
            # P6:给刚写入的行补 user_id + 请求向量,让它以后能被近似命中。
            if reasoning_effort is None:
                await semantic_cache.remember(
                    cache_key=cache_key,
                    user_id=user_id,
                    semantic_text=cache_key_user or "",
                )

        return result

    # ---------- internals ----------

    @staticmethod
    async def _assert_can_spend(user_id: int | None) -> None:
        # Imported lazily: billing pulls in the ORM layer, and `llm.client`
        # must stay importable in unit tests that never touch a database.
        from jobcopilot_api.services import billing_service

        await billing_service.assert_can_spend(user_id)

    async def _call_with_admission(
        self,
        request: ProviderRequest,
        *,
        on_token: OnTokenCallback | None = None,
        on_stream_reset: OnStreamReset | None = None,
    ) -> ProviderResponse:
        """Apply process-wide backpressure before touching the provider."""
        # P7:熔断先于闸门 —— 熔断期内连信号量都不该占。
        breaker.check(request.breaker_name)
        try:
            return await self._call_with_retry(
                request, on_token=on_token, on_stream_reset=on_stream_reset
            )
        except _AdmissionTimeout as exc:
            # Outside tenacity: exhausting the queue budget must not start a new wait.
            raise LLMTimeoutError("模型请求等待额度超时") from exc

    async def _dispatch(self, request: ProviderRequest, *, on_token: OnTokenCallback | None) -> ProviderResponse:
        async def send() -> ProviderResponse:
            if not telemetry.active():
                return await self._provider.complete(request, on_token=on_token)
            started = time_ns()

            async def first_chunk(piece: str) -> None:
                nonlocal started
                if started and piece:
                    with telemetry.stage("model.first_chunk", since=started):
                        started = 0
                if on_token is not None:
                    await on_token(piece)

            with telemetry.stage("model.request"):
                return await self._provider.complete(
                    request, on_token=first_chunk if on_token is not None else None
                )

        # 限流等待结束后逐次取价。流式响应和结算重试不能按结束时间重新定价。
        quote = deepseek_quote() if request.model == DEEPSEEK else None

        async def priced_send() -> ProviderResponse:
            response = await send()
            cost = cost_for(model=request.model, tokens_in=response.tokens_in, tokens_out=response.tokens_out,
                            cached_tokens=response.cached_tokens, quote=quote,
                            cache_creation_input_tokens=response.cache_creation_input_tokens)
            if response.web_usage:
                cost += web_cost(request.model, response.web_usage["search"] or 0, response.web_usage["read"] or 0)
            return replace(response, cost_cny=cost)

        if request.billing is None:
            return await priced_send()

        from jobcopilot_api.llm.providers.options import completion_options
        from jobcopilot_api.models.llm_call import LlmCall
        from jobcopilot_api.services.model_billing import UNIT, metered

        # 保守估计输入，含消息包装和图片。最终以供应商返回的用量为准。
        payload = request.messages or [request.system, request.user]
        size = len(json.dumps(payload, ensure_ascii=False).encode()) + 32 * len(payload)
        if request.tools:
            size += len(json.dumps(request.tools, ensure_ascii=False).encode())
        rates = generation_rates(request.model, quote)
        options = completion_options(request)
        output_limit = options.get("max_completion_tokens", options.get("max_tokens", request.max_tokens))
        estimate = (size * max(rates.in_, rates.cache_creation_in) + output_limit * rates.out) / 1_000_000
        if request.feature == web.FEATURE:
            # 给服务端检索补入的网页正文与搜索费预留额度，实际按返回用量结算。
            estimate += 32768 * rates.in_ / 1_000_000 + web_cost(request.model, 4, 4)
        call = LlmCall(**request.billing, model=request.model, feature=request.feature,
                       thinking_mode=request.thinking_mode, billing_channel="generation")
        if quote:
            call.metadata_json = {"pricing": quote.metadata()}
        response = await metered(call, estimate, priced_send, lambda r: r.cost_cny)
        if quote and response.tokens_in:
            # 按每次扣款精度累加，跨时段格式修复后的展示金额与流水一致。
            return replace(response, cost_cny=response.cost_cny.quantize(UNIT, rounding=ROUND_HALF_UP))
        return response

    async def _send_once(
        self, request: ProviderRequest, on_token: OnTokenCallback | None
    ) -> ProviderResponse:
        async with AsyncExitStack() as stack:
            if self._quota is None:
                if self._concurrency_gate_factory:
                    with telemetry.stage("model.quota", enabled=telemetry.active()):
                        await stack.enter_async_context(self._concurrency_gate_factory())
                return await self._dispatch(request, on_token=on_token)

            messages = request.messages if request.messages is not None else [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ]
            size = len(json.dumps(messages, ensure_ascii=False).encode())
            if request.tools:
                size += len(json.dumps(request.tools, ensure_ascii=False).encode())
            try:
                async with asyncio.timeout(settings.llm_wait_seconds):
                    gate = self._concurrency_gate_factory() if self._concurrency_gate_factory else None
                    with telemetry.stage("model.quota", enabled=telemetry.active()):
                        reservation = await self._quota.acquire(
                            request.model, (size + 2) // 3, stack, gate
                        )
            except TimeoutError as exc:
                raise _AdmissionTimeout from exc

            async def track(piece: str) -> None:
                reservation.output_bytes += len(piece.encode())
                if on_token is not None:
                    await on_token(piece)

            try:
                response = await self._dispatch(
                    request, on_token=track if on_token is not None else None
                )
                if response.tokens_in:
                    reservation.actual = response.tokens_in + response.tokens_out
                else:
                    reservation.output_bytes = max(
                        reservation.output_bytes, len(response.content.encode())
                    )
                return response
            finally:
                await reservation.settle()

    async def _call_with_retry(
        self,
        request: ProviderRequest,
        *,
        on_token: OnTokenCallback | None = None,
        on_stream_reset: OnStreamReset | None = None,
    ) -> ProviderResponse:
        async for attempt in AsyncRetrying(
            retry=retry_if_exception_type((LLMTimeoutError, LLMUpstreamError)),
            stop=stop_after_attempt(1 if request.feature == web.FEATURE else self._retry_attempts),
            wait=self._retry_wait,
            reraise=True,
        ):
            with attempt:
                if on_stream_reset is not None:
                    await on_stream_reset()
                try:
                    resp = await self._send_once(request, on_token)
                except LLMUpstreamError as exc:
                    if exc.upstream_status_code == 429:
                        breaker.record_rate_limited(request.breaker_name)
                    raise
                breaker.record_success(request.breaker_name)
                return resp
        # Unreachable: AsyncRetrying with reraise=True always either returns or raises.
        raise RuntimeError("retry loop exited without result")  # pragma: no cover

    @staticmethod
    def _absorb(acc: _CallAccumulator, resp: ProviderResponse) -> None:
        acc.cost_cny += resp.cost_cny
        acc.tokens_in += resp.tokens_in
        acc.tokens_out += resp.tokens_out
        acc.cached_tokens += resp.cached_tokens
        acc.cache_creation_input_tokens += resp.cache_creation_input_tokens
        acc.content = resp.content
        acc.continuation = resp.continuation
        acc.assistant = resp.assistant

    @staticmethod
    def _build_result(
        *,
        acc: _CallAccumulator,
        cfg: Any,
        started: float,
        feature: str,
        tier: Tier,
        user_id: int | None,
        trace_id: str | None,
        related_entity: str | None,
        related_id: int | None,
        prompt_version_id: int | None,
        success: bool,
        error_code: str | None,
        cached: bool,
    ) -> LLMResult:
        latency_ms = int((monotonic() - started) * 1000)
        return LLMResult(
            content=acc.content,
            parsed=acc.parsed,
            first_input_tokens=acc.first_input_tokens,
            continuation=acc.continuation, assistant=acc.assistant,
            tokens_in=acc.tokens_in,
            tokens_out=acc.tokens_out,
            cached_tokens=acc.cached_tokens,
            cache_creation_input_tokens=acc.cache_creation_input_tokens,
            cost_cny=acc.cost_cny,
            latency_ms=latency_ms,
            model=cfg.model,
            feature=feature,
            tier=tier,
            thinking_mode=cfg.thinking_mode,
            success=success,
            error_code=error_code,
            user_id=user_id,
            trace_id=trace_id,
            related_entity=related_entity,
            related_id=related_id,
            prompt_version_id=prompt_version_id,
            cached=cached,
        )
