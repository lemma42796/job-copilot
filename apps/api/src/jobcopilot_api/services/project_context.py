"""会话历史和模型输入的滚动摘要。原始消息与工具结果保存在数据库。"""
import json
from hashlib import sha256

from fastapi import HTTPException
from pydantic import BaseModel, Field

from jobcopilot_api.infra.prompts import render_user
from jobcopilot_api.llm.tiers import Tier
from jobcopilot_api.services.project_sessions import rows

CONTEXT_TOKENS = 256 * 1024
# 开发环境没有百炼的分词器。以 UTF-8 字节保守计数，给消息包装与结构化输出留余量。
INPUT_LIMIT = CONTEXT_TOKENS - 12 * 1024
SUMMARY_CHUNK = 120 * 1024
SUMMARY_LIMIT = 8 * 1024
RECENT_LIMIT = 56 * 1024


class Summary(BaseModel):
    summary: str = Field(min_length=1, max_length=6000)


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def size(value: str) -> int:
    return len(value.encode("utf-8"))


def byte_chunks(value: str, limit: int):
    data = value.encode("utf-8")
    start = 0
    while start < len(data):
        end = min(start + limit, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        yield data[start:end].decode("utf-8")
        start = end


def recent_split(items, budget=RECENT_LIMIT):
    for index in range(len(items) - 1, -1, -1):
        budget -= size(encode(items[index])) + 2
        if budget < 0:
            return items[:index + 1], items[index + 1:]
    return [], items


async def summarize(db, run, source: str) -> str:
    # 将大段输入分块，再合并摘要。每一段摘要都是可恢复的模型步骤。
    while True:
        summaries = []
        for chunk in byte_chunks(source, SUMMARY_CHUNK):
            key = "summary:" + sha256(chunk.encode()).hexdigest()
            prompt = run.summary_prompt
            result = await run.model(db, key, Summary, tier=Tier.CHEAP, reasoning_effort="none",
                max_tokens=3500, system=prompt.system, prompt_version_id=prompt.id,
                user=render_user(prompt.user_template, chunk=chunk))
            summaries.append(next(byte_chunks(result.summary, SUMMARY_LIMIT)))
        if len(summaries) <= 1:
            return summaries[0] if summaries else ""
        source = "\n".join(summaries)


async def session_history(db, run, *, interview_id=None):
    scope = str(interview_id) if interview_id else "session"
    previous = await rows(db, """SELECT data->'result' AS summary FROM coach_session_events
        WHERE session_id=:id AND kind='history_summary' AND data->'result'->>'scope'=:scope
        ORDER BY id DESC LIMIT 1""", id=run.session_id, scope=scope)
    cursor = previous[0]["summary"] if previous else {"through": 0, "text": ""}
    # 保留旧回合已存的图片信息。新回合的附件直接交给回答模型。
    items = await rows(db, """SELECT m.id,m.role,m.content,m.interview_action,
            e.data#>>'{result,output,description}' AS image_description
        FROM coach_messages m LEFT JOIN coach_turn_runs r
            ON r.turn_id=m.turn_id AND r.session_id=m.session_id AND m.role='user'
        LEFT JOIN coach_session_events e ON e.run_id=r.id AND e.step_key='image_reading'
        WHERE m.session_id=:id AND m.id>:through AND (CAST(:interview AS uuid) IS NULL OR m.interview_id=:interview)
        ORDER BY m.id""", id=run.session_id, through=cursor["through"], interview=interview_id)
    if size(encode(items)) + size(cursor["text"]) > INPUT_LIMIT - RECENT_LIMIT:
        old, items = recent_split(items)
        if old:
            through = old[-1]["id"]

            async def compress():
                return {"through": through, "scope": scope,
                        "text": await summarize(db, run, encode({"earlier_summary": cursor["text"], "messages": old}))}

            cursor = await run.step(db, f"history:{scope}:{through}", "history_summary", compress)
    return cursor["text"], [{key: item[key] for key in ("role", "content", "interview_action", "image_description")
                              if item[key] is not None} for item in items]


async def fit_prompt(db, run, prompt, context):
    def render(value):
        return render_user(prompt.user_template, context=encode(value))

    rendered = render(context)
    if size(prompt.system) + size(rendered) <= INPUT_LIMIT:
        return rendered

    working = dict(context)
    earlier = {}
    for key in ("history", "tools"):
        if key in working:
            old, working[key] = recent_split(working[key], RECENT_LIMIT // 2)
            if old:
                earlier[key] = old

    # 未改变界面的资料和日志。模型正文太大时，把附带的原始资料换成摘要。
    for key in ("source_text", "jobs", "requirements", "memory", "files", "sources", "editable_memory"):
        if size(prompt.system) + size(render(working)) <= INPUT_LIMIT - SUMMARY_LIMIT * 2:
            break
        if key in working:
            earlier[key] = working.pop(key)

    if earlier:
        working["compacted_context"] = await summarize(db, run, encode(earlier))
    rendered = render(working)
    if size(prompt.system) + size(rendered) > INPUT_LIMIT:
        raise HTTPException(422, "当前消息和项目上下文过长，请缩小本次提问范围")
    return rendered
