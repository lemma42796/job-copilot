"""在当前文档版本中为明确的语义检索范围补齐向量。"""
import json

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.embedder import get_embedder
from jobcopilot_api.infra.project_text_pool import PROJECT_TEXT_POOL_MIN_CHARS, ProjectTextPool
from jobcopilot_api.llm.breaker import UpstreamCircuitOpenError
from jobcopilot_api.llm.embedders import embed_cost_for
from jobcopilot_api.llm.errors import LLMError
from jobcopilot_api.services.billing_service import InsufficientBalanceError, get_balance
from jobcopilot_api.services.chunk_service import split_markdown
from jobcopilot_api.services.project_search import (
    OWNED_DOCUMENTS,
    SemanticSearch,
    check_owner,
    find_document_sections,
    find_sections,
)
from jobcopilot_api.services.query_embedding_cache import (
    QueryEmbeddingCacheMissError,
    embed_query_cached,
)


def _prepare_search_chunks(source: str, heading: str | None) -> tuple[dict[str, str], dict | None]:
    prefix = ()
    if heading:
        sections = find_sections(source, heading)
        if len(sections) != 1:
            return {}, {"status": "section_not_found" if not sections else "ambiguous_section",
                        "headings": [" / ".join(s.path) for s in sections], "matches": []}
        section = sections[0]
        source = source[section.start:section.end]
        prefix = section.path[:-1]

    # 相同原文片段共享向量，全文与小节请求可以复用同一版本已建立的结果。
    chunks = {}
    for part in split_markdown([], source):
        for start in range(0, len(part.content), 2000):
            chunks.setdefault(part.content[start:start + 2000], " / ".join((*prefix, *part.heading_path)))
    return chunks, None


async def semantic_search(
    db: AsyncSession, project: int, owner: int, req: SemanticSearch, *, text_pool: ProjectTextPool | None = None,
) -> dict:
    await check_owner(db, project, owner)
    args = {"project": project, "owner": owner, "name": req.name}
    if not req.name:
        if not req.heading:
            return {"status": "scope_required", "matches": []}
        result = await db.execute(text("SELECT d.name,d.content " + OWNED_DOCUMENTS), args)
        documents = result.mappings().all()
        sections_by_doc = await find_document_sections(db, documents, req.heading, text_pool=text_pool)
        candidates = [
            {"name": doc["name"], "heading": " / ".join(section.path)}
            for doc, sections in zip(documents, sections_by_doc, strict=True)
            for section in sections
        ]
        if len(candidates) != 1:
            return {"status": "ambiguous_section" if candidates else "section_not_found",
                    "candidates": candidates[:12], "matches": []}
        args["name"] = candidates[0]["name"]
    doc = (await db.execute(text("SELECT d.id,d.version,d.content " + OWNED_DOCUMENTS
                                + " AND d.name=:name FOR SHARE OF d"), args)).mappings().first()
    if doc is None:
        return {"status": "file_not_found", "matches": []}

    args.update(doc=doc["id"], version=doc["version"])
    source = doc["content"]
    if text_pool is not None and len(source) >= PROJECT_TEXT_POOL_MIN_CHARS:
        # 拆分期间释放行锁，使用结果前重新锁定原版本。
        await db.commit()
        chunks, error = await text_pool.run(_prepare_search_chunks, source, req.heading)
        unchanged = await db.scalar(text("SELECT d.id " + OWNED_DOCUMENTS + """
            AND d.id=:doc AND d.name=:name AND d.version=:version FOR SHARE OF d
        """), args)
        if unchanged is None:
            raise HTTPException(409, "项目资料已更新，请重新发送")
    else:
        chunks, error = _prepare_search_chunks(source, req.heading)
    if error is not None:
        return error
    if not chunks:
        return {"status": "empty_scope", "matches": []}

    # 同一账号的入队请求串行做余额预估，避免不同项目同时承诺同一余额。
    await db.execute(text("""
        SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))
    """), {"lock_key": f"project-embedding:{owner}"})
    task = (await db.execute(text("""
        SELECT id FROM project_index_tasks
        WHERE document_id=:doc AND version=:version
    """), args)).mappings().first()
    known = {}
    if task:
        args["task"] = task["id"]
        task = (await db.execute(text("""
            SELECT whole_document FROM project_index_tasks WHERE id=:task FOR UPDATE SKIP LOCKED
        """), args)).mappings().first()
        if task is None:
            return {"status": "indexing", "matches": []}
        result = await db.execute(text("""
            SELECT DISTINCT ON (content) content,ordinal,embedding IS NOT NULL AS ready
            FROM project_index_chunks WHERE task_id=:task AND content=ANY(CAST(:contents AS text[]))
            ORDER BY content, ready DESC, ordinal
        """), {**args, "contents": list(chunks)})
        known = {row["content"]: row for row in result.mappings()}
    missing = chunks.keys() - known.keys()
    if missing:
        return await enqueue_missing(db, args, chunks, missing, whole_document=req.heading is None)
    if not all(row["ready"] for row in known.values()):
        return {"status": "indexing", "matches": []}
    if req.heading is None and not task["whole_document"]:
        await db.execute(text("UPDATE project_index_tasks SET whole_document=true WHERE id=:task"), args)
    await db.commit()  # 查询向量走已有的余额闸门与缓存，调用上游时释放锁。
    try:
        vector = await embed_query_cached(req.query, user_id=owner)
    except (LLMError, UpstreamCircuitOpenError, InsufficientBalanceError,
            QueryEmbeddingCacheMissError, ValueError):
        return {"status": "unavailable", "matches": []}
    if not vector.vectors:
        return {"status": "unavailable", "matches": []}
    result = await db.execute(text("""
        SELECT d.id AS document_id,d.name,d.version,c.ordinal,c.content AS excerpt
        FROM project_documents d JOIN projects p ON p.id=d.project_id
        JOIN project_index_tasks t ON t.document_id=d.id AND t.version=d.version
        JOIN project_index_chunks c ON c.task_id=t.id
        WHERE d.project_id=:project AND p.user_id=:owner AND d.id=:doc AND d.version=:version
            AND t.id=:task AND c.ordinal=ANY(CAST(:ordinals AS int[])) AND c.embedding IS NOT NULL
        ORDER BY c.embedding <=> CAST(:vector AS vector),c.ordinal LIMIT 8
    """), {**args, "vector": json.dumps(vector.vectors[0]),
           "ordinals": [row["ordinal"] for row in known.values()]})
    return {"status": "ready", "matches": [
        {**row, "heading": chunks[row["excerpt"]]} for row in result.mappings()
    ]}


async def enqueue_missing(db, args, chunks, missing, *, whole_document: bool) -> dict:
    try:
        model = get_embedder().model
    except ValueError:
        return {"status": "unavailable", "matches": []}

    # UTF-8 字节数作为保守的 token 估计，已排队未完成的片段也占用预算。
    new_tokens = sum(len(body.encode()) for body in missing)
    cost = embed_cost_for(model=model, tokens_in=new_tokens)
    queued_tokens = await db.scalar(text("""
        SELECT coalesce(sum(octet_length(c.content)),0)
        FROM project_index_chunks c JOIN project_index_tasks t ON t.id=c.task_id
        JOIN project_documents d ON d.id=t.document_id AND d.version=t.version
        JOIN projects p ON p.id=d.project_id
        WHERE p.user_id=:owner AND t.state='building' AND c.embedding IS NULL
    """), args)
    balance = (await get_balance(db, args["owner"])).balance_cny
    if balance <= 0 or balance < embed_cost_for(model=model, tokens_in=new_tokens + queued_tokens):
        return {"status": "insufficient_balance", "estimated_cost_cny": str(cost), "matches": []}

    if "task" not in args:
        args["task"] = await db.scalar(text("""
            INSERT INTO project_index_tasks(document_id,version,state) VALUES (:doc,:version,'building')
            RETURNING id
        """), args)

    ordinal = await db.scalar(text("""
        SELECT coalesce(max(ordinal)+1,0) FROM project_index_chunks WHERE task_id=:task
    """), args)
    records = [{"task": args["task"], "ordinal": ordinal + i, "heading": chunks[body], "body": body}
               for i, body in enumerate(body for body in chunks if body in missing)]
    statement = text("""
        INSERT INTO project_index_chunks(task_id,ordinal,heading,content)
        VALUES (:task,:ordinal,:heading,:body)
    """)
    for start in range(0, len(records), 256):
        await db.execute(statement, records[start:start + 256])
    await db.execute(text("""
        UPDATE project_index_tasks SET state='building',
            whole_document=whole_document OR :whole_document,
            attempts=CASE WHEN state='building' THEN attempts ELSE 0 END,
            published=CASE WHEN state='building' THEN published ELSE false END,
            available_at=CASE WHEN state='building' THEN available_at ELSE now() END
        WHERE id=:task
    """), {**args, "whole_document": whole_document})
    await db.commit()
    return {"status": "indexing", "queued_chunks": len(records),
            "estimated_cost_cny": str(cost), "matches": []}
