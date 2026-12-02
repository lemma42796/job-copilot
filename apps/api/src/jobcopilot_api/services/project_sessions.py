"""项目会话、用户控制和会话日志的持久化。"""
import json
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.llm.tiers import ReasoningEffort

TurnState = Literal["queued", "running", "pausing", "paused", "interrupted", "succeeded", "failed"]
RESUME_COMMANDS = {"继续", "恢复", "继续思考", "恢复思考", "请继续", "请恢复"}
RUN_FIELDS = "id, turn_id, state, error, payload->>'content' AS content"
SESSION_ACTIVITY = """JOIN LATERAL (
    SELECT id FROM coach_session_events WHERE session_id=s.id ORDER BY id DESC LIMIT 1
) activity ON true"""


class MessageInput(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]


class TurnInput(MessageInput):
    turn_id: UUID
    mode: Literal["auto", "plan", "chat", "resume", "start", "answer", "finish"] = "chat"
    interview_id: UUID | None = None
    reply_to: int | None = None
    reasoning_effort: ReasoningEffort | None = None


class SessionItem(BaseModel):
    id: int
    title: str


class SessionMessage(BaseModel):
    id: int
    role: Literal["user", "assistant"]
    content: str
    interview_id: UUID | None
    interview_action: Literal["start", "answer", "finish"] | None


class RunStatus(BaseModel):
    id: int
    turn_id: UUID
    state: TurnState
    error: str | None
    content: str


class SessionView(BaseModel):
    messages: list[SessionMessage]
    run: RunStatus | None


class SessionEvent(BaseModel):
    id: int
    run_id: int | None
    kind: str
    data: dict
    created_at: datetime


async def rows(db, sql, **params):
    result = await db.execute(text(sql), params)
    return [dict(row) for row in result.mappings()]


async def add_event(db, session_id, kind, data, *, run_id=None, key=None):
    await db.execute(text("""INSERT INTO coach_session_events(session_id,run_id,kind,step_key,data)
        VALUES (:session,:run,:kind,:key,CAST(:data AS jsonb))"""),
        dict(session=session_id, run=run_id, kind=kind, key=key,
             data=json.dumps(data, ensure_ascii=False)))


async def create_session(db, project, *, default=False):
    return (await rows(db, """INSERT INTO coach_sessions(project_id,title,is_default)
        VALUES (:project,:title,:default) RETURNING id,title""", project=project,
        title="默认会话" if default else "新会话", default=default))[0]


async def start_session(db: AsyncSession, project: int, payload: TurnInput | None):
    # Serialize starts in this project so a retried first turn always gets the same session.
    await db.execute(text("SELECT id FROM coach_projects WHERE id=:p FOR NO KEY UPDATE"), {"p": project})
    if payload is not None:
        existing = await rows(db, """SELECT s.id,s.title FROM coach_sessions s
            JOIN coach_turn_runs r ON r.session_id=s.id
            WHERE s.project_id=:p AND r.turn_id=:turn""", p=project, turn=payload.turn_id)
        if existing:
            return existing[0]

    drafts = await rows(db, """SELECT s.id,s.title FROM coach_sessions s
        WHERE s.project_id=:p AND NOT s.is_default
            AND NOT EXISTS (SELECT 1 FROM coach_session_events WHERE session_id=s.id)
        ORDER BY s.id DESC LIMIT 1 FOR NO KEY UPDATE""", p=project)
    draft = drafts[0] if drafts else None
    # An existing client may have started a turn while we were waiting for the draft lock.
    if draft is None or await db.scalar(text("""SELECT EXISTS (
        SELECT 1 FROM coach_session_events WHERE session_id=:id
    )"""), {"id": draft["id"]}):
        draft = await create_session(db, project)
    if payload is None:
        return draft
    await queue_turn(db, project, draft["id"], payload)
    return (await rows(db, "SELECT id,title FROM coach_sessions WHERE id=:id", id=draft["id"]))[0]


async def get_default(db, project):
    return await db.scalar(text("SELECT id FROM coach_sessions WHERE project_id=:project AND is_default"),
                           {"project": project})


async def require_session(db, project, session_id, *, lock=False):
    query = "SELECT id FROM coach_sessions WHERE project_id=:project AND id=:id"
    if lock:
        query += " FOR NO KEY UPDATE"
    if await db.scalar(text(query), {"project": project, "id": session_id}) is None:
        raise HTTPException(404, "找不到会话")


async def messages(db, session_id):
    return await rows(db, """SELECT id,role,content,interview_id,interview_action
        FROM coach_messages WHERE session_id=:id ORDER BY id""", id=session_id)


async def saved_turn(db, session_id, token):
    return await rows(db, """SELECT id,role,content,interview_id,interview_action
        FROM coach_messages WHERE session_id=:id AND turn_id=:token ORDER BY id""", id=session_id, token=token)


async def latest_run(db, session_id, *, open_only=False, lock=False):
    query = f"SELECT {RUN_FIELDS} FROM coach_turn_runs WHERE session_id=:id"
    if open_only:
        query += " AND state IN ('queued','running','pausing','paused','interrupted')"
    query += " ORDER BY id DESC LIMIT 1"
    if lock:
        query += " FOR UPDATE"
    items = await rows(db, query, id=session_id)
    return items[0] if items else None


async def session_view(db, session_id):
    # 在同一条语句的快照里同时读消息与回合，完成时不会先看到终态再漏掉回复。
    row = (await rows(db, """SELECT
        (SELECT coalesce(jsonb_agg(to_jsonb(m) ORDER BY m.id), '[]'::jsonb)
            FROM (SELECT id,role,content,interview_id,interview_action FROM coach_messages
                  WHERE session_id=:id) m) AS messages,
        (SELECT to_jsonb(r) FROM (SELECT """ + RUN_FIELDS + """ FROM coach_turn_runs
            WHERE session_id=:id ORDER BY id DESC LIMIT 1) r) AS run""", id=session_id))[0]
    return row


async def queue_turn(db: AsyncSession, project: int, session_id: int, payload: TurnInput):
    await require_session(db, project, session_id, lock=True)
    existing = await rows(db, f"""SELECT {RUN_FIELDS} FROM coach_turn_runs
        WHERE session_id=:id AND turn_id=:token""", id=session_id, token=payload.turn_id)
    if existing:
        return existing[0]

    command = payload.content.strip(" \t\r\n。！!？?，,")
    is_resume = payload.mode == "auto" and command in RESUME_COMMANDS
    command_key = f"command:{payload.turn_id}"
    if is_resume:
        previous = await rows(db, f"""SELECT {RUN_FIELDS} FROM coach_turn_runs WHERE id=(
            SELECT run_id FROM coach_session_events WHERE session_id=:id
                AND kind='user_control' AND step_key=:key)""", id=session_id, key=command_key)
        if previous:
            return previous[0]

    current = await latest_run(db, session_id, open_only=True, lock=True)
    if current:
        if is_resume:
            await add_event(db, session_id, "user_control", {"content": payload.content},
                            run_id=current["id"], key=command_key)
            return await control_locked(db, session_id, current, "resume")
        raise HTTPException(409, "当前会话还有未完成的回复，请先恢复该回复或开启新会话")

    created = await rows(db, f"""INSERT INTO coach_turn_runs(session_id,turn_id,payload,state)
        VALUES (:id,:token,CAST(:payload AS jsonb),'queued')
        ON CONFLICT (turn_id) DO NOTHING RETURNING {RUN_FIELDS}""",
        id=session_id, token=payload.turn_id, payload=payload.model_dump_json())
    if not created:
        raise HTTPException(409, "该消息标识已用于其他会话")
    run = created[0]
    await db.execute(text("""UPDATE coach_sessions SET title=:title WHERE id=:id AND NOT is_default
        AND NOT EXISTS (SELECT 1 FROM coach_turn_runs WHERE session_id=:id AND id<>:run)"""),
        {"id": session_id, "run": run["id"], "title": " ".join(payload.content.split())[:60] or "新会话"})
    await add_event(db, session_id, "user_message", payload.model_dump(mode="json"), run_id=run["id"])
    await add_event(db, session_id, "queued", {}, run_id=run["id"])
    return run


async def control_locked(db, session_id, current, action):
    state = current["state"]
    if action == "pause":
        new_state = {"queued": "paused", "running": "pausing"}.get(state)
    else:
        new_state = {"paused": "queued", "interrupted": "queued", "pausing": "running"}.get(state)
    if new_state is None:
        return current
    updated = await rows(db, f"""UPDATE coach_turn_runs SET state=:state,error=NULL,
        published=CASE WHEN :state='queued' THEN false ELSE published END
        WHERE id=:run RETURNING {RUN_FIELDS}""", state=new_state, run=current["id"])
    await add_event(db, session_id, new_state, {"action": action}, run_id=current["id"])
    return updated[0]


async def control_turn(db, session_id, run_id, action):
    items = await rows(db, f"""SELECT {RUN_FIELDS} FROM coach_turn_runs
        WHERE session_id=:session AND id=:run FOR UPDATE""", session=session_id, run=run_id)
    if not items:
        raise HTTPException(404, "找不到对话回合")
    return await control_locked(db, session_id, items[0], action)
