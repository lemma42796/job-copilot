"""将模型响应、工具结果和回合状态保存到同一份会话日志。"""
import json
from dataclasses import dataclass, field
from time import monotonic
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from jobcopilot_api.infra.project_live_preview import Preview
from jobcopilot_api.infra.llm import get_llm_client
from jobcopilot_api.infra.prompts import LoadedPrompt, render_user
from jobcopilot_api.llm import web
from jobcopilot_api.llm.breaker import UpstreamCircuitOpenError
from jobcopilot_api.llm.errors import LLMError
from jobcopilot_api.llm.tiers import QWEN, ChatModel, Tier
from jobcopilot_api.services.billing_service import assert_can_spend
from jobcopilot_api.services.project_sessions import add_event, rows

PREVIEW_INTERVAL = 0.15


class RunStopped(Exception):
    """回合已暂停或工作进程失去执行权。"""


@dataclass
class TurnRun:
    id: int
    session_id: int
    project_id: int
    owner: int
    token: UUID
    lease: UUID
    summary_prompt: LoadedPrompt
    web_prompt: LoadedPrompt
    steps: dict = field(default_factory=dict)
    chat_model: ChatModel = QWEN
    continuation: dict = field(default_factory=dict)
    preview: Preview = field(init=False)

    def __post_init__(self):
        self.preview = Preview(self.id, str(self.lease))

    async def _lock_state(self, db):
        state = await db.scalar(text("""SELECT state FROM project_turn_runs
            WHERE id=:id AND lease_key=:lease AND lease_until>now() FOR UPDATE"""), self.lease_params)
        if state not in ("running", "pausing"):
            await db.rollback()
            raise RunStopped()
        return state

    @property
    def lease_params(self):
        return {"id": self.id, "lease": self.lease}

    async def ready(self, db, *, hold=False):
        state = await self._lock_state(db)
        if state == "pausing":
            await self.end(db, "paused")
            await db.commit()
            raise RunStopped()
        if not hold:
            await db.commit()

    async def end(self, db, state, error=None):
        await db.execute(text("""UPDATE project_turn_runs
            SET state=:state, error=:error, lease_key=NULL, lease_until=NULL,
                preview=CAST(:preview AS jsonb)
            WHERE id=:id AND lease_key=:lease"""), {
                **self.lease_params, "state": state, "error": error,
                "preview": json.dumps({"summary": self.preview.current[0]}) if state == "succeeded" else None,
            })
        await add_event(db, self.session_id, state, {"error": error} if error else {}, run_id=self.id)

    async def step(self, db, key, kind, perform, *, details=None):
        if key in self.steps:
            return self.steps[key]
        await self.ready(db)
        result = await perform()
        # 暂停请求可能在外部调用中到达，先保存已经返回的结果。
        await self._lock_state(db)
        await add_event(db, self.session_id, kind, {"result": result, **(details or {})},
                        run_id=self.id, key=key)
        await db.commit()
        self.steps[key] = result
        return result

    async def model(self, db, key, schema, *, tier, system, user, reasoning_effort, prompt_version_id, max_tokens):
        """摘要仍使用独立的结构化输出。"""
        async def perform():
            await assert_can_spend(self.owner)
            result = await get_llm_client().complete(
                feature="project_chat", model=self.chat_model, tier=tier, user_id=self.owner,
                related_id=self.project_id, related_entity="project", trace_id=self.token.hex, system=system,
                user=user, temperature=0.0, response_schema=schema, reasoning_effort=reasoning_effort,
                prompt_version_id=prompt_version_id, max_tokens=max_tokens)
            if not isinstance(result.parsed, schema):
                raise HTTPException(502, "模型摘要格式异常")
            return {"output": result.parsed.model_dump(mode="json"), "model": result.model,
                    "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                    "cost_cny": str(result.cost_cny), "trace_id": self.token.hex}

        result = await self.step(db, key, "model_result", perform, details={
            "prompt_version_id": prompt_version_id, "schema": schema.__name__})
        return schema.model_validate(result["output"])

    async def search_web(self, query: str):
        if not web.safe_query(query):
            return {"code": "unsafe_query", "error": "查询可能包含敏感信息或非公开链接，请改用公开关键词"}
        # 单独发起无历史、无续接的检索，不向检索模型开放项目工具。
        await assert_can_spend(self.owner)
        try:
            result = await get_llm_client().complete(
                feature=web.FEATURE, model=self.chat_model, tier=Tier.STANDARD, user_id=self.owner,
                related_id=self.project_id, related_entity="project", trace_id=self.token.hex,
                prompt_version_id=self.web_prompt.id, cache_response=False, max_tokens=2048,
                timeout_s=120, reasoning_effort="none", temperature=0.0,
                system=self.web_prompt.system, user=render_user(self.web_prompt.user_template, query=query))
        except (LLMError, UpstreamCircuitOpenError):
            return {"code": "service_unavailable", "error": "联网失败，费用待核对，本轮停止联网"}
        evidence = result.assistant or {}
        if evidence.get("incomplete") or not evidence.get("sources") or not result.content.strip():
            return {"code": "insufficient_sources", "error": "来源不足，请勿重发或声称已核实"}
        sources = evidence["sources"]
        read = {s["url"] for s in sources if s.get("kind") == "read"}
        missing = set(web.LINKS.findall(query)) - read
        output = {"answer": result.content, "sources": sources}
        if missing:
            output.update(unverified_urls=sorted(missing), hint="未确认读取指定原文，勿重发或声称已核实")
        return output

    async def generate(self, db, key, *, tier, system, user, messages, tools, input_basis,
                       reasoning_effort, prompt_version_id):
        async def perform():
            await assert_can_spend(self.owner)
            pieces = []
            last_update = 0.0

            async def reset():
                nonlocal last_update
                pieces.clear()
                last_update = 0.0
                self.preview.update("", "")

            async def stream(piece):
                nonlocal last_update
                pieces.append(piece)
                now = monotonic()
                if not last_update or now - last_update >= PREVIEW_INTERVAL:
                    self.preview.update("", "".join(pieces))
                    last_update = now

            result = await get_llm_client().complete(
                feature="project_chat", model=self.chat_model, tier=tier, user_id=self.owner,
                related_id=self.project_id, related_entity="project", trace_id=self.token.hex,
                system=system, user=user, messages=messages, tools=tools, continuation=self.continuation,
                temperature=0.2, reasoning_effort=reasoning_effort, prompt_version_id=prompt_version_id,
                cache_response=False, on_token=stream, on_stream_reset=reset)
            assistant = result.assistant
            if not assistant or assistant.get("incomplete"):
                raise HTTPException(502, "模型输出未完整结束，未提交本轮修改")
            usage = {**input_basis, "model": result.model, "actual": result.first_input_tokens}
            return {"assistant": assistant, "continuation": result.continuation, "model": result.model,
                    "context_usage": usage if result.first_input_tokens else None,
                    "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                    "cost_cny": str(result.cost_cny), "trace_id": self.token.hex}

        result = await self.step(db, key, "model_result", perform, details={
            "prompt_version_id": prompt_version_id, "schema": "AssistantMessage"})
        self.continuation = result.get("continuation") or {}
        assistant = result["assistant"]
        self.preview.update("", "" if assistant.get("tool_calls") else assistant["content"])
        return assistant

    async def load_steps(self, db):
        saved = await rows(db, """SELECT step_key,data->'result' AS result FROM project_session_events
            WHERE run_id=:id AND step_key IS NOT NULL AND kind<>'user_control'""", id=self.id)
        self.steps = {row["step_key"]: row["result"] for row in saved}
