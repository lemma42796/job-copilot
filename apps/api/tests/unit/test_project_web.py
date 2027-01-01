from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from jobcopilot_api.llm import web
from jobcopilot_api.llm.client import ProviderRequest
from jobcopilot_api.llm.pricing import web_cost
from jobcopilot_api.llm.providers.chat_completions import ChatCompletionsProvider
from jobcopilot_api.llm.providers.dashscope import DashscopeProvider
from jobcopilot_api.llm.tiers import DEEPSEEK, QWEN
from jobcopilot_api.services import project_turn
from jobcopilot_api.settings import settings


def request(model):
    return ProviderRequest(model=model, system="public", user="Redis release", feature=web.FEATURE,
                           response_format=None, thinking_mode=False, timeout_s=30)


async def test_qwen_web_has_no_stored_history_and_uses_reported_count(monkeypatch):
    monkeypatch.setattr(settings, "dashscope_store_responses", False)
    final = SimpleNamespace(id="r", status="completed", output_text="answer",
                            output=[{"type": "web_search_call", "status": "completed",
                                     "action": {"sources": [{"url": "https://redis.io/"}]}},
                                    {"type": "web_extractor_call", "status": "completed",
                                     "urls": ["https://redis.io/docs/"]}],
                            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
                            tool_usage={"web_search": {"num_requests": 2}})
    stream = MagicMock()
    stream.__aiter__.return_value = [SimpleNamespace(type="response.completed", response=final)]
    create = AsyncMock(return_value=stream)
    provider = object.__new__(DashscopeProvider)
    provider._client = SimpleNamespace(responses=SimpleNamespace(create=create))
    result = await provider.complete(request(QWEN))
    kwargs = create.await_args.kwargs
    assert kwargs["store"] is False and "previous_response_id" not in kwargs
    assert kwargs["tools"] == [{"type": "web_search"}, {"type": "web_extractor"}]
    assert result.continuation is None and len(result.assistant["sources"]) == 2
    assert {s["url"]: s["kind"] for s in result.assistant["sources"]} == {
        "https://redis.io/": "search", "https://redis.io/docs/": "read"}
    assert result.web_usage == {"search": 2, "read": 1}
    assert web_cost(QWEN, 2, 1) == Decimal("0.008")
    final.tool_usage = {}
    assert web.qwen_result(final)[1]["search"] is None


async def test_deepseek_web_only_exports_sources_and_text():
    msg = SimpleNamespace(content="answer", server_tool_calls=[{"reasoning_content": "private",
                          "calls": [{"status": "completed", "signature": "secret",
                                     "page": {"url": "https://redis.io/", "title": "Redis"}}]}])
    create = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5)))
    provider = object.__new__(ChatCompletionsProvider)
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    result = await provider.complete(request(DEEPSEEK))
    assert create.await_args.kwargs["tools"] == [{"type": "deepseek_web_search"}, {"type": "deepseek_read_url"}]
    assert result.assistant == {"sources": [{"url": "https://redis.io/", "title": "Redis", "kind": "read"}], "incomplete": False}
    assert result.content == "answer" and web_cost(DEEPSEEK, 1, 1) == 0


async def test_web_rejects_sensitive_queries_and_unverified_answers(monkeypatch):
    complete = AsyncMock(return_value=SimpleNamespace(content="answer", assistant={"sources": []}))
    monkeypatch.setattr(project_turn, "get_llm_client", lambda: SimpleNamespace(complete=complete))
    monkeypatch.setattr(project_turn, "assert_can_spend", AsyncMock())
    run = SimpleNamespace(web_prompt=SimpleNamespace(id=3, system="public", user_template="{{ query }}"),
                          owner=1, project_id=2, token=SimpleNamespace(hex="trace"), chat_model=DEEPSEEK)
    for query in ("a@example.org", "http://127.0.0.1/", "https://example.org/?token=abc"):
        assert "error" in await project_turn.TurnRun.search_web(run, query)
    complete.assert_not_awaited()
    assert "error" in await project_turn.TurnRun.search_web(run, "Redis release")
    kwargs = complete.await_args.kwargs
    assert kwargs["cache_response"] is False and kwargs["user"] == "Redis release"
    assert "messages" not in kwargs and "continuation" not in kwargs
    url = "https://redis.io/"
    complete.return_value.assistant = {"sources": [{"url": url, "kind": "search"}]}
    result = await project_turn.TurnRun.search_web(run, url)
    assert result["unverified_urls"] == [url]
