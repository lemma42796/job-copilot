"""会话历史和模型输入的滚动摘要。原始消息与工具结果保存在数据库。"""
import json
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256

from fastapi import HTTPException
from pydantic import BaseModel, Field

from jobcopilot_api.infra.project_text_pool import PROJECT_TEXT_POOL_MIN_CHARS
from jobcopilot_api.infra.prompts import render_user
from jobcopilot_api.llm.tiers import DEEPSEEK, Tier
from jobcopilot_api.services.project_sessions import rows

CONTEXT_TOKENS = 256 * 1024
AUTO_COMPACT_TOKENS = CONTEXT_TOKENS * 90 // 100
INPUT_LIMIT = CONTEXT_TOKENS * 95 // 100
RECENT_TOKENS = 56 * 1024
IMAGE_RESERVE = 8192  # 首次请求前按张预留，图片不按 base64 长度计入文本。
SUMMARY_CHUNK_BYTES = 120 * 1024
SUMMARY_LIMIT_BYTES = 8 * 1024

# 仅估算没有厂商用量的部分。单独统计数字、标点和非 ASCII，避免按英文比例低估中文。
_ASCII_WORDS = re.compile(r"[a-zA-Z ]+")
_DIGITS = re.compile(r"[0-9]+")


def estimate_tokens(value: str) -> int:
    count = len(value)
    for pattern, width in ((_ASCII_WORDS, 4), (_DIGITS, 3)):
        for match in pattern.finditer(value):
            length = match.end() - match.start()
            count -= length - (length + width - 1) // width
    return count


@dataclass
class History:
    summary: str
    items: list
    ids: list[int]
    continuation: dict = field(default_factory=dict)

    def fingerprint(self, count: int) -> str:
        return sha256(encode([self.summary, self.items[:count]]).encode()).hexdigest()

    def adjustment(self, usage, model) -> int:
        # 只复用同一模型、同一段会话历史的差额。图片和推理过程不跨轮累加。
        if not usage or usage["model"] != model or not usage["count"] or usage["images"]:
            return 0
        count = usage["count"]
        if count > len(self.items) or usage["history"] != self.fingerprint(count):
            return 0
        return usage["actual"] - usage["estimated"]


class Summary(BaseModel):
    summary: str = Field(min_length=1, max_length=6000)


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def byte_chunks(value: str, limit: int):
    data = value.encode("utf-8")
    start = 0
    while start < len(data):
        end = min(start + limit, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        yield data[start:end].decode("utf-8")
        start = end


def recent_split(items, budget=RECENT_TOKENS):
    for index in range(len(items) - 1, -1, -1):
        budget -= estimate_tokens(encode(items[index])) + 2
        if budget < 0:
            return items[:index + 1], items[index + 1:]
    return [], items


async def summarize(db, run, source: str) -> str:
    # 将大段输入分块，再合并摘要。每一段摘要都是可恢复的模型步骤。
    while True:
        summaries = []
        for chunk in byte_chunks(source, SUMMARY_CHUNK_BYTES):
            key = "summary:" + sha256(chunk.encode()).hexdigest()
            prompt = run.summary_prompt
            result = await run.model(db, key, Summary, tier=Tier.CHEAP, reasoning_effort="none",
                max_tokens=3500, system=prompt.system, prompt_version_id=prompt.id,
                user=render_user(prompt.user_template, chunk=chunk))
            summaries.append(next(byte_chunks(result.summary, SUMMARY_LIMIT_BYTES)))
        if len(summaries) <= 1:
            return summaries[0] if summaries else ""
        source = "\n".join(summaries)


# 仅缓存已提交的回合，数据库仍是恢复依据。缓存项只追加，压缩通过切片替换列表。
_sessions: OrderedDict[tuple, History] = OrderedDict()
SESSION_CACHE_LIMIT = 16


def legacy_history(messages, message_id):
    """把已提交的旧版工具反馈从 user 消息中分离，保留当时实际返回的资料。"""
    if len(messages) < 2:
        return messages
    group = [messages[0]]
    for index, item in enumerate(messages[1:-1]):
        if item["role"] != "user":
            continue
        try:
            observations = json.loads(item["content"]).get("tools", [])
        except (ValueError, AttributeError, TypeError):
            continue
        calls, results = [], []
        for j, obs in enumerate(observations):
            if not isinstance(obs, dict) or not obs.get("tool") or "result" not in obs:
                continue
            call_id = f"legacy_{message_id}_{index}_{j}"
            calls.append({"id": call_id, "type": "function", "function": {
                "name": obs["tool"], "arguments": encode(obs.get("request", {}))}})
            results.append({"role": "tool", "tool_call_id": call_id, "content": encode(obs["result"])})
        if calls:
            group.extend([{"role": "assistant", "content": "", "tool_calls": calls}, *results])
    last = messages[-1]
    try:
        reply = json.loads(last["content"]).get("reply")
    except (ValueError, AttributeError, TypeError):
        reply = None
    group.append({"role": "assistant", "content": reply} if isinstance(reply, str) else last)
    return group


async def session_history(db, run):
    previous = await rows(db, """SELECT id, data->'result' AS summary FROM project_session_events
        WHERE session_id=:id AND run_id IS DISTINCT FROM :run AND kind='history_summary'
            AND data->'result'->>'scope'='session'
        ORDER BY id DESC LIMIT 1""", id=run.session_id, run=run.id)
    cursor = previous[0]["summary"] if previous else {"through": 0, "text": ""}
    key = (run.owner, run.project_id, run.session_id, previous[0]["id"] if previous else 0)
    cached = _sessions.get(key)
    history = History(cursor["text"], [], [])
    if cached:
        history = History(cached.summary, cached.items.copy(), cached.ids.copy(), cached.continuation)
    after = history.ids[-1] if history.ids else cursor["through"]
    items = await rows(db, """SELECT m.id,m.role,m.content,m.interview_action,
            e.data#>>'{result,output,description}' AS image_description,
            CASE WHEN m.role='assistant' THEN t.data END AS transcript
        FROM project_messages m LEFT JOIN project_turn_runs r
            ON r.turn_id=m.turn_id AND r.session_id=m.session_id
        LEFT JOIN project_session_events e ON e.run_id=r.id AND e.step_key='image_reading' AND m.role='user'
        LEFT JOIN project_session_events t ON t.run_id=r.id AND t.step_key='transcript'
        WHERE m.session_id=:id AND m.id>:through AND (t.id IS NULL OR m.role='assistant')
        ORDER BY m.id""", id=run.session_id, through=after)
    for item in items:
        transcript = item["transcript"]
        if transcript:
            group = transcript["messages"]
            history.continuation = transcript.get("continuation") or {}
            if "model" not in transcript:
                group = legacy_history(group, item["id"])
                history.continuation = {}
        else:
            # 上线前的回合只有问答和可选图片描述。
            content = item["content"]
            if item["interview_action"] or item["image_description"]:
                content = encode({k: item[k] for k in ("content", "interview_action", "image_description")})
            group = [{"role": item["role"], "content": content}]
            history.continuation = {}
        history.items.append(group)
        history.ids.append(item["id"])
    _sessions[key] = History(history.summary, history.items.copy(), history.ids.copy(), history.continuation)
    _sessions.move_to_end(key)
    while len(_sessions) > SESSION_CACHE_LIMIT:
        _sessions.popitem(last=False)
    return history


def public_groups(groups):
    return [[{k: v for k, v in msg.items() if k != "reasoning_content"} for msg in group]
            for group in groups]


async def compact_history(db, run, history):
    old, recent = recent_split(history.items)
    if not old:
        return False
    through = history.ids[len(old) - 1]

    async def compress():
        source = encode({"earlier_summary": history.summary, "messages": public_groups(old)})
        return {"through": through, "scope": "session", "text": await summarize(db, run, source)}

    cursor = await run.step(db, f"history:session:{through}", "history_summary", compress)
    history.summary = cursor["text"]
    history.items = recent
    history.ids = history.ids[len(old):]
    return True


async def fit_prompt(db, run, prompt, context, history, tools, image_count, text_pool, adjustment):
    # 工具定义也占用输入窗口。额外预留消息包装。
    fixed = estimate_tokens(prompt.system + "\n\n" + encode(tools)) + 32 + image_count * IMAGE_RESERVE

    async def measure():
        user = render_user(prompt.user_template, context=encode({k: v for k, v in context.items() if k != "tools"}))
        messages = []
        if history.summary:
            messages.append({"role": "user", "content": encode({"history_summary": history.summary})})
        for group in history.items:
            for item in group:
                if item["role"] == "assistant" and getattr(run, "chat_model", None) == DEEPSEEK:
                    item = {"reasoning_content": "", **item}
                elif "reasoning_content" in item:
                    item = {k: v for k, v in item.items() if k != "reasoning_content"}
                messages.append(item)
        start = len(messages)
        messages.append({"role": "user", "content": user})
        for group in context["tools"]:
            messages.extend(group)
        rendered = encode(messages)
        if text_pool and len(rendered) >= PROJECT_TEXT_POOL_MIN_CHARS:
            tokens = await text_pool.run(estimate_tokens, rendered)
        else:
            tokens = estimate_tokens(rendered)
        return (messages, start), fixed + tokens

    rendered, estimated = await measure()
    if estimated + adjustment >= AUTO_COMPACT_TOKENS:
        changed = await compact_history(db, run, history)
        # 保留调用和结果的配对，压缩后的本轮记录随最终答复提交。
        old, recent = recent_split(context["tools"], RECENT_TOKENS // 2)
        if old:
            source = encode({"previous": context.get("compacted_context", ""), "tools": public_groups(old)})
            context["compacted_context"] = await summarize(db, run, source)
            context["tools"] = recent
        if changed or old:
            rendered, estimated = await measure()
            adjustment = 0
        if estimated + adjustment > INPUT_LIMIT:
            earlier = {key: context.pop(key) for key in ("files", "jobs", "sources", "unfinished_request",
                                                         "compacted_context") if key in context}
            if earlier:
                context["compacted_context"] = await summarize(db, run, encode(earlier))
                rendered, estimated = await measure()
                adjustment = 0
    if estimated + adjustment > INPUT_LIMIT:
        raise HTTPException(422, "当前消息和项目上下文过长，请缩小本次提问范围")
    basis = {"estimated": estimated, "images": image_count, "count": len(history.items),
             "history": history.fingerprint(len(history.items))}
    return rendered, basis
