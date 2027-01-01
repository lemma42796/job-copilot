from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from jobcopilot_api.infra.llm import ModelRouter
from jobcopilot_api.llm.client import BaseLLMClient
from jobcopilot_api.llm.pricing import deepseek_quote
from jobcopilot_api.llm.errors import LLMAuthError
from jobcopilot_api.llm.providers import chat_completions
from jobcopilot_api.llm.providers.dummy import DummyProvider
from jobcopilot_api.llm.providers.options import completion_options
from jobcopilot_api.llm.tiers import DEEPSEEK, QWEN, Tier
from jobcopilot_api.services.project_context import Summary
from jobcopilot_api.services.project_sessions import TurnInput, available_models
from jobcopilot_api.settings import settings


def test_model_catalog(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "dashscope")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    assert available_models() == [QWEN]
    monkeypatch.setattr(settings, "deepseek_api_key", "test")
    assert available_models() == [QWEN, DEEPSEEK]
    assert TurnInput(turn_id=uuid4(), content="旧客户端").model == QWEN


@pytest.mark.parametrize("model,effort", [(QWEN, "max"), (DEEPSEEK, "medium"), ("unknown", "low")])
def test_invalid_model_selection(model, effort):
    with pytest.raises(ValidationError):
        TurnInput(turn_id=uuid4(), content="test", model=model, reasoning_effort=effort)


@pytest.mark.parametrize("effort", ["none", "low", "high", "max"])
async def test_deepseek_round_trip_and_repair(effort, monkeypatch):
    quotes = iter(deepseek_quote(datetime.fromisoformat(at)) for at in (
        "2027-01-04T11:59:59+08:00", "2027-01-04T12:00:00+08:00",
    ))
    monkeypatch.setattr("jobcopilot_api.llm.client.deepseek_quote", lambda: next(quotes))
    payload = TurnInput(turn_id=uuid4(), content="继续", model=DEEPSEEK, reasoning_effort=effort)
    restored = TurnInput.model_validate_json(payload.model_dump_json())
    qwen, deepseek = DummyProvider(), DummyProvider()
    deepseek.queue(content="bad", tokens_in=1000, cached_tokens=500, tokens_out=100)
    deepseek.queue(content='{"summary":"继续"}', tokens_in=1000, cached_tokens=500, tokens_out=100)
    client = BaseLLMClient(provider=ModelRouter({QWEN: qwen, DEEPSEEK: deepseek}))
    result = await client.complete(feature="project_chat", tier=Tier.STANDARD, model=restored.model,
        user=restored.content, reasoning_effort=restored.reasoning_effort, response_schema=Summary)
    assert result.model == DEEPSEEK and result.cost_cny == Decimal("0.00182") + Decimal("0.00091")
    assert not qwen.calls and len(deepseek.calls) == 2
    for request in deepseek.calls:
        options = completion_options(request)
        mode = "disabled" if effort == "none" else "enabled"
        assert options["extra_body"] == {"thinking": {"type": mode}}
        assert options.get("reasoning_effort") == (None if effort == "none" else effort)
        assert "max_completion_tokens" not in options


async def test_missing_model_does_not_fall_back():
    qwen = DummyProvider()
    client = BaseLLMClient(provider=ModelRouter({QWEN: qwen}))
    with pytest.raises(LLMAuthError):
        await client.complete(feature="project_chat", tier=Tier.STANDARD, model=DEEPSEEK, user="test")
    assert not qwen.calls


async def test_stream_usage_and_visible_content(monkeypatch):
    class Stream:
        close = AsyncMock()

        async def __aiter__(self):
            for content in (None, "回复"):
                delta = SimpleNamespace(reasoning_content="hidden", content=content)
                yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)
            usage = SimpleNamespace(prompt_tokens=100, completion_tokens=30, prompt_cache_hit_tokens=80)
            yield SimpleNamespace(choices=[], usage=usage)

    stream = Stream()
    create = AsyncMock(return_value=stream)
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(chat_completions, "build_async_openai_client", lambda **kw: sdk)
    provider = chat_completions.ChatCompletionsProvider(api_key="test", base_url="https://example.invalid")
    callback = AsyncMock()
    result = await BaseLLMClient(provider=provider).complete(
        feature="project_chat", tier=Tier.STANDARD, model=DEEPSEEK, user="test", on_token=callback)
    stream.close.assert_awaited_once()
    callback.assert_awaited_once_with("回复")
    assert create.await_args.kwargs["reasoning_effort"] == "high"
    assert (result.content, result.cached_tokens, result.tokens_out) == ("回复", 80, 30)


@pytest.mark.parametrize("instant,period", [
    ("2027-01-04T00:59:59Z", "off_peak"),
    ("2027-01-04T01:00:00Z", "peak"),
    ("2027-01-04T12:00:00+08:00", "off_peak"),
    ("2027-01-04T14:00:00+08:00", "peak"),
    ("2027-01-04T18:00:00+08:00", "off_peak"),
    ("2027-01-01T10:00:00+08:00", "off_peak"),
    ("2027-05-08T10:00:00+08:00", "off_peak"),
    ("2026-10-05T15:00:00+08:00", "off_peak"),
])
def test_deepseek_beijing_period(instant, period):
    assert deepseek_quote(datetime.fromisoformat(instant)).period == period
