from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
from openai import NotFoundError

from jobcopilot_api.llm.client import ProviderRequest
from jobcopilot_api.llm.providers.dashscope import DashscopeProvider
from jobcopilot_api.llm.tiers import QWEN
from jobcopilot_api.settings import settings


def stream(text, response_id):
    final = SimpleNamespace(id=response_id, output_text=text, status="completed",
                            usage=SimpleNamespace(input_tokens=42, output_tokens=8,
                                                  input_tokens_details=SimpleNamespace(cached_tokens=12)))
    result = MagicMock()
    result.__aiter__.return_value = [SimpleNamespace(type="response.output_text.delta", delta=text),
                                     SimpleNamespace(type="response.completed", response=final)]
    return result


async def test_tool_then_followup_then_changed_prefix_and_expired_id(monkeypatch):
    monkeypatch.setattr(settings, "dashscope_store_responses", True)
    expired = NotFoundError("expired", response=httpx.Response(404, request=httpx.Request("POST", "https://test")),
                            body=None)
    create = AsyncMock(side_effect=[stream("call", "r1"), stream("reply", "r2"), stream("answer", "r3"),
                                    stream("full", "r4"), expired, stream("fallback", "r5")])
    provider = object.__new__(DashscopeProvider)
    provider._client = SimpleNamespace(responses=SimpleNamespace(create=create))
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    request = ProviderRequest(model=QWEN, feature="project_chat", system="s", user="q", messages=messages,
                              response_format=None, thinking_mode=False, timeout_s=10, continuation={})
    token = AsyncMock()
    result = await provider.complete(request, on_token=token)
    token.assert_awaited_once_with("call")
    assert result.cached_tokens == 12 and result.tokens_in == 42
    for previous, text in [("r1", "tool result"), ("r2", "followup")]:
        messages = [*messages, {"role": "assistant", "content": result.content}, {"role": "user", "content": text}]
        request = replace(request, messages=messages, continuation=result.continuation)
        result = await provider.complete(request)
        assert result.input_transport == {"mode": "incremental", "logical_messages": len(messages), "sent_messages": 1}
        assert create.await_args.kwargs["previous_response_id"] == previous
        assert create.await_args.kwargs["input"] == messages[-1:]
    await provider.complete(replace(request, messages=[{"role": "system", "content": "new"}, *messages[1:]]))
    assert "previous_response_id" not in create.await_args.kwargs
    fallback = await provider.complete(request)
    assert fallback.input_transport["mode"] == "fallback"
    assert create.await_args_list[-2].kwargs["previous_response_id"] == "r2"
    assert "previous_response_id" not in create.await_args.kwargs
    assert create.await_args.kwargs["input"] == messages


def test_responses_multiple_calls_and_incremental_feedback():
    from jobcopilot_api.llm.providers.dashscope import incremental_input, prefix_digest, response_input

    calls = [{"type": "function", "id": i, "function": {"name": "list_files", "arguments": "{}"}}
             for i in ("a", "b")]
    prefix = [{"role": "assistant", "content": "", "tool_calls": calls}]
    results = [{"role": "tool", "tool_call_id": i, "content": "{}"} for i in ("a", "b")]
    full = list(response_input(prefix + results))
    assert [item["type"] for item in full] == ["function_call"] * 2 + ["function_call_output"] * 2
    assert [item["call_id"] for item in full] == ["a", "b", "a", "b"]
    cursor = {"count": 1, "id": "r", "digest": prefix_digest({}, prefix)}
    assert incremental_input({}, prefix + results, cursor) == {"input": full[2:], "previous_response_id": "r"}


def test_interleaved_chat_tool_arguments():
    from jobcopilot_api.llm.providers.chat_completions import AssistantStream
    from jobcopilot_api.llm.tiers import DEEPSEEK

    stream = AssistantStream()
    for index in (0, 1, 1, 0):
        start = index not in stream.calls
        fragment = SimpleNamespace(index=index, id=str(index) if start else None,
                                   function=SimpleNamespace(name="list_files" if start else None,
                                                            arguments="{" if start else "}"))
        stream.add(SimpleNamespace(tool_calls=[fragment], reasoning_content="x"))
    stream.finish = "tool_calls"
    message = stream.message("", DEEPSEEK)
    assert message["reasoning_content"] == "xxxx"
    assert [call["function"]["arguments"] for call in message["tool_calls"]] == ["{}", "{}"]
    assert [call["id"] for call in message["tool_calls"]] == ["0", "1"]
