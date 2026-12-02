import json
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from jobcopilot_api.infra.llm import get_llm_client
from jobcopilot_api.infra.prompts import render_user
from jobcopilot_api.llm.tiers import Tier
from jobcopilot_api.project_memory import PROGRESS_NAME, PROGRESS_TEMPLATE
from jobcopilot_api.services.billing_service import assert_can_spend
from jobcopilot_api.services.project_coach import rows, saved_turn


class Intent(BaseModel):
    action: Literal["start", "answer", "finish", "chat", "plan"]


async def resolve_mode(db, project, owner, payload, prompt):
    recent = await rows(db, """SELECT role, content FROM coach_messages WHERE project_id=:p
        ORDER BY id DESC LIMIT 4""", p=project)
    latest = await rows(db, """SELECT id, interview_id, interview_action FROM coach_messages
        WHERE project_id=:p AND interview_id IS NOT NULL ORDER BY id DESC LIMIT 1""", p=project)
    active = latest[0] if latest and latest[0]["interview_action"] != "finish" else None
    if (active["id"] if active else None) != payload.reply_to:
        raise HTTPException(409, "项目对话已更新，请刷新后继续")
    context = dict(in_interview=bool(active), history=list(reversed(recent)), message=payload.content)
    await db.commit()
    await assert_can_spend(owner)
    result = await get_llm_client().complete(
        feature="project_coach", tier=Tier.CHEAP, user_id=owner, related_id=project,
        related_entity="coach_project", system=prompt.system, temperature=0,
        reasoning_effort=payload.reasoning_effort,
        user=render_user(prompt.user_template, context=json.dumps(context, ensure_ascii=False)),
        response_schema=Intent, prompt_version_id=prompt.id)
    allowed = ("answer", "finish") if active else ("chat", "plan", "start")
    if not isinstance(result.parsed, Intent) or result.parsed.action not in allowed:
        raise HTTPException(502, "无法判断本轮意图，请重试")
    return payload.model_copy(update={"mode": result.parsed.action})


class Question(BaseModel):
    question: str = Field(min_length=1)


class Criterion(BaseModel):
    criterion: str = Field(min_length=1)
    score: int = Field(ge=0, le=5)
    quote: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class Report(BaseModel):
    criteria: list[Criterion] = Field(min_length=1)
    review: str = Field(min_length=1)


async def run(db, project, owner, payload, prompt):
    prior = await saved_turn(db, project, payload.turn_id)
    if prior:
        return prior
    state = (await rows(db, """SELECT name, revision, targets FROM coach_projects
        WHERE id=:p AND user_id=:u""", p=project, u=owner))[0]
    latest = await rows(db, """SELECT id, interview_id, interview_action FROM coach_messages
        WHERE project_id=:p AND interview_id IS NOT NULL ORDER BY id DESC LIMIT 1""", p=project)
    active = latest and latest[0]["interview_action"] != "finish"
    action = payload.mode
    if action == "start":
        if active:
            raise HTTPException(409, "已有进行中的面试，请刷新后继续")
        session_id = payload.turn_id
    else:
        if not active or latest[0]["id"] != payload.reply_to or latest[0]["interview_id"] != payload.interview_id:
            raise HTTPException(409, "面试进度已更新，请刷新后继续")
        session_id = payload.interview_id
    history = await rows(db, """SELECT role, content, interview_action FROM coach_messages
        WHERE project_id=:p AND interview_id=:sid ORDER BY id""", p=project, sid=session_id)
    answers = [m["content"] for m in history if m["role"] == "user" and m["interview_action"] == "answer"]
    review = None
    if action == "finish" and not answers:
        reply = "本场尚未作答，已结束面试。"
    else:
        requirements = await db.scalar(text("""SELECT content FROM coach_documents
            WHERE project_id=:p AND name='岗位要求.md'"""), {"p": project})
        targets = {t["jd_id"]: t for t in state["targets"]}
        jobs = await rows(db, """SELECT id,title,raw_text FROM jds WHERE user_id=:u
            AND deleted_at IS NULL AND id=ANY(CAST(:ids AS bigint[]))""", u=owner, ids=list(targets))
        context = dict(action=action, project=state["name"], requirements=requirements,
                       jobs=[{**targets[j["id"]], **j} for j in jobs], history=history, message=payload.content)
        await db.commit()
        await assert_can_spend(owner)
        schema = Report if action == "finish" else Question
        result = await get_llm_client().complete(
            feature="project_coach", tier=Tier.STANDARD, user_id=owner, related_id=project,
            related_entity="coach_project", system=prompt.system, temperature=0.2,
            reasoning_effort=payload.reasoning_effort,
            user=render_user(prompt.user_template, context=json.dumps(context, ensure_ascii=False)),
            response_schema=schema, prompt_version_id=prompt.id)
        response = result.parsed
        if not isinstance(response, schema):
            raise HTTPException(502, "面试回复格式异常，请重试")
        if isinstance(response, Report):
            lines = []
            for item in response.criteria:
                if not item.quote.strip() or not any(item.quote in answer for answer in answers):
                    raise HTTPException(502, "评分引用未匹配本场作答，请重试")
                lines.append(f"{item.criterion}　{item.score}/5\n作答原话：“{item.quote}”\n{item.reason}")
            review = response.review
            reply = "\n\n".join([*lines, f"建议复习：{review}"])
        else:
            reply = response.question
    changed = await db.scalar(text("""UPDATE coach_projects SET revision=revision+1
        WHERE id=:p AND user_id=:u AND revision=:rev RETURNING id"""),
        {"p": project, "u": owner, "rev": state["revision"]})
    if changed is None:
        prior = await saved_turn(db, project, payload.turn_id)
        if prior:
            return prior
        raise HTTPException(409, "项目已更新，请刷新后重试")
    if review:
        await db.execute(text("""
            INSERT INTO coach_documents(project_id,name,content,coach_memory)
            VALUES (:p,:name,:template || :review,true)
            ON CONFLICT (project_id,name) DO UPDATE SET
                content=coach_documents.content || :review, version=coach_documents.version+1
            WHERE coach_documents.coach_memory
        """), {"p": project, "name": PROGRESS_NAME, "template": PROGRESS_TEMPLATE,
              "review": "\n\n- 模拟面试待复习：" + review})
    for role, content in (("user", payload.content), ("assistant", reply)):
        await db.execute(text("""INSERT INTO coach_messages
            (project_id,turn_id,role,content,interview_id,interview_action)
            VALUES (:p,:token,:role,:content,:sid,:action)"""),
            dict(p=project, token=payload.turn_id, role=role, content=content, sid=session_id, action=action))
    turn = await saved_turn(db, project, payload.turn_id)
    await db.commit()
    return turn
