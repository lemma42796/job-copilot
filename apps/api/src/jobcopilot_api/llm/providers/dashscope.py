"""百炼项目对话可续接 Responses，独立联网请求关闭存储，其他任务使用 Chat Completions。"""
import json
from hashlib import sha256

from openai import APIConnectionError, APIStatusError

from jobcopilot_api.llm.client import ProviderRequest, ProviderResponse
from jobcopilot_api.llm.errors import LLMAuthError, LLMTimeoutError, LLMUpstreamError
from jobcopilot_api.llm.providers.chat_completions import ChatCompletionsProvider
from jobcopilot_api.llm import web
from jobcopilot_api.llm.providers.options import completion_options
from jobcopilot_api.settings import settings


def prefix_digest(options, messages):
    data = json.dumps([options, messages], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(data.encode()).hexdigest()


def response_input(messages):
    for message in messages:
        content = message["content"]
        if message["role"] == "tool":
            yield {"type": "function_call_output", "call_id": message["tool_call_id"], "output": content}
            continue
        if isinstance(content, list):
            content = [
                {"type": "input_image", "image_url": part["image_url"]["url"]}
                if part["type"] == "image_url" else {"type": "input_text", "text": part["text"]}
                for part in content
            ]
        if content or not message.get("tool_calls"):
            yield {"role": message["role"], "content": content}
        for call in message.get("tool_calls", []):
            yield {"type": "function_call", "call_id": call["id"], **call["function"]}


def incremental_input(options, messages, cursor):
    n = cursor.get("count", 0)
    if (0 < n < len(messages) and cursor.get("id")
            and cursor.get("digest") == prefix_digest(options, messages[:n])):
        return {"input": list(response_input(messages[n:])), "previous_response_id": cursor["id"]}
    return {"input": list(response_input(messages))}


class DashscopeProvider(ChatCompletionsProvider):
    def __init__(self, *, api_key: str, base_url: str | None = None) -> None:
        super().__init__(api_key=api_key, base_url=base_url or settings.dashscope_openai_base_url)

    async def complete(self, request: ProviderRequest, *, on_token=None) -> ProviderResponse:
        lookup = request.feature == web.FEATURE
        if not lookup and (not settings.dashscope_store_responses or request.continuation is None
                           or request.feature != "project_chat" or not request.messages):
            return await super().complete(request, on_token=on_token)

        limits = completion_options(request)
        options = dict(model=request.model, store=not lookup,
                       reasoning={"effort": (request.reasoning_effort or "medium") if request.thinking_mode else "none"},
                       max_output_tokens=limits.get("max_completion_tokens", request.max_tokens))
        if "temperature" in limits:
            options["temperature"] = limits["temperature"]
        if lookup:
            options["tools"] = [{"type": "web_search"}, {"type": "web_extractor"}]
        elif request.tools:
            options["tools"] = [{"type": "function", **tool["function"]} for tool in request.tools]
        if request.response_format:
            options["text"] = {"format": request.response_format}
        messages = ([{"role": "system", "content": request.system}, {"role": "user", "content": request.user}]
                    if lookup else request.messages)
        payload = incremental_input(options, messages, {} if lookup else request.continuation)
        mode = "incremental" if "previous_response_id" in payload else "full"
        try:
            try:
                stream = await self._client.responses.create(**options, **payload, stream=True, timeout=request.timeout_s)
            except APIStatusError as exc:
                # 只在服务端拒绝续接、尚未开始生成时退回完整输入。
                if "previous_response_id" not in payload or exc.status_code not in (400, 404, 410, 422):
                    raise
                mode = "fallback"
                stream = await self._client.responses.create(
                    **options, input=list(response_input(messages)), stream=True, timeout=request.timeout_s)
            pieces = []
            final = None
            async with stream:
                async for event in stream:
                    if event.type == "response.output_text.delta":
                        pieces.append(event.delta)
                        if on_token:
                            await on_token(event.delta)
                    elif event.type in ("response.completed", "response.incomplete"):
                        final = event.response
                    elif event.type in ("response.failed", "error"):
                        raise LLMUpstreamError("百炼响应失败", status_code=502)
        except APIConnectionError as exc:
            raise LLMTimeoutError(str(exc)) from exc
        except APIStatusError as exc:
            if exc.status_code >= 500 or exc.status_code == 429:
                raise LLMUpstreamError(str(exc), status_code=exc.status_code) from exc
            raise LLMAuthError(str(exc)) from exc

        if final is None:
            raise LLMUpstreamError("百炼响应流提前结束", status_code=502)
        content = final.output_text or "".join(pieces)
        assistant = {"role": "assistant", "content": content}
        if request.tools:
            calls = [{"id": item.call_id, "type": "function",
                      "function": {"name": item.name, "arguments": item.arguments}}
                     for item in final.output if item.type == "function_call"]
            if calls:
                assistant["tool_calls"] = calls
            if final.status != "completed":
                assistant["incomplete"] = True
        cursor = None
        web_usage = None
        if lookup:
            assistant, web_usage = web.qwen_result(final)
        elif final.status == "completed" and final.id:
            prefix = [*messages, assistant]
            cursor = {"id": final.id, "count": len(prefix), "digest": prefix_digest(options, prefix)}
        usage = final.usage
        details = getattr(usage, "input_tokens_details", None)
        return ProviderResponse(
            assistant=assistant if request.tools or lookup else None, web_usage=web_usage,
            content=content, provider_id=final.id, continuation=cursor,
            input_transport={"mode": mode, "logical_messages": len(messages),
                             "sent_messages": len(payload["input"]) if mode == "incremental" else len(messages)},
            tokens_in=getattr(usage, "input_tokens", 0) or 0,
            tokens_out=getattr(usage, "output_tokens", 0) or 0,
            cached_tokens=getattr(details, "cached_tokens", 0) or 0,
            cache_creation_input_tokens=getattr(details, "cache_creation_input_tokens", 0) or 0,
        )
