from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from jobcopilot_api.llm.tiers import Tier
from jobcopilot_api.project_memory import PROGRESS_NAME, PROGRESS_TEMPLATE
from jobcopilot_api.services.project_context import fit_prompt, session_history
from jobcopilot_api.services.project_sessions import rows, saved_turn
from jobcopilot_api.services.project_turn import TurnRun, VisibleOutput


class Intent(BaseModel):
    action: Literal["start", "answer", "finish", "chat", "plan"]


async def resolve_mode(db, run: TurnRun, payload, prompt):
    recent = await rows(db, """SELECT role, content FROM coach_messages WHERE session_id=:s
        ORDER BY id DESC LIMIT 4""", s=run.session_id)
    latest = await rows(db, """SELECT id, interview_id, interview_action FROM coach_messages
        WHERE session_id=:s AND interview_id IS NOT NULL ORDER BY id DESC LIMIT 1""", s=run.session_id)
    active = latest[0] if latest and latest[0]["interview_action"] != "finish" else None
    if (active["id"] if active else None) != payload.reply_to:
        raise HTTPException(409, "项目对话已更新，请刷新后继续")
    if payload.images:
        if active:
            raise HTTPException(422, "请在普通对话中发送图片")
        return payload.model_copy(update={"mode": "chat"})
    context = dict(in_interview=bool(active), history=list(reversed(recent)), message=payload.content)
    intent = await run.model(db, "intent", Intent, tier=Tier.CHEAP, system=prompt.system,
        reasoning_effort=payload.reasoning_effort,
        user=await fit_prompt(db, run, prompt, context), prompt_version_id=prompt.id)
    allowed = ("answer", "finish") if active else ("chat", "plan", "start")
    if intent.action not in allowed:
        raise HTTPException(502, "无法判断本轮意图，请重试")
    return payload.model_copy(update={"mode": intent.action})


class Question(VisibleOutput):
    question: str = Field(min_length=1)


class Criterion(BaseModel):
    criterion: str = Field(min_length=1)
    score: int = Field(ge=0, le=5)
    quote: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class Report(VisibleOutput):
    review: str = Field(min_length=1)
    criteria: list[Criterion] = Field(min_length=1)


async def conduct(db, run: TurnRun, payload, prompt):
    project, owner = run.project_id, run.owner
    state = (await rows(db, """SELECT name, revision, targets FROM coach_projects
        WHERE id=:p AND user_id=:u""", p=project, u=owner))[0]
    await run.check_revision(db, state["revision"])
    latest = await rows(db, """SELECT id, interview_id, interview_action FROM coach_messages
        WHERE session_id=:s AND interview_id IS NOT NULL ORDER BY id DESC LIMIT 1""", s=run.session_id)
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
    answers = []
    if action == "finish":
        answers = [m["content"] for m in await rows(db, """SELECT content FROM coach_messages
            WHERE session_id=:s AND interview_id=:sid AND role='user' AND interview_action='answer'
            ORDER BY id""", s=run.session_id, sid=session_id)]
    review = None
    if action == "finish" and not answers:
        reply = "本场尚未作答，已结束面试。"
    else:
        requirements = await db.scalar(text("""SELECT content FROM coach_documents
            WHERE project_id=:p AND name='岗位要求.md'"""), {"p": project})
        targets = {t["jd_id"]: t for t in state["targets"]}
        jobs = await rows(db, """SELECT id,title,raw_text FROM jds WHERE user_id=:u
            AND deleted_at IS NULL AND id=ANY(CAST(:ids AS bigint[]))""", u=owner, ids=list(targets))
        summary, history = await session_history(db, run, interview_id=session_id)
        context = dict(action=action, project=state["name"], requirements=requirements,
                       jobs=[{**targets[j["id"]], **j} for j in jobs], history=history,
                       history_summary=summary, message=payload.content)
        schema = Report if action == "finish" else Question
        response = await run.model(db, "interview", schema, tier=Tier.STANDARD,
            system=prompt.system, temperature=0.2,
            reasoning_effort=payload.reasoning_effort,
            user=await fit_prompt(db, run, prompt, context), prompt_version_id=prompt.id,
            preview_field="review" if action == "finish" else "question")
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
    await run.ready(db, hold=True)
    if review:
        changed = await db.scalar(text("""UPDATE coach_projects SET revision=revision+1
            WHERE id=:p AND user_id=:u AND revision=:rev RETURNING id"""),
            {"p": project, "u": owner, "rev": state["revision"]})
        if changed is None:
            raise HTTPException(409, "项目已更新，请刷新后重试")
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
            (project_id,session_id,turn_id,role,content,interview_id,interview_action)
            VALUES (:p,:session,:token,:role,:content,:sid,:action)"""),
            dict(p=project, session=run.session_id, token=run.token, role=role, content=content,
                 sid=session_id, action=action))
    return await saved_turn(db, run.session_id, run.token)
