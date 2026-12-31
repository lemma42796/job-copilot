"""LLM tier definitions (ADR-0003 / ADR-0004 D1).

`Tier` is the abstract knob agents pass; the concrete (model, thinking_mode,
default timeout) tuple lives here so swapping providers later only touches
this file.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Literal


ChatModel = Literal["qwen3.8-flash", "deepseek-flash"]
ReasoningEffort = Literal["none", "low", "medium", "xhigh", "high", "max"]
QWEN: ChatModel = "qwen3.8-flash"
DEEPSEEK: ChatModel = "deepseek-flash"
EFFORTS: dict[ChatModel, tuple[ReasoningEffort, ...]] = {
    QWEN: ("none", "low", "medium", "xhigh"),
    DEEPSEEK: ("none", "low", "high", "max"),
}


class Tier(StrEnum):
    CHEAP = "cheap"
    STANDARD = "standard"
    PREMIUM = "premium"


@dataclass(frozen=True)
class TierConfig:
    model: ChatModel
    thinking_mode: bool
    default_timeout_s: float
    default_max_tokens: int
    reasoning_effort: ReasoningEffort | None = None


_TIER_TABLE: dict[Tier, TierConfig] = {
    # ADR-0003 §22 + ADR-0004 D1 / D3.
    # default_max_tokens: 简历解析单次输出可达 4-6K tokens(JSON + 多段经历);
    # DashScope 默认 4096 不够,8192 给余量。PREMIUM 给 16384 留给定制简历 / 长文。
    Tier.CHEAP: TierConfig(
        model=QWEN,
        thinking_mode=True,
        default_timeout_s=60.0,
        default_max_tokens=8192,
        reasoning_effort="medium",
    ),
    Tier.STANDARD: TierConfig(
        model=QWEN,
        thinking_mode=True,
        default_timeout_s=60.0,
        default_max_tokens=8192,
        reasoning_effort="medium",
    ),
    # PREMIUM 与 CHEAP/STANDARD 同模型,差异仅在 thinking / timeout / max_tokens。
    # 评委与被评 agent 因此不再是不同模型,自评偏高风险见 evals/judge.py 说明。
    Tier.PREMIUM: TierConfig(
        model=QWEN,
        thinking_mode=True,
        default_timeout_s=60.0,
        default_max_tokens=16384,
        reasoning_effort="medium",
    ),
}


def tier_to_model(tier: Tier) -> TierConfig:
    """Resolve a tier into its concrete config."""
    return _TIER_TABLE[tier]


def generation_config(tier: Tier, model: ChatModel | None, effort: ReasoningEffort | None) -> TierConfig:
    cfg = tier_to_model(tier)
    if model == DEEPSEEK:
        cfg = replace(cfg, model=model, default_timeout_s=180.0, reasoning_effort="high")
    elif model is not None and model != cfg.model:
        raise ValueError("不支持的模型")
    if effort is None:
        return cfg
    if effort not in EFFORTS[cfg.model]:
        raise ValueError("该模型不支持此推理强度")
    return replace(cfg, thinking_mode=effort != "none", reasoning_effort=None if effort == "none" else effort)
