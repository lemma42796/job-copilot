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
    if "你为项目对话识别" not in request.system and "你是一对一模拟面试的面试官" not in request.system:
        return _GENERIC_CONTENT

    context, _ = json.JSONDecoder().raw_decode(request.user.lstrip())
    if "in_interview" in context:
        message = context["message"].strip()
        if context["in_interview"]:
            action = "finish" if message.startswith(("结束", "退出")) else "answer"
        else:
            action = "start" if message.startswith(("开始模拟", "模拟面试")) else "chat"
        return json.dumps({"action": action})
    if context["action"] == "finish":
        answer = next((item["content"] for item in reversed(context["history"])
                       if item.get("interview_action") == "answer" and item["role"] == "user"), None)
        if answer:
            return json.dumps({"criteria": [{"criterion": "作答", "score": 3, "quote": answer[:100],
                                             "reason": "stub 评分"}], "review": "再练习一次"}, ensure_ascii=False)
    return json.dumps({"question": "请用自己的话解释这个项目。"}, ensure_ascii=False)


def _loadtest_decision(request: ProviderRequest) -> dict[str, Any] | None:
    if (settings.env != "test" or not settings.stub_project_chat_loadtest
            or request.feature != "project_coach"
            or not request.system.startswith("你是一对一面试教练。")):
        return None
    context, _ = json.JSONDecoder().raw_decode(request.user.lstrip())
    if not context["request"].startswith(_LOADTEST_PREFIX):
        return None
    observations = context["tools"]
    summary = {"reasoning_summary": "我会先列出项目文件，再核对笔记原文和关键词。"}
    if not observations:
        return {**summary, "list_files": {"name_contains": _LOADTEST_FILE}}
    last = observations[-1][0]
    result = last["result"]
    if last["tool"] == "list_files" and _LOADTEST_FILE in result.get("names", []):
        return {**summary, "read_section": [{"name": _LOADTEST_FILE, "heading": "队列"}]}
    if last["tool"] == "read_section" and _LOADTEST_KEYWORD in result.get("text", ""):
        return {**summary, "search_notes": {"name": _LOADTEST_FILE, "groups": [[_LOADTEST_KEYWORD]]}}
    if last["tool"] == "search_notes" and isinstance(result, list) and any(
        match["name"] == _LOADTEST_FILE and any(hit["keyword"] == _LOADTEST_KEYWORD for hit in match["hits"])
        for match in result
    ):
        return {**summary, "reply": "已核对队列笔记。消息进入队列后由 Worker 消费，执行进度通过 SSE 返回。"}
    return summary  # 工具未找到夹具，Agent 会将本轮标为失败。


async def _stream_loadtest_decision(decision: dict[str, Any], on_token: OnTokenCallback) -> str:
    content = json.dumps(decision, ensure_ascii=False)
    breaks = []
    for key in ("reasoning_summary", "reply"):
        if key in decision:
            start = content.index(decision[key])
            breaks.extend((start + 4, start + len(decision[key])))
    start = 0
    for end in (*breaks, len(content)):
        if start:
            await asyncio.sleep(0.2)
        await on_token(content[start:end])
        start = end
    return content


class StubProvider(Provider):
    """可无限响应的压测假上游。挂到 BaseLLMClient 后,闸门 / 记账 /
    缓存 / 重试等真实链路全部照常工作,只有上游调用被替换。"""

    async def complete(
        self,
        request: ProviderRequest,
        *,
        on_token: OnTokenCallback | None = None,
    ) -> ProviderResponse:
        if on_token is None:
            await stub_upstream_call()
            content = _project_reply(request)
        else:
            async with _upstream_slot():
                await asyncio.sleep(settings.stub_latency_s)
                decision = _loadtest_decision(request)
                if decision is not None:
                    content = await _stream_loadtest_decision(decision, on_token)
                else:
                    content = _project_reply(request)
                    if request.feature == "project_coach" and request.response_format is not None:
                        content = json.dumps({"reasoning_summary": "我会先结合项目资料确认问题重点。",
                                              **json.loads(content)}, ensure_ascii=False)
                        for start in range(0, len(content), 4):
                            if start:
                                await asyncio.sleep(0.05)
                            await on_token(content[start:start + 4])
                    else:
                        await on_token(content)
        return ProviderResponse(
            content=content,
            tokens_in=_tokens(request.system, request.user),
            tokens_out=_tokens(content),
            cached_tokens=0,
            cache_creation_input_tokens=0,
        )
