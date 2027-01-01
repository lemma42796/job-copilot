"""OpenAI 兼容接口的流式和非流式传输、错误映射与用量解析。"""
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
from jobcopilot_api.llm import web
from jobcopilot_api.llm.providers.options import completion_options
from jobcopilot_api.llm.tiers import DEEPSEEK


class AssistantStream:
    """只将正文传给预览，按 index 分别拼接各个调用的参数。"""

    def __init__(self):
        self.calls = {}
        self.reasoning = []
        self.finish = None

    def add(self, delta):
        if reasoning := getattr(delta, "reasoning_content", None):
            self.reasoning.append(reasoning)
        for index, item in enumerate(getattr(delta, "tool_calls", None) or []):
            call = self.calls.setdefault(getattr(item, "index", index), {
                "id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if item.id:
                call["id"] = item.id
            if item.function:
                fn = call["function"]
                fn["name"] += item.function.name or ""
                fn["arguments"] += item.function.arguments or ""

    def message(self, content, model):
        result = {"role": "assistant", "content": content}
        if self.calls:
            result["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        if model == DEEPSEEK and self.reasoning:
            result["reasoning_content"] = "".join(self.reasoning)
        if self.finish not in ("stop", "tool_calls"):
            result["incomplete"] = True
        return result


def _read_cached_tokens(usage: Any) -> int:
    """Pull `prompt_tokens_details.cached_tokens` defensively.

    The OpenAI SDK exposes this nested object as a Pydantic model when the
    provider includes it, but DashScope may omit it on cache misses. We
    read it as `Any` and fall back to 0 if absent.
    """
    hits = getattr(usage, "prompt_cache_hit_tokens", None)
    if hits is not None:
        return int(hits)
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


class ChatCompletionsProvider(Provider):
    def __init__(self, *, api_key: str, base_url: str) -> None:
        if not api_key:
            raise ValueError("Missing model API key")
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
            **completion_options(request),
        }
        if request.feature == web.FEATURE:
            if request.model != DEEPSEEK or on_token is not None:
                raise ValueError("联网查询需要 DeepSeek 非流式请求")
            kwargs["tools"] = [{"type": "deepseek_web_search"}, {"type": "deepseek_read_url"}]
        elif request.tools:
            kwargs["tools"] = request.tools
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
        assistant = None
        web_usage = None
        if request.feature == web.FEATURE:
            assistant, web_usage = web.deepseek_result(choice.message, choice.finish_reason == "stop")
        elif request.tools:
            output = AssistantStream()
            output.add(choice.message)
            output.finish = choice.finish_reason
            assistant = output.message(content, request.model)
        usage = resp.usage
        if usage is None:  # 计费层将缺失用量的请求送人工核账
            return ProviderResponse(
                content=content, assistant=assistant, web_usage=web_usage,
                provider_id=getattr(resp, "id", None),
                tokens_in=0,
                tokens_out=0,
                cached_tokens=0,
                cache_creation_input_tokens=0,
            )
        return ProviderResponse(
            content=content, assistant=assistant, web_usage=web_usage,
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
        output = AssistantStream()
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
                    if kwargs.get("tools"):
                        output.add(delta)
                        output.finish = chunk.choices[0].finish_reason or output.finish
                    piece = getattr(delta, "content", None)
                    if piece:
                        content_parts.append(piece)
                        if not output.calls:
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
            assistant=output.message("".join(content_parts), kwargs["model"]) if kwargs.get("tools") else None,
            provider_id=provider_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cached_tokens=cached_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
        )
