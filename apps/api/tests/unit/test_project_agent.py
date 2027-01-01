import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from jobcopilot_api.llm.tiers import QWEN
from jobcopilot_api.services import project_agent as agent
from jobcopilot_api.services.project_context import History
from jobcopilot_api.services.project_edits import apply_edits
from jobcopilot_api.services.project_sessions import TurnInput
from jobcopilot_api.services.project_tools import Edit


@pytest.mark.parametrize("hint", [None, "plan"])
async def test_empty_project_can_reply_without_routing_or_files(monkeypatch, hint):
    state = {"name": "面试", "revision": 1, "targets": [], "resume_id": None}
    monkeypatch.setattr(agent, "rows", AsyncMock(side_effect=[[state], [], []]))
    monkeypatch.setattr(agent, "session_history", AsyncMock(return_value=History("", [], [])))
    monkeypatch.setattr(agent, "saved_turn", AsyncMock(return_value=[{"content": "直接回答"}]))
    run = SimpleNamespace(id=5, chat_model=QWEN, steps={}, session_id=2, project_id=3, owner=4, token=uuid4(),
                          ready=AsyncMock(),
                          generate=AsyncMock(return_value={"role": "assistant", "content": "直接回答"}))
    prompt = SimpleNamespace(id=1, system="test", user_template="{{ context }}")
    db = AsyncMock()
    result = await agent.respond(db, run, "安排七天复习，只在对话里回答", prompt, hint=hint)
    assert result[-1]["content"] == "直接回答"
    run.generate.assert_awaited_once()
    context = json.loads(run.generate.await_args.kwargs["user"])
    assert context.get("request_hint") == hint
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
    monkeypatch.setattr(agent, "rows", AsyncMock(side_effect=[[state], documents, [], [], []]))
    monkeypatch.setattr(agent, "session_history", AsyncMock(return_value=History("", [], [])))
    monkeypatch.setattr(agent, "saved_turn", AsyncMock(return_value=[]))
    monkeypatch.setattr("jobcopilot_api.services.project_edits.rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent.project_search, "check_owner", AsyncMock(return_value=1))
    call = {"id": "write1", "type": "function", "function": {"name": "edits", "arguments": json.dumps({
        "name": "Redis学习计划.md", "before": "", "after": "第一天复习数据结构"})}}

    async def step(db, key, kind, perform, **kwargs):
        if key not in run.steps:
            run.steps[key] = await perform()
        return run.steps[key]

    run = SimpleNamespace(id=5, chat_model=QWEN, steps={}, session_id=2, project_id=3, owner=4, token=uuid4(),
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


async def test_resume_ordered_edits_with_staged_reads(monkeypatch):
    state = {"name": "项目", "targets": [], "resume_id": None}
    doc = {"name": "a.md", "content": "A", "agent_writable": True}

    async def rows(db, sql, **kwargs):
        if "FROM project_turn_runs" in sql:
            return []
        return [doc] if "project_documents" in sql else [state]

    monkeypatch.setattr(agent, "rows", rows)
    monkeypatch.setattr(agent, "session_history", AsyncMock(return_value=History("", [], [])))
    monkeypatch.setattr(agent, "saved_turn", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent.project_search, "check_owner", AsyncMock(return_value=1))
    commit = AsyncMock()
    monkeypatch.setattr(agent, "commit_edits", commit)

    def call(i, name, **kwargs):
        return {"id": str(i), "type": "function", "function": {"name": name,
                "arguments": json.dumps({"name": "a.md", **kwargs})}}

    calls = []
    for i, (before, after) in enumerate(["AB", "BA", "AB"]):
        calls.extend([call(2 * i, "edits", before=before, after=after),
                      call(2 * i + 1, "read_section", view="staged")])
    calls.append(call(6, "read_section"))
    decision = {"role": "assistant", "content": "", "tool_calls": calls}

    async def step(db, key, kind, perform, **kwargs):
        if key not in run.steps:
            run.steps[key] = await perform()
        return run.steps[key]

    run = SimpleNamespace(id=5, chat_model=QWEN, steps={}, session_id=2, project_id=3, owner=4, token=uuid4(),
                          ready=AsyncMock(), preview=MagicMock(), step=step,
                          generate=AsyncMock(side_effect=[decision, HTTPException(502),
                                                          decision, {"role": "assistant", "content": "已保存"}]))
    prompt = SimpleNamespace(id=1, system="test", user_template="{{ context }}")
    with pytest.raises(HTTPException):
        await agent.respond(AsyncMock(), run, "修改", prompt)
    commit.assert_not_awaited()
    await agent.respond(AsyncMock(), run, "修改", prompt)
    commit.assert_awaited_once()
    edits = commit.await_args.args[-1]
    assert [e.after for e in edits] == ["B", "A", "B"]
    assert apply_edits(edits, ["a.md"], {"a.md": "A"}, {"a.md"}) == {"a.md": "B"}
    messages = run.generate.await_args.kwargs["messages"]
    assert [json.loads(m["content"])["text"] for m in messages
            if m.get("tool_call_id") in {"1", "3", "5", "6"}] == ["B", "A", "B", "A"]


async def test_web_replay_no_double_charge(monkeypatch):
    from jobcopilot_api.services.project_tools import WebSearch

    monkeypatch.setattr(agent.project_search, "check_owner", AsyncMock(return_value=1))

    async def step(db, key, kind, perform, **kwargs):
        if key not in run.steps:
            run.steps[key] = await perform()
        return run.steps[key]

    run = SimpleNamespace(steps={}, project_id=3, owner=4, preview=MagicMock(), step=step)
    perform = AsyncMock(return_value={"answer": "A", "sources": [{"url": "https://example.org"}]})
    req = WebSearch(query=" Redis ")
    call = {"id": "1", "function": {"name": "web_search"}}
    executor = agent.ToolCalls(AsyncMock(), run)
    for i in (0, 1):
        await executor.execute(i, 0, call, req, perform, None, "web_search")
    perform.assert_awaited_once()
    del run.steps["tool:0:0"]
    executor = agent.ToolCalls(AsyncMock(), run)
    for i in (0, 2):
        _, result = await executor.execute(i, 0, call, req, perform, None, "web_search")
        assert result["code"] in {"settlement_unknown", "blocked"}
    perform.assert_awaited_once()


async def test_job_slots_include_reuse_pending_and_attached(monkeypatch):
    from jobcopilot_api.services import project_jobs as jobs

    db = AsyncMock()
    db.scalar.return_value = [{"jd_id": i} for i in range(49)]
    pending = jobs.JobDescription(title="待关联", raw_text="A")
    attached = jobs.JobDescription(title="已关联", raw_text="B")

    async def match(db, owner, job, ids):
        return {"id": 50 if job == pending else 1} if job in (pending, attached) else None

    monkeypatch.setattr(jobs, "matching_job", match)
    first = await jobs.plan_job(db, 1, 2, [], pending)
    assert first["remaining"] == 0 and first["reuse_id"] == 50
    assert (await jobs.plan_job(db, 1, 2, [pending], pending))["duplicate"]
    other = jobs.JobDescription(title="其他", raw_text="C")
    assert (await jobs.plan_job(db, 1, 2, [pending], other))["code"] == "job_limit"
    db.scalar.return_value.append({"jd_id": 50})
    assert (await jobs.plan_job(db, 1, 2, [], attached))["already_attached"]


def test_job_reference_requires_a_single_explicit_block():
    from jobcopilot_api.services.project_tools import SaveJob, job_block

    body = "后端工程师\n岗位职责：维护数据库"
    block = "```"
    message = f"{block}jd\n{body}\n{block}"
    job = SaveJob(title="后端工程师", reference="current_jd")
    assert job.resolve(job_block(message)).raw_text == body
    for mixed in (message + "\n请分析", message + "\n" + message, body, message.replace(body, body + "\n" + body)):
        with pytest.raises(ValueError):
            job.resolve(job_block(mixed))


def test_section_pages_and_duplicate_paths():
    from jobcopilot_api.services.project_search import ReadSection, excerpt

    source = "# A\n## 同名\n正文📝\n# B\n## 同名\n其他"
    args = ReadSection(name="a", heading="同名", limit=3)
    candidates = excerpt(source, args)["candidates"]
    assert [item["heading"] for item in candidates] == ["A / 同名", "B / 同名"]
    args.heading = candidates[0]["heading"]
    pieces = []
    while True:
        result = excerpt(source, args)
        pieces.append(result["text"])
        if "next_offset" not in result:
            break
        args.offset = result["next_offset"]
    assert "".join(pieces) == "## 同名\n正文📝\n"


async def test_changed_revision_invalidates_read_and_cursor(monkeypatch):
    from jobcopilot_api.services.project_search import ReadSection

    owner = AsyncMock(return_value=1)
    monkeypatch.setattr(agent.project_search, "check_owner", owner)

    async def step(db, key, kind, perform, **kwargs):
        if key not in run.steps:
            run.steps[key] = await perform()
        return run.steps[key]

    run = SimpleNamespace(steps={}, project_id=3, owner=4, preview=MagicMock(), step=step)
    perform = AsyncMock(side_effect=[{"text": "A", "next_offset": 1}, {"text": "B", "next_offset": 1}])
    executor = agent.ToolCalls(AsyncMock(), run)

    async def read(i, offset=0):
        call = {"id": str(i), "function": {"name": "read_section"}}
        req = ReadSection(name="a.md", limit=1, offset=offset)
        return (await executor.execute(i, 0, call, req, perform, None, "read_section"))[1]

    assert (await read(0))["text"] == (await read(1))["text"] == "A"
    owner.return_value = 2
    assert (await read(2, 1))["code"] == "version_conflict"
    assert (await read(3))["text"] == "B"
    assert perform.await_count == 2
    with pytest.raises(HTTPException, match="不匹配"):
        await read(0, 1)
