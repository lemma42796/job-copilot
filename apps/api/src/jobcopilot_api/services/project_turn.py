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

from jobcopilot_api.infra.project_live_preview import publish
from jobcopilot_api.infra.llm import get_llm_client
from jobcopilot_api.infra.prompts import LoadedPrompt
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
    preview: tuple[str, str] = field(default=("", ""), init=False)

    preview_seq: int = 0
    saved_seq: int = -1
    checkpoint_at: float = 0.0

    async def _lock_state(self, db):
        state = await db.scalar(text("""SELECT state FROM coach_turn_runs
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
        await db.execute(text("""UPDATE coach_turn_runs
            SET state=:state, error=:error, lease_key=NULL, lease_until=NULL
            WHERE id=:id AND lease_key=:lease"""), {**self.lease_params, "state": state, "error": error})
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

    async def set_preview(self, db, summary: str, reply: str, *, checkpoint=True):
        summary, reply = summary.replace("\0", "")[:1200], reply.replace("\0", "")
        if self.preview != (summary, reply):
            old_summary, old_reply = self.preview
            self.preview_seq += 1
            reset = not (summary.startswith(old_summary) and reply.startswith(old_reply))
            await publish(self.id, {"lease": str(self.lease), "seq": self.preview_seq, "reset": reset,
                "summary": summary if reset else summary[len(old_summary):],
                "reply": reply if reset else reply[len(old_reply):]})
            self.preview = (summary, reply)
        if self.saved_seq == self.preview_seq or (not checkpoint and monotonic() < self.checkpoint_at):
            return
        saved = await db.scalar(text("""UPDATE coach_turn_runs SET preview=CAST(:data AS jsonb)
            WHERE id=:id AND lease_key=:lease AND lease_until>now() AND state='running' RETURNING id"""),
            {**self.lease_params, "data": json.dumps({"summary": summary, "reply": reply, "seq": self.preview_seq, "lease": str(self.lease)}, ensure_ascii=False)})
        await db.commit()
        if saved is not None:
            self.saved_seq = self.preview_seq
            self.checkpoint_at = monotonic() + 1

    async def clear_reply_preview(self, db):
        await self.set_preview(db, self.preview[0], "")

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
                await self.set_preview(db, "", "")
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
                await self.set_preview(db, *snapshot, checkpoint=False)
                published, last_update = snapshot, now

        async def perform():
            await assert_can_spend(self.owner)
            options: dict[str, Any] = {"messages": messages, "cache_response": False} if messages is not None else {}
            if preview_field is not None:
                options.update(on_token=stream_preview, on_stream_reset=reset_preview)
            result = await get_llm_client().complete(
                feature="project_coach", tier=tier, user_id=self.owner, related_id=self.project_id,
                related_entity="coach_project", trace_id=self.token.hex, system=system, user=user,
                temperature=temperature, response_schema=schema, reasoning_effort=reasoning_effort,
                prompt_version_id=prompt_version_id, max_tokens=max_tokens, **options)
            if not isinstance(result.parsed, schema):
                raise HTTPException(502, "教练回复格式异常，请重新发送")
            return {"output": result.parsed.model_dump(mode="json"), "model": result.model,
                    "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                    "cost_cny": str(result.cost_cny), "trace_id": self.token.hex}

        result = await self.step(db, key, "model_result", perform, details={
            "prompt_version_id": prompt_version_id, "schema": schema.__name__})
        output = schema.model_validate(result["output"])
        if preview_field is not None:
            await self.set_preview(db, *visible(output.model_dump()))
        return output

    async def load_steps(self, db):
        saved = await rows(db, """SELECT step_key,data->'result' AS result FROM coach_session_events
            WHERE run_id=:id AND step_key IS NOT NULL AND kind<>'user_control'""", id=self.id)
        self.steps = {row["step_key"]: row["result"] for row in saved}

    async def check_revision(self, db, revision):
        async def snapshot():
            return revision

        start = await self.step(db, "project_revision", "project_snapshot", snapshot)
        if start != revision:
            raise HTTPException(409, "项目资料在中断期间有更新，请重新发送以使用最新资料")
