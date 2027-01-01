from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from jobcopilot_api.services import project_context as pc


async def run_step(db, key, kind, perform):
    assert kind == "history_summary"
    return await perform()


async def fit(history, context, adjustment=0, images=0):
    prompt = SimpleNamespace(system="教练", user_template="{{ context }}")
    run = SimpleNamespace(step=run_step)
    return await pc.fit_prompt(None, run, prompt, context, history, [], images, None, adjustment)


def test_usage_requires_matching_history_and_model():
    history = pc.History("摘要", ["原文", "新增"], [1, 2])
    usage = {"model": "a", "images": 0, "count": 1, "history": history.fingerprint(1),
             "estimated": 120, "actual": 100}
    assert history.adjustment(usage, "a") == -20
    assert history.adjustment(usage, "b") == 0
    assert history.adjustment({**usage, "images": 1}, "a") == 0
    history.items[0] = "新原文"
    assert history.adjustment(usage, "a") == 0


async def test_compact_at_ninety_percent(monkeypatch):
    assert pc.AUTO_COMPACT_TOKENS == 235929
    summarize = AsyncMock(return_value="旧消息摘要")
    monkeypatch.setattr(pc, "summarize", summarize)
    history = pc.History("", [[{"role": "user", "content": "旧" * pc.RECENT_TOKENS}],
                              [{"role": "assistant", "content": "新"}]], [3, 4])
    context = {"tools": [], "request": "继续"}
    _, basis = await fit(history, context)
    delta = pc.AUTO_COMPACT_TOKENS - basis["estimated"]
    await fit(history, context, delta - 1)
    summarize.assert_not_awaited()
    rendered, _ = await fit(history, context, delta)
    summarize.assert_awaited_once()
    assert history.ids == [4]
    assert history.items == [[{"role": "assistant", "content": "新"}]]
    rendered = pc.encode(rendered)
    assert "旧消息摘要" in rendered and "继续" in rendered


async def test_tools_and_images_count_toward_limit(monkeypatch):
    summarize = AsyncMock(return_value="检索摘要")
    monkeypatch.setattr(pc, "summarize", summarize)
    history = pc.History("", [], [])
    context = {"tools": [[{"role": "user", "content": "算" * (pc.AUTO_COMPACT_TOKENS - pc.IMAGE_RESERVE)}]]}
    await fit(history, context)
    summarize.assert_not_awaited()
    rendered, _ = await fit(history, context, images=1)
    assert "检索摘要" in pc.encode(rendered) and not context["tools"]
    assert not history.summary


async def test_current_request_is_never_truncated():
    assert pc.INPUT_LIMIT == 249036
    history = pc.History("", [], [])
    context = {"tools": [], "request": ""}
    _, basis = await fit(history, context)
    context["request"] = "问" * (pc.INPUT_LIMIT - basis["estimated"])
    await fit(history, context)
    context["request"] += "问"
    with pytest.raises(HTTPException) as exc:
        await fit(history, context)
    assert exc.value.status_code == 422


async def test_committed_turn_replays_tools_and_loads_only_suffix(monkeypatch):
    monkeypatch.setattr(pc, "_sessions", pc.OrderedDict())
    group = [{"role": "user", "content": "简历"},
             {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function",
              "function": {"name": "list_files", "arguments": "{}"}}]},
             {"role": "tool", "tool_call_id": "c", "content": '{"names": ["原文"]}'},
             {"role": "assistant", "content": "建议"}]
    row = {"id": 2, "transcript": {"model": "qwen3.8-flash", "messages": group, "continuation": {"id": "resp_1"}}}
    fetch = AsyncMock(side_effect=[[], [row], [], [], [], [row]])
    monkeypatch.setattr(pc, "rows", fetch)
    run = SimpleNamespace(owner=1, project_id=2, session_id=3, id=4)
    first = await pc.session_history(None, run)
    first.items.clear()
    second = await pc.session_history(None, run)
    assert fetch.await_args.kwargs["through"] == 2
    assert second.continuation == {"id": "resp_1"}
    (messages, start), _ = await fit(second, {"tools": [], "request": "改一下"})
    assert messages[:start] == group
    pc._sessions.clear()
    assert await pc.session_history(None, run) == second


def test_legacy_feedback_is_paired_and_private_fields_are_excluded():
    group = pc.legacy_history([
        {"role": "user", "content": "读笔记"},
        {"role": "assistant", "content": '{"list_files":{}}'},
        {"role": "user", "content": '{"tools":[{"tool":"list_files","request":{},"result":{"names":[]}}]}'},
        {"role": "assistant", "content": '{"reply":"没有笔记"}'},
    ], 2)
    assert [m["role"] for m in group] == ["user", "assistant", "tool", "assistant"]
    assert group[1]["tool_calls"][0]["id"] == group[2]["tool_call_id"]
    assert group[-1]["content"] == "没有笔记"
    group[1]["reasoning_content"] = "private"
    assert "private" not in pc.encode(pc.public_groups([group]))
