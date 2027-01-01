import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from jobcopilot_api.services import project_agent as agent
from jobcopilot_api.services.project_context import History
from jobcopilot_api.services.project_edits import apply_edits
from jobcopilot_api.services.project_sessions import TurnInput
from jobcopilot_api.services.project_tools import Edit


@pytest.mark.parametrize("hint", [None, "plan", "resume", "start", "answer", "finish"])
async def test_empty_project_can_reply_without_routing_or_files(monkeypatch, hint):
    state = {"name": "面试", "revision": 1, "targets": [], "resume_id": None}
    monkeypatch.setattr(agent, "rows", AsyncMock(side_effect=[[state], [], []]))
    monkeypatch.setattr(agent, "session_history", AsyncMock(return_value=History("", [], [])))
    monkeypatch.setattr(agent, "saved_turn", AsyncMock(return_value=[{"content": "直接回答"}]))
    run = SimpleNamespace(id=5, steps={}, session_id=2, project_id=3, owner=4, token=uuid4(),
                          ready=AsyncMock(),
                          generate=AsyncMock(return_value={"role": "assistant", "content": "直接回答"}))
    prompt = SimpleNamespace(id=1, system="test", user_template="{{ context }}")
    db = AsyncMock()
    result = await agent.respond(db, run, "安排七天复习，只在对话里回答", prompt, hint=hint)
    assert result[-1]["content"] == "直接回答"
    run.generate.assert_awaited_once()
    context = json.loads(run.generate.await_args.kwargs["user"])
    assert "tools" not in context
    assert [m["role"] for m in run.generate.await_args.kwargs["messages"]] == ["system", "user"]
    assert context["memory_guide"] == agent.PROJECT_GUIDE
    assert not {"memory", "files", "sources", "jobs"}.intersection(context)
    assert db.execute.await_count == 3  # 问答及模型会话记录


def test_free_form_memory_keeps_user_files_read_only():
    edits = [Edit(name="学习计划.md", before="", after="复习 Redis"),
             Edit(name="学习进度.md", before="第一天", after="第二天")]
    versions = {"学习进度.md": 1}
    originals = {"学习进度.md": "第一天"}
    assert apply_edits(edits, versions, originals, set(versions)) == {
        "学习计划.md": "复习 Redis", "学习进度.md": "第二天"}
    with pytest.raises(ValueError, match="只读"):
        apply_edits(edits, versions, originals, set())


def test_legacy_interview_can_include_images():
    image = "data:image/png;base64,iVBORw0KGgo="
    turn = TurnInput(turn_id=uuid4(), interview_id=uuid4(), mode="answer", images=[image])
    assert turn.images == [image]

@pytest.mark.parametrize("guide", ["# 项目文档使用规则\n旧版流程", "# 项目记忆管理\n按科目整理"])
async def test_project_guide_and_new_memory(monkeypatch, guide):
    state = {"name": "面试", "revision": 1, "targets": [], "resume_id": None}
    documents = [{"name": "AGENTS.md", "version": 1, "agent_writable": True, "guide": guide}]
    monkeypatch.setattr(agent, "rows", AsyncMock(side_effect=[[state], documents, []]))
    monkeypatch.setattr(agent, "session_history", AsyncMock(return_value=History("", [], [])))
    monkeypatch.setattr(agent, "saved_turn", AsyncMock(return_value=[]))
    monkeypatch.setattr("jobcopilot_api.services.project_edits.rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent.project_search, "check_owner", AsyncMock())
    call = {"id": "write1", "type": "function", "function": {"name": "edits", "arguments": json.dumps({
        "name": "Redis学习计划.md", "before": "", "after": "第一天复习数据结构"})}}

    async def step(db, key, kind, perform, **kwargs):
        if key not in run.steps:
            run.steps[key] = await perform()
        return run.steps[key]

    run = SimpleNamespace(id=5, steps={}, session_id=2, project_id=3, owner=4, token=uuid4(),
                          ready=AsyncMock(), preview=MagicMock(), step=step,
                          generate=AsyncMock(side_effect=[
                              {"role": "assistant", "content": "", "tool_calls": [call, {**call, "id": "write2"}]},
                              {"role": "assistant", "content": "已保存"}]))
    db = AsyncMock()
    prompt = SimpleNamespace(id=1, system="test", user_template="{{ context }}")
    await agent.respond(db, run, "制定 Redis 学习计划", prompt)
    context = json.loads(run.generate.await_args.kwargs["user"])
    feedback = run.generate.await_args.kwargs["messages"][-2:]
    assert [item["tool_call_id"] for item in feedback] == ["write1", "write2"]
    assert all(item["role"] == "tool" and json.loads(item["content"])["staged"] for item in feedback)
    assert db.scalar.await_count == 2
    assert context["memory_guide"] == (agent.PROJECT_GUIDE if "旧版流程" in guide else guide)
    assert db.scalar.await_args.args[1] == {"p": 3, "name": "Redis学习计划.md", "content": "第一天复习数据结构"}


def test_registered_tool_boundaries():
    from pydantic import ValidationError

    tools = agent.registry(None, 1, 2, None, AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
    assert set(tools) == {"read_section", "list_files", "search_notes",
                          "rag_search", "web_search", "edits", "save_jobs"}
    for name, tool in tools.items():
        definition = tool.definition(name)["function"]
        assert definition["description"]
        assert definition["parameters"]["additionalProperties"] is False
    with pytest.raises(ValidationError):
        tools["search_notes"].args.model_validate({"groups": [["原文"]], "headng": "章节"})


async def test_turn_budget_includes_previous_calls():
    from decimal import Decimal

    from fastapi import HTTPException

    from jobcopilot_api.services.model_billing import check_turn_budget, turn_budget

    token = turn_budget.set(("previous_trace", Decimal("1")))
    try:
        call = SimpleNamespace(user_id=1)
        db = AsyncMock()
        db.scalar.return_value = Decimal("0.9")
        await check_turn_budget(db, call, Decimal("0.1"))
        assert call.trace_id == "previous_trace"
        with pytest.raises(HTTPException, match="预算"):
            await check_turn_budget(db, call, Decimal("0.11"))
    finally:
        turn_budget.reset(token)
