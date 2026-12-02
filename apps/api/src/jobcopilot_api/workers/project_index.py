"""每次只处理同一文档版本的一批，已完成的批次可在重投后复用。"""
import asyncio
import json
import logging

from sqlalchemy import text

from jobcopilot_api.agents.embedder.agent import embed_batch
from jobcopilot_api.infra.db import get_sessionmaker
from jobcopilot_api.infra.queue import RabbitMQJobQueue
from jobcopilot_api.llm.embedders import EMBED_BATCH_LIMIT
from jobcopilot_api.services.chunk_service import split_markdown
from jobcopilot_api.settings import settings

log = logging.getLogger(__name__)


async def process_batch(task_id: int) -> bool:
    async with get_sessionmaker()() as db, db.begin():
        # 等待投递事务提交；重复消费者按批串行领取剩余片段。
        task = (await db.execute(text("""SELECT t.state,t.version,d.version AS current,p.user_id,
            CASE WHEN t.state='pending' AND t.version=d.version THEN d.content END AS source
            FROM coach_index_tasks t JOIN coach_documents d ON d.id=t.document_id
            JOIN coach_projects p ON p.id=d.project_id WHERE t.id=:id
            FOR UPDATE OF t"""), {"id": task_id})).mappings().first()
        if task is None:
            return False
        if task["version"] != task["current"]:
            await db.execute(text("DELETE FROM coach_index_tasks WHERE id=:id"), {"id": task_id})
            return False
        if task["state"] in ("ready", "failed"):
            return False
        if task["state"] == "pending":
            records = []
            for part in split_markdown([], task["source"]):
                # 超长无换行段落仍须满足单条 embedding 输入限制。
                for pos in range(0, len(part.content), 2000):
                    records.append({"id": task_id, "ordinal": len(records),
                                    "heading": " / ".join(part.heading_path),
                                    "body": part.content[pos:pos + 2000]})
            for pos in range(0, len(records), 256):
                await db.execute(text("""INSERT INTO coach_index_chunks(task_id,ordinal,heading,content)
                    VALUES (:id,:ordinal,:heading,:body)"""), records[pos:pos + 256])
            await db.execute(text("UPDATE coach_index_tasks SET state='building' WHERE id=:id"), {"id": task_id})
            return True
        batch = (await db.execute(text("""SELECT ordinal,content FROM coach_index_chunks
            WHERE task_id=:id AND embedding IS NULL ORDER BY ordinal LIMIT :n"""),
            {"id": task_id, "n": EMBED_BATCH_LIMIT})).mappings().all()
        if not batch:
            # 搜索同时检查 ready 和 d.version=t.version，编辑提交即隐藏旧版。
            await db.execute(text("""UPDATE coach_index_tasks t SET state='ready'
                FROM coach_documents d WHERE t.id=:id AND d.id=t.document_id AND d.version=t.version"""),
                {"id": task_id})
            return False
        vectors = await embed_batch([r["content"] for r in batch], user_id=task["user_id"])
        await db.execute(text("""UPDATE coach_index_chunks SET embedding=CAST(:vec AS vector)
            WHERE task_id=:id AND ordinal=:ordinal"""),
            [{"id": task_id, "ordinal": r["ordinal"], "vec": json.dumps(v)}
             for r, v in zip(batch, vectors.vectors, strict=True)])
        return True


async def handle(task_id: int, redelivered: bool) -> None:
    try:
        while await process_batch(task_id):
            pass
    except Exception:
        log.exception("project index failed task=%s", task_id)
        async with get_sessionmaker()() as db, db.begin():
            await db.execute(text("""UPDATE coach_index_tasks SET attempts=attempts+1,
                published=false, available_at=now()+interval '30 seconds',
                state=CASE WHEN attempts>=3 THEN 'failed' ELSE state END
                WHERE id=:id AND state IN ('pending','building')"""), {"id": task_id})


async def dispatch(queue: RabbitMQJobQueue, stop: asyncio.Event) -> None:
    while not stop.is_set():
        async with get_sessionmaker()() as db, db.begin():
            # 包括已经 ready 或 failed 的过期版本，级联清理其片段。
            await db.execute(text("""DELETE FROM coach_index_tasks WHERE id IN (
                SELECT t.id FROM coach_index_tasks t JOIN coach_documents d ON d.id=t.document_id
                WHERE t.version<d.version ORDER BY t.id LIMIT 16 FOR UPDATE OF t SKIP LOCKED)"""))
            task_id = await db.scalar(text("""SELECT id FROM coach_index_tasks
                WHERE NOT published AND state IN ('pending','building') AND available_at<=now()
                ORDER BY available_at,id LIMIT 1 FOR UPDATE SKIP LOCKED"""))
            if task_id is not None:
                await queue.publish(task_id)
                await db.execute(text("UPDATE coach_index_tasks SET published=true WHERE id=:id"), {"id": task_id})
        if task_id is None:
            await asyncio.sleep(2)


async def run_forever(stop: asyncio.Event) -> None:
    queue = RabbitMQJobQueue(settings.rabbitmq_url.strip(), settings.job_queue_name + ".project-index",
                             prefetch=settings.project_index_concurrency)
    try:
        while not stop.is_set():
            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(dispatch(queue, stop))
                    group.create_task(queue.consume(handle))
            except Exception:
                log.exception("project index queue disconnected")
                await queue.close()
                await asyncio.sleep(3)
    finally:
        await queue.close()
