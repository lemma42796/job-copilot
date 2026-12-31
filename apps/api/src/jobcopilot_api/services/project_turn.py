"""将模型响应、工具结果和回合状态保存到同一份会话日志。"""
import json
from dataclasses import dataclass, field
from time import monotonic
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from pydantic_core import from_json
from sqlalchemy import text

from jobcopilot_api.infra.project_live_preview import Preview
from jobcopilot_api.infra.llm import get_llm_client
from jobcopilot_api.infra.prompts import LoadedPrompt
from jobcopilot_api.llm.tiers import QWEN, ChatModel
from jobcopilot_api.services.billing_service import assert_can_spend
from jobcopilot_api.services.project_sessions import add_event, rows

PREVIEW_INTERVAL = 0.15
PREVIEW_PARSE_INTERVAL = 0.04


class VisibleOutput(BaseModel):
    reasoning_summary: str = Field(default="", description=(
        "先输出此字段。用一两句话概述用户可见的依据和处理思路。模拟面试出题时只说明考察方向。"
    ))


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
    steps: dict = field(default_factory=dict)
    chat_model: ChatModel = QWEN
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

    def clear_reply_preview(self):
        self.preview.update(self.preview.current[0], "")

    async def model(self, db, key, schema: type[BaseModel], *, tier, system="", user="",
                    temperature=0.0, reasoning_effort=None, prompt_version_id=None, max_tokens=None,
                    messages=None, preview_field: str | None = None):
        pieces: list[str] = []
        attempt = 0
        published = ("", "")
        last_update = 0.0
        next_parse = 0.0

        async def reset_preview():
            nonlocal attempt, published, last_update, next_parse
            if attempt:
                self.preview.update("", "")
            attempt += 1
            pieces.clear()
            published = ("", "")
            last_update = 0.0
            next_parse = 0.0

        def visible(data: dict) -> tuple[str, str]:
            summary = data.get("reasoning_summary")
            reply = data.get(preview_field) if preview_field is not None else None
            return (summary if isinstance(summary, str) else "", reply if isinstance(reply, str) else "")

        async def stream_preview(piece: str):
            nonlocal published, last_update, next_parse
            pieces.append(piece)
            now = monotonic()
            if now < next_parse:
                return
            next_parse = now + PREVIEW_PARSE_INTERVAL
            try:
                data = from_json("".join(pieces), allow_partial="trailing-strings")
            except ValueError:
                return
            if not isinstance(data, dict):
                return
            snapshot = visible(data)
            first_text = any(current.strip() and not previous.strip()
                             for current, previous in zip(snapshot, published, strict=True))
            if snapshot != published and (first_text or now - last_update >= PREVIEW_INTERVAL):
                self.preview.update(*snapshot)
                published, last_update = snapshot, now

        async def perform():
            await assert_can_spend(self.owner)
            options: dict[str, Any] = {"messages": messages, "cache_response": False} if messages is not None else {}
            if preview_field is not None:
                options.update(on_token=stream_preview, on_stream_reset=reset_preview)
            result = await get_llm_client().complete(
                feature="project_chat", model=self.chat_model, tier=tier, user_id=self.owner, related_id=self.project_id,
                related_entity="project", trace_id=self.token.hex, system=system, user=user,
                temperature=temperature, response_schema=schema, reasoning_effort=reasoning_effort,
                prompt_version_id=prompt_version_id, max_tokens=max_tokens, **options)
            if not isinstance(result.parsed, schema):
                raise HTTPException(502, "模型回复格式异常，请重新发送")
            return {"output": result.parsed.model_dump(mode="json"), "model": result.model,
                    "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                    "cost_cny": str(result.cost_cny), "trace_id": self.token.hex}

        result = await self.step(db, key, "model_result", perform, details={
            "prompt_version_id": prompt_version_id, "schema": schema.__name__})
        output = schema.model_validate(result["output"])
        if preview_field is not None:
            self.preview.update(*visible(output.model_dump()))
        return output

    async def load_steps(self, db):
        saved = await rows(db, """SELECT step_key,data->'result' AS result FROM project_session_events
            WHERE run_id=:id AND step_key IS NOT NULL AND kind<>'user_control'""", id=self.id)
        self.steps = {row["step_key"]: row["result"] for row in saved}

    async def check_revision(self, db, revision):
        async def snapshot():
            return revision

        start = await self.step(db, "project_revision", "project_snapshot", snapshot)
        if start != revision:
            raise HTTPException(409, "项目资料在中断期间有更新，请重新发送以使用最新资料")
