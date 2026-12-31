"""请求参数和冻结金额使用同一份输出上限。"""
from typing import Any

from jobcopilot_api.llm.client import ProviderRequest
from jobcopilot_api.llm.tiers import DEEPSEEK


def completion_options(request: ProviderRequest) -> dict[str, Any]:
    if request.model == DEEPSEEK:
        thinking = request.thinking_mode
        options: dict[str, Any] = {
            "extra_body": {"thinking": {"type": "enabled" if thinking else "disabled"}},
            "max_tokens": request.max_tokens,
        }
        if thinking:
            effort = request.reasoning_effort or "high"
            options["reasoning_effort"] = effort
            # 按官方思考模式默认总预算保留推理空间，同时允许调用方请求更长正文。
            limit = 131072 if effort == "max" else 65536
            options["max_tokens"] = min(393216, max(request.max_tokens, limit))
        elif request.temperature is not None:
            options["temperature"] = request.temperature
        return options
    return chat_completion_options(
        model=request.model, thinking_mode=request.thinking_mode,
        reasoning_effort=request.reasoning_effort, max_tokens=request.max_tokens,
        temperature=request.temperature,
    )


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
