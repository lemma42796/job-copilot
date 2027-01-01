"""复用固定延迟和并发设置的本地假上游。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from jobcopilot_api.llm.client import (
    OnTokenCallback,
    Provider,
    ProviderRequest,
    ProviderResponse,
)
from jobcopilot_api.settings import settings

_GENERIC_CONTENT = json.dumps({"reply": "stub 教练回复"}, ensure_ascii=False)
_LOADTEST_PREFIX = "[project-chat-loadtest]"
_LOADTEST_FILE = "loadtest-queue.md"
_LOADTEST_KEYWORD = "queue-fixture-token"

_slot: asyncio.Semaphore | None = None


def _upstream_slot() -> asyncio.Semaphore:
    """进程级信号量模拟上游固定并发上限 U;超限排队,不报错。"""
    global _slot
    if _slot is None:
        _slot = asyncio.Semaphore(settings.stub_max_concurrency)
    return _slot


async def stub_upstream_call() -> None:
    """占用一个上游并发位并模拟固定延迟。embedding 链路复用。"""
    async with _upstream_slot():
        await asyncio.sleep(settings.stub_latency_s)


def _tokens(*texts: str) -> int:
    return max(1, sum(len(t) for t in texts) // 4)


def _project_reply(request: ProviderRequest) -> str:
    if "你负责压缩面试教练" in request.system:
        return json.dumps({"summary": "stub 会话摘要"}, ensure_ascii=False)
    return _GENERIC_CONTENT


def _loadtest_decision(request: ProviderRequest) -> dict[str, Any] | None:
    if (settings.env != "test" or not settings.stub_project_chat_loadtest
            or request.feature != "project_chat"
            or not request.system.startswith("你是一对一面试教练。")):
        return None
    context, _ = json.JSONDecoder().raw_decode(request.user.lstrip())
    if not context["request"].startswith(_LOADTEST_PREFIX):
        return None
    if context["request"].startswith(f"{_LOADTEST_PREFIX} [direct] "):
        return {"reply": "队列暂存待处理的任务，Worker 按可用并发取出并执行。"}
    observations = []
    if request.messages and request.messages[-1]["role"] == "tool":
        call = request.messages[-2]["tool_calls"][0]
        observations = [[{"tool": call["function"]["name"], "result": json.loads(request.messages[-1]["content"])}]]
    if not observations:
        return {"list_files": {"name_contains": _LOADTEST_FILE}}
    last = observations[-1][0]
    result = last["result"]
    if last["tool"] == "list_files" and _LOADTEST_FILE in result.get("names", []):
        return {"read_section": [{"name": _LOADTEST_FILE, "heading": "队列"}]}
    if last["tool"] == "read_section" and _LOADTEST_KEYWORD in result.get("text", ""):
        return {"search_notes": {"name": _LOADTEST_FILE, "groups": [[_LOADTEST_KEYWORD]]}}
    if last["tool"] == "search_notes" and isinstance(result, dict) and any(
        match["name"] == _LOADTEST_FILE and match["keyword"] == _LOADTEST_KEYWORD
        for match in result["matches"]
    ):
        return {"reply": "已核对队列笔记。消息进入队列后由 Worker 消费，执行进度通过 SSE 返回。"}
    return {}  # 工具未找到夹具，Agent 会将本轮标为失败。


async def _native_response(request, on_token):
    decision = _loadtest_decision(request)
    if decision is None:
        decision = {"reply": "stub 教练回复"}
    content = decision.get("reply", "")
    message = {"role": "assistant", "content": content}
    for name in ("list_files", "read_section", "search_notes"):
        if name in decision:
            args = decision[name]
            if isinstance(args, list):
                args = args[0]
            message["tool_calls"] = [{"id": f"stub_{len(request.messages or [])}", "type": "function",
                                      "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]
    if content and on_token:
        await on_token(content[:4])
        await asyncio.sleep(0.2)
        await on_token(content[4:])
    return ProviderResponse(content=content, assistant=message,
                            tokens_in=_tokens(json.dumps([request.messages, request.tools], ensure_ascii=False)),
                            tokens_out=_tokens(json.dumps(message, ensure_ascii=False)), cached_tokens=0)


class StubProvider(Provider):
    """可无限响应的压测假上游。挂到 BaseLLMClient 后,闸门 / 记账 /
    缓存 / 重试等真实链路全部照常工作,只有上游调用被替换。"""

    async def complete(
        self,
        request: ProviderRequest,
        *,
        on_token: OnTokenCallback | None = None,
    ) -> ProviderResponse:
        if request.tools:
            async with _upstream_slot():
                await asyncio.sleep(settings.stub_latency_s)
                return await _native_response(request, on_token)
        if on_token is None:
            await stub_upstream_call()
            content = _project_reply(request)
        else:
            async with _upstream_slot():
                await asyncio.sleep(settings.stub_latency_s)
                content = _project_reply(request)
                await on_token(content)
        return ProviderResponse(
            content=content,
            tokens_in=_tokens(request.system, request.user),
            tokens_out=_tokens(content),
            cached_tokens=0,
            cache_creation_input_tokens=0,
        )
