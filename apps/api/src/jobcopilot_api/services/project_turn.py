"""将模型响应、工具结果和回合状态保存到同一份会话日志。"""
from dataclasses import dataclass, field
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import text

from jobcopilot_api.infra.llm import get_llm_client
from jobcopilot_api.infra.prompts import LoadedPrompt
from jobcopilot_api.services.billing_service import assert_can_spend
from jobcopilot_api.services.project_sessions import add_event, rows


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

    async def model(self, db, key, schema: type[BaseModel], *, tier, system="", user="",
                    temperature=0.0, reasoning_effort=None, prompt_version_id=None, max_tokens=None,
                    messages=None):
        async def perform():
            await assert_can_spend(self.owner)
            options = {"messages": messages, "cache_response": False} if messages is not None else {}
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
        return schema.model_validate(result["output"])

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
