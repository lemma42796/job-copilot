"""RabbitMQ 投递项目会话回合，归属、进度和租约以数据库为准。"""
import asyncio
from time import monotonic, time_ns
from uuid import uuid4

import structlog
from fastapi import HTTPException
from sqlalchemy import text

from jobcopilot_api.infra import telemetry
from jobcopilot_api.infra.db import get_sessionmaker
from jobcopilot_api.infra.project_text_pool import ProjectTextPool
from jobcopilot_api.infra.prompts import load_prompt_versions
from jobcopilot_api.infra.queue import RabbitMQJobQueue
from jobcopilot_api.llm.errors import LLMAuthError, LLMSchemaInvalidError
from jobcopilot_api.services import project_agent
from jobcopilot_api.services.model_billing import turn_budget
from jobcopilot_api.services.project_sessions import TurnInput, add_event, rows
from jobcopilot_api.services.project_tools import TOOL_PROTOCOL_VERSION
from jobcopilot_api.services.project_turn import RunStopped, TurnRun
from jobcopilot_api.settings import settings

log = structlog.get_logger(__name__)
LEASE_SECONDS = 45
LEASE_TIME = f"interval '{LEASE_SECONDS} seconds'"
HEARTBEAT_SECONDS = 10
CHAT_PROMPT = ("project_chat", "v3.3.0")
SUMMARY_PROMPT = ("project_session_summary", "v1.0.0")
WEB_PROMPT = ("project_web", "v1.0.0")
EXECUTION_VERSIONS = {
    **dict((CHAT_PROMPT, SUMMARY_PROMPT, WEB_PROMPT)),
    "tool_protocol": TOOL_PROTOCOL_VERSION,
}


async def start_execution(db, run: TurnRun) -> bool:
    # 领取事务已锁定任务行。只看第一次领取，取消暂停也会产生 running 事件。
    first = await rows(db, """SELECT data->'versions' AS versions FROM project_session_events
        WHERE run_id=:run AND kind='running' ORDER BY id LIMIT 1""", run=run.id)
    if first and first[0]["versions"] != EXECUTION_VERSIONS:
        await run.end(db, "failed", "本轮与当前版本不兼容，无法继续，请重新发送消息")
        return False
    await add_event(db, run.session_id, "running", {"versions": EXECUTION_VERSIONS}, run_id=run.id)
    return True


async def dispatch(queue: RabbitMQJobQueue, stop: asyncio.Event) -> None:
    while not stop.is_set():
        async with get_sessionmaker()() as db, db.begin():
            expired = await rows(db, """WITH expired AS (
                SELECT id FROM project_turn_runs WHERE lease_until <= now()
                ORDER BY lease_until LIMIT 32 FOR UPDATE SKIP LOCKED
            )
            UPDATE project_turn_runs r
            SET state=CASE WHEN r.state='pausing' THEN 'paused' ELSE 'interrupted' END,
                error=CASE WHEN r.state='pausing' THEN NULL ELSE '执行进程中断，可以恢复本轮' END,
                lease_key=NULL,lease_until=NULL
            FROM expired WHERE r.id=expired.id RETURNING r.id,r.session_id,r.state""")
            for row in expired:
                await add_event(db, row["session_id"], row["state"],
                                {"reason": "worker_lease_expired"}, run_id=row["id"])

        async with get_sessionmaker()() as db, db.begin():
            pending = await rows(db, f"""SELECT r.id, {telemetry.QUEUE_CONTEXT} AS carrier
                FROM project_turn_runs r WHERE state='queued' AND NOT published
                ORDER BY id LIMIT 1 FOR UPDATE OF r SKIP LOCKED""")
            if pending:
                run_id = pending[0]["id"]
                with telemetry.stage("rabbitmq.publish", carrier=pending[0]["carrier"] or {}, run_id=run_id):
                    await queue.publish(run_id)
                await db.execute(text("UPDATE project_turn_runs SET published=true WHERE id=:id"), {"id": run_id})
        if not pending:
            await asyncio.sleep(settings.job_poll_interval_s)


async def heartbeat(run: TurnRun) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            async with get_sessionmaker()() as db, db.begin():
                started = monotonic()
                renewed = await db.scalar(text(f"""UPDATE project_turn_runs SET lease_until=now()+{LEASE_TIME}
                    WHERE id=:id AND lease_key=:lease AND lease_until>now() RETURNING id"""), run.lease_params)
            if renewed is None:
                run.preview.valid_until = 0
                return
            run.preview.valid_until = started + LEASE_SECONDS
        except Exception:
            log.exception("project_heartbeat_failed", run_id=run.id)


async def handle(run_id, prompts, text_pool: ProjectTextPool) -> None:
    claim_started = time_ns()
    lease = uuid4()
    async with get_sessionmaker()() as db, db.begin():
        started = monotonic()
        claimed = await rows(db, f"""UPDATE project_turn_runs r
            SET state='running',preview=NULL,lease_key=:lease,lease_until=now()+{LEASE_TIME}
            FROM project_sessions s JOIN projects p ON p.id=s.project_id
            WHERE r.id=:id AND r.session_id=s.id AND r.state='queued'
            RETURNING r.session_id,r.turn_id,r.payload,s.project_id,p.user_id,
                {telemetry.QUEUE_CONTEXT} AS carrier""", id=run_id, lease=lease)
        if not claimed:
            return
        row = claimed[0]
        run = TurnRun(run_id, row["session_id"], row["project_id"], row["user_id"], row["turn_id"], lease,
                      prompts[SUMMARY_PROMPT], prompts[WEB_PROMPT])
        if not await start_execution(db, run):
            return

    carrier = row.get("carrier") or {}
    with telemetry.stage("chat.claim", carrier=carrier, run_id=run_id, since=claim_started):
        pass
    telemetry.milestone("chat.queue", carrier, run_id)
    with telemetry.stage("chat.execute", carrier=carrier, run_id=run_id):
        await execute(run, row, prompts, text_pool, started)


async def execute(run: TurnRun, row: dict, prompts, text_pool: ProjectTextPool, started: float) -> None:
    run.preview.valid_until = started + LEASE_SECONDS
    publisher = asyncio.create_task(run.preview.publish())
    pulse = asyncio.create_task(heartbeat(run))
    budget = turn_budget.set((run.token.hex, settings.project_max_cost_cny))
    try:
        async with get_sessionmaker()() as db:
            await run.load_steps(db)
            await run.ready(db)
            payload = TurnInput.model_validate(row["payload"])
            run.chat_model = payload.model
            # 兼容旧客户端的显式模式，只作为提示，不限制后续对话。
            messages = await project_agent.respond(
                db, run, payload.content, prompts[CHAT_PROMPT],
                hint=payload.mode if payload.mode not in ("auto", "chat") else None,
                reasoning_effort=payload.reasoning_effort, images=payload.images, text_pool=text_pool)
            # 回复、项目记忆和回合终态在同一事务中提交。
            assistant = messages[-1]
            await add_event(db, run.session_id, "assistant_message",
                            {**assistant, "interview_id": str(assistant["interview_id"]) if assistant["interview_id"]
                             else None}, run_id=run.id)
            await run.end(db, "succeeded")
            await db.commit()
    except RunStopped:
        pass
    except Exception as exc:
        telemetry.failed()
        log.exception("project_turn_failed", run_id=run.id)
        await record_failure(run, exc)
    finally:
        turn_budget.reset(budget)
        pulse.cancel()
        publisher.cancel()
        await asyncio.gather(pulse, publisher, return_exceptions=True)
        await run.preview.finish()


async def record_failure(run: TurnRun, exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        state, error = "failed", str(exc.detail)
    elif isinstance(exc, (LLMAuthError, LLMSchemaInvalidError)):
        state, error = "failed", exc.title
    else:
        state, error = "interrupted", getattr(exc, "title", "本轮执行中断，可以恢复")
    async with get_sessionmaker()() as db:
        try:
            await run.ready(db, hold=True)
            await run.end(db, state, error)
            await db.commit()
        except RunStopped:
            pass


async def run_forever(stop: asyncio.Event, ready: asyncio.Event | None = None) -> None:
    queue = RabbitMQJobQueue(settings.rabbitmq_url.strip(), settings.job_queue_name + ".project-chat",
                             prefetch=settings.job_worker_concurrency)
    text_pool = ProjectTextPool()
    try:
        while not stop.is_set():
            try:
                prompts = await load_prompt_versions(get_sessionmaker())

                async def consume(run_id: int, redelivered: bool) -> None:
                    await handle(run_id, prompts, text_pool)

                async with asyncio.TaskGroup() as group:
                    group.create_task(queue.run_dispatch(dispatch, stop))
                    group.create_task(queue.consume(consume, stop, ready))
            except Exception:
                log.exception("project_chat_worker_disconnected")
                await queue.close()
                await asyncio.sleep(settings.job_poll_interval_s)
    finally:
        try:
            await queue.close()
        finally:
            await text_pool.close()
