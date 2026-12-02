"""复用固定延迟和并发设置的本地假上游。"""

from __future__ import annotations

import asyncio
import json

from jobcopilot_api.llm.client import (
    OnTokenCallback,
    Provider,
    ProviderRequest,
    ProviderResponse,
)
from jobcopilot_api.settings import settings

_GENERIC_CONTENT = json.dumps({"reply": "stub 教练回复"}, ensure_ascii=False)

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


class StubProvider(Provider):
    """可无限响应的压测假上游。挂到 BaseLLMClient 后,闸门 / 记账 /
    缓存 / 重试等真实链路全部照常工作,只有上游调用被替换。"""

    async def complete(
        self,
        request: ProviderRequest,
        *,
        on_token: OnTokenCallback | None = None,
    ) -> ProviderResponse:
        await stub_upstream_call()
        content = _project_reply(request)
        if on_token is not None:
            await on_token(content)
        return ProviderResponse(
            content=content,
            tokens_in=_tokens(request.system, request.user),
            tokens_out=_tokens(content),
            cached_tokens=0,
            cache_creation_input_tokens=0,
        )
