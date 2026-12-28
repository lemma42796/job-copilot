"""DashscopeProvider — DashScope OpenAI-compatible endpoint (ADR-0003).

Endpoint: `settings.dashscope_openai_base_url`
SDK:      OpenAI-compatible AsyncOpenAI;有 Langfuse key 时才走
          `langfuse.openai` 自动 instrument,否则走原生 OpenAI client。
          错误类仍从 `openai` 导(langfuse 只 wrap 客户端类,不 wrap 错误)。

Error mapping (ADR-0004 D3):

  APITimeoutError / APIConnectionError      -> LLMTimeoutError (retryable)
  RateLimitError (429)                       -> LLMUpstreamError(429) (retryable)
  InternalServerError (>=500)                -> LLMUpstreamError(status) (retryable)
  AuthenticationError / PermissionDeniedError
    / BadRequestError / NotFoundError
    / UnprocessableEntityError               -> LLMAuthError (NOT retryable)

Qwen 的思考参数通过 OpenAI SDK 的 `extra_body` 传入。
"""

from __future__ import annotations

from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)

from jobcopilot_api.infra.langfuse import build_async_openai_client
from jobcopilot_api.llm.client import (
    OnTokenCallback,
    Provider,
    ProviderRequest,
    ProviderResponse,
)
from jobcopilot_api.llm.errors import LLMAuthError, LLMTimeoutError, LLMUpstreamError
from jobcopilot_api.settings import settings

_QWEN_FLASH_MAX_COMPLETION_TOKENS = 131072
_QWEN_FLASH_DEFAULT_REASONING_TOKENS = 131072
_QWEN_FLASH_REASONING_TOKENS = {
    "none": 0,
    "minimal": 4096,
    "low": 4096,
    "medium": 16384,
    "high": 262144,
    "xhigh": 262144,
    "max": 262144,
}


def chat_completion_options(
    *,
    model: str,
    thinking_mode: bool,
    reasoning_effort: str | None,
    max_tokens: int,
    temperature: float | None,
) -> dict[str, Any]:
    extra_body: dict[str, Any] = {"enable_thinking": thinking_mode}
    if thinking_mode and reasoning_effort is not None:
        # reasoning_effort 和 thinking_budget 同时传会被百炼拒绝。
        extra_body["reasoning_effort"] = reasoning_effort

    options: dict[str, Any] = {"extra_body": extra_body}
    if model == "qwen3.8-flash":
        reasoning_tokens = 0
        if thinking_mode:
            reasoning_tokens = _QWEN_FLASH_REASONING_TOKENS.get(
                reasoning_effort or "", _QWEN_FLASH_DEFAULT_REASONING_TOKENS
            )
            if reasoning_tokens and temperature is not None:
                temperature = max(temperature, 0.6)
        # 调用方的 max_tokens 是正文预算。新参数同时计入思考 Token。
        options["max_completion_tokens"] = min(
            max_tokens + reasoning_tokens, _QWEN_FLASH_MAX_COMPLETION_TOKENS
        )
    else:
        options["max_tokens"] = max_tokens

    if temperature is not None:
        options["temperature"] = temperature
    return options


def _read_cached_tokens(usage: Any) -> int:
    """Pull `prompt_tokens_details.cached_tokens` defensively.

    The OpenAI SDK exposes this nested object as a Pydantic model when the
    provider includes it, but DashScope may omit it on cache misses. We
    read it as `Any` and fall back to 0 if absent.
    """
    details = getattr(usage, "prompt_tokens_details", None)
    if details is None:
        return 0
    cached = getattr(details, "cached_tokens", None)
    if cached is None:
        return 0
    return int(cached)


def _read_cache_creation_input_tokens(usage: Any) -> int:
    details = getattr(usage, "prompt_tokens_details", None)
    if details is None:
        return 0
    created = getattr(details, "cache_creation_input_tokens", None)
    if created is None:
        return 0
    return int(created)


class DashscopeProvider(Provider):
    def __init__(self, *, api_key: str, base_url: str | None = None) -> None:
        if not api_key:
            raise ValueError("DashscopeProvider requires a non-empty api_key")
        if base_url is None:
            base_url = settings.dashscope_openai_base_url
        self._client = build_async_openai_client(api_key=api_key, base_url=base_url, max_retries=0)

    async def complete(
        self,
        request: ProviderRequest,
        *,
        on_token: OnTokenCallback | None = None,
    ) -> ProviderResponse:
        kwargs: dict[str, Any] = {
            "model": request.model,
            "messages": request.messages
            if request.messages is not None
            else [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "timeout": request.timeout_s,
            **chat_completion_options(
                model=request.model,
                thinking_mode=request.thinking_mode,
                reasoning_effort=request.reasoning_effort,
                max_tokens=request.max_tokens,
                temperature=request.temperature,
            ),
        }
        if request.response_format is not None:
            kwargs["response_format"] = request.response_format

        if on_token is not None:
            return await self._complete_stream(kwargs, on_token=on_token)

        try:
            resp = await self._client.chat.completions.create(**kwargs)
        except (APITimeoutError, APIConnectionError) as e:
            raise LLMTimeoutError(str(e)) from e
        except RateLimitError as e:
            raise LLMUpstreamError(str(e), status_code=429) from e
        except InternalServerError as e:
            raise LLMUpstreamError(str(e), status_code=e.status_code or 500) from e
        except (
            AuthenticationError,
            PermissionDeniedError,
            BadRequestError,
            NotFoundError,
            UnprocessableEntityError,
        ) as e:
            raise LLMAuthError(str(e)) from e
        except APIStatusError as e:
            # Catch-all for any other 4xx/5xx the SDK didn't sub-class above.
            status = e.status_code or 0
            if status >= 500 or status == 429:
                raise LLMUpstreamError(str(e), status_code=status) from e
            raise LLMAuthError(str(e)) from e

        choice = resp.choices[0]
        content = choice.message.content or ""
        usage = resp.usage
        if usage is None:  # pragma: no cover - DashScope always returns usage
            return ProviderResponse(
                content=content,
                provider_id=getattr(resp, "id", None),
                tokens_in=0,
                tokens_out=0,
                cached_tokens=0,
                cache_creation_input_tokens=0,
            )
        return ProviderResponse(
            content=content,
            provider_id=getattr(resp, "id", None),
            tokens_in=int(usage.prompt_tokens),
            tokens_out=int(usage.completion_tokens),
            cached_tokens=_read_cached_tokens(usage),
            cache_creation_input_tokens=_read_cache_creation_input_tokens(usage),
        )

    async def _complete_stream(
        self,
        kwargs: dict[str, Any],
        *,
        on_token: OnTokenCallback,
    ) -> ProviderResponse:
        """Streaming variant: emit deltas via callback while accumulating
        the full content + usage to return.

        DashScope OpenAI-compat 实测 `stream_options={"include_usage": True}`
        在最末一帧(`choices=[]` 的 sentinel chunk)给出完整 usage,与 OpenAI
        语义对齐;这里依赖此行为,若 provider 不返回 usage 则降级到 0
        (与非流式 `usage is None` 分支一致)。"""
        stream_kwargs = {**kwargs, "stream": True, "stream_options": {"include_usage": True}}
        content_parts: list[str] = []
        tokens_in = 0
        tokens_out = 0
        cached_tokens = 0
        cache_creation_input_tokens = 0
        provider_id = None
        try:
            stream = await self._client.chat.completions.create(**stream_kwargs)
            try:
                async for chunk in stream:
                    provider_id = provider_id or getattr(chunk, "id", None)
                    if chunk.usage is not None:
                        tokens_in = int(chunk.usage.prompt_tokens)
                        tokens_out = int(chunk.usage.completion_tokens)
                        cached_tokens = _read_cached_tokens(chunk.usage)
                        cache_creation_input_tokens = _read_cache_creation_input_tokens(chunk.usage)
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    piece = getattr(delta, "content", None)
                    if piece:
                        content_parts.append(piece)
                        await on_token(piece)
            finally:
                await stream.close()
        except (APITimeoutError, APIConnectionError) as e:
            raise LLMTimeoutError(str(e)) from e
        except RateLimitError as e:
            raise LLMUpstreamError(str(e), status_code=429) from e
        except InternalServerError as e:
            raise LLMUpstreamError(str(e), status_code=e.status_code or 500) from e
        except (
            AuthenticationError,
            PermissionDeniedError,
            BadRequestError,
            NotFoundError,
            UnprocessableEntityError,
        ) as e:
            raise LLMAuthError(str(e)) from e
        except APIStatusError as e:
            status = e.status_code or 0
            if status >= 500 or status == 429:
                raise LLMUpstreamError(str(e), status_code=status) from e
            raise LLMAuthError(str(e)) from e

        return ProviderResponse(
            content="".join(content_parts),
            provider_id=provider_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cached_tokens=cached_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
        )
