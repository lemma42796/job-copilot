import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from jobcopilot_api.services import project_agent as agent
from jobcopilot_api.services.project_sessions import TurnInput


@pytest.mark.parametrize("hint", [None, "plan", "resume", "start", "answer", "finish"])
async def test_empty_project_can_reply_without_routing_or_files(monkeypatch, hint):
    state = {"name": "面试", "revision": 1, "targets": [], "resume_id": None}
    monkeypatch.setattr(agent, "rows", AsyncMock(side_effect=[[state], [], []]))
    monkeypatch.setattr(agent, "session_history", AsyncMock(return_value=("", [])))
    monkeypatch.setattr(agent, "saved_turn", AsyncMock(return_value=[{"content": "直接回答"}]))
    run = SimpleNamespace(id=5, session_id=2, project_id=3, owner=4, token=uuid4(),
                          check_revision=AsyncMock(), ready=AsyncMock(),
                          model=AsyncMock(return_value=agent.Decision(reply="直接回答")))
    prompt = SimpleNamespace(id=1, system="test", user_template="{{ context }}")
    db = AsyncMock()
    result = await agent.respond(db, run, "安排七天复习，只在对话里回答", prompt, hint=hint)
    assert result[-1]["content"] == "直接回答"
    run.model.assert_awaited_once()
    context = json.loads(run.model.await_args.kwargs["user"])
    assert context["tools"] == []
    assert not {"memory", "files", "sources", "jobs"}.intersection(context)
    assert db.execute.await_count == 2  # 只保存问答


def test_free_form_memory_keeps_user_files_read_only():
    edits = [agent.Edit(name="学习计划.md", before="", after="复习 Redis"),
             agent.Edit(name="学习进度.md", before="第一天", after="第二天")]
    versions = {"学习进度.md": 1}
    originals = {"学习进度.md": "第一天"}
    assert agent.apply_edits(edits, versions, originals, set(versions)) == {
        "学习计划.md": "复习 Redis", "学习进度.md": "第二天"}
    with pytest.raises(ValueError, match="只读"):
        agent.apply_edits(edits, versions, originals, set())


def test_legacy_interview_can_include_images():
    image = "data:image/png;base64,iVBORw0KGgo="
    turn = TurnInput(turn_id=uuid4(), interview_id=uuid4(), mode="answer", images=[image])
    assert turn.images == [image]
