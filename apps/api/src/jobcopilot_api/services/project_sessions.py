"""项目会话、用户控制和会话日志的持久化。"""
import asyncio
import json
from base64 import b64decode
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra import telemetry
from jobcopilot_api.infra.llm import get_llm_client
from jobcopilot_api.infra import project_live_preview
from jobcopilot_api.infra.project_turn_notifications import ensure_turn_listener, subscribe
from jobcopilot_api.infra.prompts import LoadedPrompt, render_user
from jobcopilot_api.llm.tiers import DEEPSEEK, EFFORTS, QWEN, ChatModel, ReasoningEffort, Tier
from jobcopilot_api.services.billing_service import assert_can_spend
from jobcopilot_api.services.project_backpressure import assert_queue_has_room
from jobcopilot_api.settings import settings

TurnState = Literal["queued", "running", "pausing", "paused", "interrupted", "succeeded", "failed"]
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_TOTAL = 8 * 1024 * 1024
RUN_FIELDS = """id, turn_id, state, error, payload->>'content' AS content,
    coalesce(payload->>'model','qwen3.8-flash') AS model, payload->>'reasoning_effort' AS reasoning_effort,
    coalesce(jsonb_array_length(payload->'images'),0) AS image_count"""
SESSION_ACTIVITY = """JOIN LATERAL (
    SELECT id FROM project_session_events WHERE session_id=s.id ORDER BY id DESC LIMIT 1
) activity ON true"""


class MessageInput(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]


def available_models() -> list[ChatModel]:
    models: list[ChatModel] = [QWEN]
    if settings.deepseek_api_key or settings.llm_provider == "stub":
        models.append(DEEPSEEK)
    return models


class TurnInput(BaseModel):
    model: ChatModel = QWEN
    content: Annotated[str, StringConstraints(strip_whitespace=True, max_length=20000)] = ""
    turn_id: UUID
    mode: Literal["auto", "plan", "chat", "resume", "start", "answer", "finish"] = "chat"
    interview_id: UUID | None = None
    reply_to: int | None = None
    reasoning_effort: ReasoningEffort | None = None
    images: list[Annotated[str, StringConstraints(max_length=4 * ((MAX_IMAGE_BYTES + 2) // 3) + 32)]] = Field(
        default_factory=list, max_length=3)

    @model_validator(mode="after")
    def check_content(self):
        if self.reasoning_effort is not None and self.reasoning_effort not in EFFORTS[self.model]:
            raise ValueError("该模型不支持此推理强度")
        if not self.content and not self.images:
            raise ValueError("请输入消息或添加图片")
        if self.images and (self.interview_id or self.mode in ("start", "answer", "finish")):
            raise ValueError("请在普通对话中发送图片")
        total = 0
        for image in self.images:
            header, _, encoded = image.partition(",")
            try:
                data = b64decode(encoded, validate=True)
            except ValueError as exc:
                raise ValueError("图片内容无效") from exc
            supported = (
                (header == "data:image/png;base64" and data.startswith(b"\x89PNG\r\n\x1a\n"))
                or (header == "data:image/jpeg;base64" and data.startswith(b"\xff\xd8\xff"))
                or (header == "data:image/webp;base64" and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
            )
            if not supported:
                raise ValueError("请选择 PNG、JPG 或 WebP 图片")
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError("单张图片不能超过 4 MB")
            total += len(data)
        if total > MAX_IMAGE_TOTAL:
            raise ValueError("图片合计不能超过 8 MB")
        return self


class SessionItem(BaseModel):
    id: int
    title: str


class SessionMessage(BaseModel):
    id: int
    role: Literal["user", "assistant"]
    content: str
    interview_id: UUID | None
    interview_action: Literal["start", "answer", "finish"] | None
    image_run_id: int | None = None
    image_count: int = 0
    reasoning_summary: str | None = None


class RunStatus(BaseModel):
    model: ChatModel = QWEN
    reasoning_effort: ReasoningEffort | None = None
    id: int
    turn_id: UUID
    state: TurnState
    error: str | None
    content: str
    image_count: int = 0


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
    await db.execute(text("""INSERT INTO project_session_events(session_id,run_id,kind,step_key,data)
        VALUES (:session,:run,:kind,:key,CAST(:data AS jsonb))"""),
        dict(session=session_id, run=run_id, kind=kind, key=key,
             data=json.dumps(data, ensure_ascii=False)))


async def create_session(db, project, *, default=False):
    return (await rows(db, """INSERT INTO project_sessions(project_id,title,is_default)
        VALUES (:project,:title,:default) RETURNING id,title""", project=project,
        title="默认会话" if default else "新会话", default=default))[0]


async def start_session(db: AsyncSession, project: int, payload: TurnInput | None):
    # Serialize starts in this project so a retried first turn always gets the same session.
    await db.execute(text("SELECT id FROM projects WHERE id=:p FOR NO KEY UPDATE"), {"p": project})
    if payload is not None:
        existing = await rows(db, """SELECT s.id,s.title FROM project_sessions s
            JOIN project_turn_runs r ON r.session_id=s.id
            WHERE s.project_id=:p AND r.turn_id=:turn""", p=project, turn=payload.turn_id)
        if existing:
            return existing[0]

    drafts = await rows(db, """SELECT s.id,s.title FROM project_sessions s
        WHERE s.project_id=:p AND NOT s.is_default
            AND NOT EXISTS (SELECT 1 FROM project_session_events WHERE session_id=s.id)
        ORDER BY s.id DESC LIMIT 1 FOR NO KEY UPDATE""", p=project)
    draft = drafts[0] if drafts else None
    # An existing client may have started a turn while we were waiting for the draft lock.
    if draft is None or await db.scalar(text("""SELECT EXISTS (
        SELECT 1 FROM project_session_events WHERE session_id=:id
    )"""), {"id": draft["id"]}):
        draft = await create_session(db, project)
    if payload is None:
        return draft
    await queue_turn(db, project, draft["id"], payload)
    return (await rows(db, "SELECT id,title FROM project_sessions WHERE id=:id", id=draft["id"]))[0]


async def get_default(db, project):
    return await db.scalar(text("SELECT id FROM project_sessions WHERE project_id=:project AND is_default"),
                           {"project": project})


async def require_session(db, project, session_id, *, lock=False):
    query = "SELECT id FROM project_sessions WHERE project_id=:project AND id=:id"
    if lock:
        query += " FOR NO KEY UPDATE"
    if await db.scalar(text(query), {"project": project, "id": session_id}) is None:
        raise HTTPException(404, "找不到会话")


async def messages(db, session_id):
    return await rows(db, """SELECT id,role,content,interview_id,interview_action
        FROM project_messages WHERE session_id=:id ORDER BY id""", id=session_id)


async def saved_turn(db, session_id, token):
    return await rows(db, """SELECT id,role,content,interview_id,interview_action
        FROM project_messages WHERE session_id=:id AND turn_id=:token ORDER BY id""", id=session_id, token=token)


async def latest_run(db, session_id, *, open_only=False, lock=False):
    query = f"SELECT {RUN_FIELDS} FROM project_turn_runs WHERE session_id=:id"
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
            FROM (SELECT cm.id,cm.role,cm.content,cm.interview_id,cm.interview_action,
                         CASE WHEN cm.role='user' THEN r.id END AS image_run_id,
                         CASE WHEN cm.role='user' THEN coalesce(jsonb_array_length(r.payload->'images'),0)
                              ELSE 0 END AS image_count,
                         CASE WHEN cm.role='assistant' AND r.state='succeeded'
                              THEN nullif(r.preview->>'summary','') END AS reasoning_summary
                  FROM project_messages cm LEFT JOIN project_turn_runs r
                    ON r.turn_id=cm.turn_id AND r.session_id=cm.session_id
                  WHERE cm.session_id=:id) m) AS messages,
        (SELECT to_jsonb(r) FROM (SELECT """ + RUN_FIELDS + """ FROM project_turn_runs
            WHERE session_id=:id ORDER BY id DESC LIMIT 1) r) AS run""", id=session_id))[0]
    return row


def turn_frame(row, **output):
    data = {"state": row["state"], "error": row["error"], **output}
    return {"event": "turn", "data": json.dumps(data, ensure_ascii=False)}


async def observe_turn(sessionmaker, run_id: int, *, delta=False, cursor=""):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.job_sse_idle_timeout_s
    previous = None
    lease = ""
    summary = reply = ""
    position = "0-0"
    resume = awaiting_snapshot = False
    refresh_at = 0.0
    first_visible = not cursor
    with subscribe(run_id) as changed:
        while loop.time() < deadline:
            if changed.is_set() or loop.time() >= refresh_at:
                changed.clear()
                await ensure_turn_listener()
                async with sessionmaker() as db:
                    found = await rows(db, f"""SELECT state,error,
                        {telemetry.QUEUE_CONTEXT if first_visible else "NULL"} AS queued_context,
                        CASE WHEN lease_until>now() THEN lease_key END AS lease,
                        preview->>'summary' AS summary,
                        CASE WHEN state='succeeded' THEN (
                            SELECT content FROM project_messages m WHERE m.session_id=r.session_id
                            AND m.turn_id=r.turn_id AND m.role='assistant' ORDER BY m.id DESC LIMIT 1
                        ) END AS reply FROM project_turn_runs r WHERE id=:id""", id=run_id)
                if not found:
                    return
                row = found[0]
                if row["state"] not in ("queued", "running", "pausing"):
                    if first_visible and ((row["summary"] or "").strip() or (row["reply"] or "").strip()):
                        telemetry.milestone("sse.first_visible", row.get("queued_context"), run_id)
                    yield turn_frame(row, summary=row["summary"] or "", reply=row["reply"] or "")
                    return
                owner = str(row["lease"] or "")
                if owner != lease:
                    awaiting_snapshot = False
                    lease = owner
                    summary = reply = ""
                    resume = bool(delta and lease and cursor.startswith(lease + ":"))
                    position = cursor.split(":")[1] if resume else "0-0"
                    cursor = ""
                if previous != (row["state"], lease):
                    yield turn_frame(row, lease=lease)
                    previous = row["state"], lease
                refresh_at = loop.time() + 1

            frames = None
            if lease and row["state"] == "running":
                frames = await project_live_preview.read(run_id, lease, position, resume=resume)
            if frames is None:
                # Redis disabled or unavailable. PG notifications still wake us on completion.
                try:
                    await asyncio.wait_for(changed.wait(), max(0.01, refresh_at - loop.time()))
                except TimeoutError:
                    pass
                continue
            if changed.is_set():
                continue
            if not frames:
                continue
            resume = False
            for message_id, fields in frames:
                seq = int(message_id.split("-")[0])
                reset = fields["reset"] == "1"
                if not reset and (awaiting_snapshot or seq != int(position.split("-")[0]) + 1):
                    # The publisher checks stream length and replaces a damaged
                    # history with a snapshot. Wait for it without replaying in a loop.
                    position = message_id
                    awaiting_snapshot = True
                    continue
                awaiting_snapshot = False
                position = message_id
                if delta or reset:
                    summary, reply = "", ""
                summary += fields["summary"]
                reply += fields["reply"]
                if first_visible and (summary.strip() or reply.strip()):
                    telemetry.milestone("sse.first_visible", row.get("queued_context"), run_id)
                    first_visible = False
                yield turn_frame(row, summary=summary, reply=reply, append=delta and not reset,
                                 tool=fields.get("tool"), tool_state=fields.get("tool_state"),
                                 lease=lease, seq=seq, message_id=message_id)


class RecoveryIntent(BaseModel):
    action: Literal["resume", "keep"]


async def prior_submission(db, session_id, token):
    # 无论原任务是否已完成，重复提交同一条控制消息都返回原任务。
    found = await rows(db, f"""SELECT {RUN_FIELDS} FROM project_turn_runs
        WHERE session_id=:id AND (turn_id=:token OR id=(
            SELECT run_id FROM project_session_events WHERE session_id=:id
                AND kind='user_control' AND step_key=:key))""",
        id=session_id, token=token, key=f"command:{token}")
    return found[0] if found else None


async def queue_turn(db: AsyncSession, project: int, session_id: int, payload: TurnInput,
                     *, recovery_prompt: LoadedPrompt | None = None, owner: int | None = None):
    await require_session(db, project, session_id, lock=True)
    existing = await prior_submission(db, session_id, payload.turn_id)
    if existing:
        return existing

    current = await latest_run(db, session_id, open_only=True, lock=True)
    if current:
        if (current["state"] not in ("paused", "pausing", "interrupted") or payload.mode != "auto"
                or payload.images or recovery_prompt is None or owner is None):
            raise HTTPException(409, "当前会话还有未完成的回复，请先恢复该回复或开启新会话")
        return await resolve_recovery(db, project, session_id, current, payload, recovery_prompt, owner)

    if payload.model not in available_models():
        raise HTTPException(422, "所选模型尚未配置，请切换模型")
    await assert_queue_has_room(db)
    created = await rows(db, f"""INSERT INTO project_turn_runs(session_id,turn_id,payload,state)
        VALUES (:id,:token,CAST(:payload AS jsonb),'queued')
        ON CONFLICT (turn_id) DO NOTHING RETURNING {RUN_FIELDS}""",
        id=session_id, token=payload.turn_id, payload=payload.model_dump_json())
    if not created:
        raise HTTPException(409, "该消息标识已用于其他会话")
    run = created[0]
    await db.execute(text("""UPDATE project_sessions SET title=:title WHERE id=:id AND NOT is_default
        AND NOT EXISTS (SELECT 1 FROM project_turn_runs WHERE session_id=:id AND id<>:run)"""),
        {"id": session_id, "run": run["id"], "title": " ".join(payload.content.split())[:60] or "图片消息"})
    event = payload.model_dump(mode="json", exclude={"images"})
    if payload.images:
        event["image_count"] = len(payload.images)
    await add_event(db, session_id, "user_message", event, run_id=run["id"])
    await add_event(db, session_id, "queued", telemetry.queued(run["id"]), run_id=run["id"])
    return run


async def resolve_recovery(db, project, session_id, current, payload, prompt, owner):
    event_sql = text("SELECT max(id) FROM project_session_events WHERE session_id=:session")
    # 队列已满时避免付费判断恢复意图。意图识别后仍要在入队事务里重新检查。
    if current["state"] != "pausing":
        await assert_queue_has_room(db)
    snapshot = await db.scalar(event_sql, {"session": session_id})
    # 模型推理期间不占用连接或持有会话锁。回来后核对任务和事件版本。
    await db.commit()
    context = {"state": current["state"], "original_request": current["content"], "message": payload.content}
    await assert_can_spend(owner)
    result = await get_llm_client().complete(
        feature="project_chat", tier=Tier.CHEAP, user_id=owner, related_id=project,
        related_entity="project", trace_id=payload.turn_id.hex, system=prompt.system,
        user=render_user(prompt.user_template, context=json.dumps(context, ensure_ascii=False)),
        model=current["model"], response_schema=RecoveryIntent, reasoning_effort="none", prompt_version_id=prompt.id)
    if not isinstance(result.parsed, RecoveryIntent):
        raise HTTPException(502, "无法判断是否恢复，请重试")

    await require_session(db, project, session_id, lock=True)
    existing = await prior_submission(db, session_id, payload.turn_id)
    if existing:
        return existing
    locked = await latest_run(db, session_id, open_only=True, lock=True)
    if (not locked or locked["id"] != current["id"]
            or await db.scalar(event_sql, {"session": session_id}) != snapshot):
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    if result.parsed.action != "resume":
        raise HTTPException(409, "已保留当前进度。如需另提问题，请开启新会话。")
    await add_event(db, session_id, "user_control", {"content": payload.content},
                    run_id=locked["id"], key=f"command:{payload.turn_id}")
    return await control_locked(db, session_id, locked, "resume")


async def control_locked(db, session_id, current, action):
    state = current["state"]
    if action == "pause":
        new_state = {"queued": "paused", "running": "pausing"}.get(state)
    else:
        new_state = {"paused": "queued", "interrupted": "queued", "pausing": "running"}.get(state)
    if new_state is None:
        return current
    if new_state == "queued":
        await assert_queue_has_room(db)
    updated = await rows(db, f"""UPDATE project_turn_runs SET state=:state,error=NULL,
        preview=CASE WHEN :state='queued' THEN NULL ELSE preview END,
        published=CASE WHEN :state='queued' THEN false ELSE published END
        WHERE id=:run RETURNING {RUN_FIELDS}""", state=new_state, run=current["id"])
    data = {"action": action}
    if new_state == "queued":
        data.update(telemetry.queued(current["id"]))
    await add_event(db, session_id, new_state, data, run_id=current["id"])
    return updated[0]


async def control_turn(db, session_id, run_id, action):
    items = await rows(db, f"""SELECT {RUN_FIELDS} FROM project_turn_runs
        WHERE session_id=:session AND id=:run FOR UPDATE""", session=session_id, run=run_id)
    if not items:
        raise HTTPException(404, "找不到对话回合")
    return await control_locked(db, session_id, items[0], action)
