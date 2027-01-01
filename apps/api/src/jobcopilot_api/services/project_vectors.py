"""按项目、文件或小节复用当前文档版本的向量并补建缺失片段。"""
import json
import math
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.embedder import get_embedder
from jobcopilot_api.infra.project_text_pool import PROJECT_TEXT_POOL_MIN_CHARS, ProjectTextPool
from jobcopilot_api.llm.breaker import UpstreamCircuitOpenError
from jobcopilot_api.llm.embedders import EMBED_DIMENSIONS, embed_cost_for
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
from jobcopilot_api.services.retrieval import lexical_rank


@dataclass
class SearchDocument:
    doc: int
    version: int
    name: str
    chunks: dict[str, str]


@dataclass
class SearchScope:
    project: int
    owner: int
    revision: int
    documents: dict[int, SearchDocument]
    lexical: list[str]

    def params(self) -> dict:
        return {"project": self.project, "owner": self.owner, "revision": self.revision,
                "docs": list(self.documents), "versions": [d.version for d in self.documents.values()],
                "names": [d.name for d in self.documents.values()]}

    async def check_current(self, db: AsyncSession, *, lock: bool = False) -> None:
        rows = await db.scalars(text("""
            SELECT d.id FROM projects p JOIN project_documents d ON d.project_id=p.id
            JOIN unnest(CAST(:docs AS bigint[]), CAST(:versions AS int[]), CAST(:names AS text[])) AS wanted(id,version,name)
                ON wanted.id=d.id AND wanted.version=d.version AND wanted.name=d.name
            WHERE p.id=:project AND p.user_id=:owner AND p.revision=:revision
            ORDER BY d.id
        """ + (" FOR SHARE OF d" if lock else "")), self.params())
        if len(rows.all()) != len(self.documents):
            raise HTTPException(409, "项目资料已更新，请重新发送")


def _prepare_documents(rows, heading: str | None, query: str | None):
    documents = {}
    bodies = {}
    for doc, version, name, source in rows:
        chunks, error = _prepare_search_chunks(source, heading)
        if error:
            return {}, [], error
        if chunks:
            documents[doc] = SearchDocument(doc, version, name, chunks)
            bodies.update(chunks)
    return documents, lexical_rank(query, bodies) if query else [], None


def _prepare_search_chunks(source: str, heading: str | None) -> tuple[dict[str, str], dict | None]:
    prefix: tuple[str, ...] = ()
    if heading:
        sections = find_sections(source, heading)
        if len(sections) != 1:
            return {}, {"status": "section_not_found" if not sections else "ambiguous_section",
                        "headings": [" / ".join(s.path) for s in sections], "matches": []}
        section = sections[0]
        source = source[section.start:section.end]
        prefix = section.path[:-1]

    # 相同原文片段共享向量，全文与小节请求可以复用同一版本已建立的结果。
    chunks: dict[str, str] = {}
    for part in split_markdown([], source):
        for start in range(0, len(part.content), 2000):
            chunks.setdefault(part.content[start:start + 2000], " / ".join((*prefix, *part.heading_path)))
    return chunks, None


async def semantic_search(
    db: AsyncSession, project: int, owner: int, req: SemanticSearch, *, text_pool: ProjectTextPool | None = None,
) -> dict:
    scope = await resolve_scope(db, project, owner, req, text_pool=text_pool)
    if isinstance(scope, dict):
        return scope
    return await search_vectors(db, scope, req, limit=8)


async def resolve_scope(
    db: AsyncSession, project: int, owner: int, req: SemanticSearch, *,
    text_pool: ProjectTextPool | None, revision: int | None = None, hybrid: bool = False,
) -> SearchScope | dict:
    await check_owner(db, project, owner)
    args: dict = {"project": project, "owner": owner, "name": req.name}
    if not req.name and not req.heading and not hybrid:
        return {"status": "scope_required", "matches": []}
    if not req.name and req.heading:
        result = await db.execute(text("SELECT d.name,d.content,p.revision " + OWNED_DOCUMENTS), args)
        documents = result.mappings().all()
        if documents and revision is not None and documents[0]["revision"] != revision:
            raise HTTPException(409, "项目资料已更新，请重新发送")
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
    sql = "SELECT d.id,d.version,d.name,d.content,p.revision " + OWNED_DOCUMENTS
    if args["name"]:
        sql += " AND d.name=:name"
    rows = (await db.execute(text(sql + " ORDER BY d.id"), args)).all()
    if not rows:
        return {"status": "file_not_found" if args["name"] else "empty_scope", "matches": []}
    current = rows[0].revision
    if revision is not None and current != revision:
        raise HTTPException(409, "项目资料已更新，请重新发送")
    sources = [tuple(row[:4]) for row in rows]
    query = req.query if hybrid else None
    if text_pool is not None and sum(len(row.content) for row in rows) >= PROJECT_TEXT_POOL_MIN_CHARS:
        await db.commit()
        documents, lexical, error = await text_pool.run(_prepare_documents, sources, req.heading, query)
    else:
        documents, lexical, error = _prepare_documents(sources, req.heading, query)
    if error:
        return error
    if not documents:
        return {"status": "empty_scope", "matches": []}
    scope = SearchScope(project, owner, current, documents, lexical)
    await scope.check_current(db, lock=True)
    return scope


async def search_vectors(db: AsyncSession, scope: SearchScope, req: SemanticSearch, *, limit: int) -> dict:
    args = scope.params()
    # 同一账号的入队请求串行做余额预估，避免不同项目同时承诺同一余额。
    await db.execute(text("""
        SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))
    """), {"lock_key": f"project-embedding:{scope.owner}"})
    # 区分尚无任务和后台正在处理的任务，避免等待模型调用或重复创建任务。
    tasks = dict((await db.execute(text("""
        SELECT t.document_id,t.id FROM project_index_tasks t
        JOIN project_documents d ON d.id=t.document_id AND d.version=t.version
        WHERE d.id=ANY(CAST(:docs AS bigint[]))
    """), args)).tuples().all())
    task_ids = list(tasks.values())
    locked = set((await db.scalars(text("""
        SELECT id FROM project_index_tasks WHERE id=ANY(CAST(:tasks AS bigint[]))
        ORDER BY id FOR UPDATE SKIP LOCKED
    """), {"tasks": task_ids})).all())
    known = {doc: {} for doc in scope.documents}
    if locked:
        filters = {"tasks": list(locked)}
        sql = """
            SELECT t.document_id,c.ordinal,c.content,c.embedding IS NOT NULL AS ready
            FROM project_index_chunks c JOIN project_index_tasks t ON t.id=c.task_id
            WHERE c.task_id=ANY(CAST(:tasks AS bigint[]))
        """
        if req.heading:
            sql += " AND c.content=ANY(CAST(:contents AS text[]))"
            filters["contents"] = list(next(iter(scope.documents.values())).chunks)
        rows = await db.execute(text(sql + " ORDER BY c.task_id,c.ordinal"), filters)
        for doc, ordinal, body, ready in rows:
            if body not in known[doc] or known[doc][body] is None:
                known[doc][body] = ordinal if ready else None

    pending = len(locked) != len(tasks)
    missing = {}
    selected = {}
    for doc, document in scope.documents.items():
        if doc in tasks and tasks[doc] not in locked:
            continue
        for body in document.chunks:
            if body not in known[doc]:
                missing.setdefault(doc, []).append(body)
            elif known[doc][body] is None:
                pending = True
            else:
                # 跨文件同文只占一个召回名额，按文档 ID 固定出处。
                selected.setdefault(body, (tasks[doc], known[doc][body]))
    if req.heading is None and locked:
        complete = locked - {tasks[d] for d in missing if d in tasks}
        await db.execute(text("""
            UPDATE project_index_tasks SET whole_document=true
            WHERE id=ANY(CAST(:tasks AS bigint[])) AND NOT whole_document
        """), {"tasks": list(complete)})
    if missing:
        return await enqueue_missing(db, scope, tasks, missing, whole_document=req.heading is None)
    if pending:
        return {"status": "indexing", "matches": []}
    await db.commit()  # 查询向量走已有的余额闸门与缓存，调用上游时释放锁。
    try:
        vector = await embed_query_cached(req.query, user_id=scope.owner)
        if (not vector.vectors or len(vector.vectors[0]) != EMBED_DIMENSIONS
                or not all(math.isfinite(x) for x in vector.vectors[0])):
            return {"status": "unavailable", "matches": []}
    except InsufficientBalanceError:
        return {"status": "insufficient_balance", "matches": []}
    except (LLMError, UpstreamCircuitOpenError,
            QueryEmbeddingCacheMissError, TimeoutError, TypeError, ValueError):
        return {"status": "unavailable", "matches": []}
    result = await db.execute(text("""
        SELECT d.id AS document_id,d.name,d.version,c.ordinal,c.content AS excerpt
        FROM project_documents d JOIN projects p ON p.id=d.project_id
        JOIN project_index_tasks t ON t.document_id=d.id AND t.version=d.version
        JOIN project_index_chunks c ON c.task_id=t.id
        JOIN unnest(CAST(:tasks AS bigint[]), CAST(:ordinals AS int[])) AS wanted(task_id,ordinal)
            ON wanted.task_id=c.task_id AND wanted.ordinal=c.ordinal
        WHERE d.project_id=:project AND p.user_id=:owner AND p.revision=:revision AND c.embedding IS NOT NULL
        ORDER BY c.embedding <=> CAST(:vector AS vector),d.id,c.ordinal LIMIT :limit
    """), {**args, "limit": limit, "vector": json.dumps(vector.vectors[0]),
           "tasks": [t for t, _ in selected.values()], "ordinals": [i for _, i in selected.values()]})
    return {"status": "ready", "matches": [
        {**row, "heading": scope.documents[row["document_id"]].chunks[row["excerpt"]]} for row in result.mappings()
    ]}


async def enqueue_missing(db, scope: SearchScope, tasks, missing, *, whole_document: bool) -> dict:
    args = scope.params()
    try:
        model = get_embedder().model
    except ValueError:
        return {"status": "unavailable", "matches": []}

    # UTF-8 字节数作为保守的 token 估计，已排队未完成的片段也占用预算。
    new_tokens = sum(len(body.encode()) for bodies in missing.values() for body in bodies)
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

    new_docs = [doc for doc in missing if doc not in tasks]
    if new_docs:
        created = await db.execute(text("""
            INSERT INTO project_index_tasks(document_id,version,state)
            SELECT id,version,'building' FROM project_documents WHERE id=ANY(CAST(:docs AS bigint[]))
            RETURNING document_id,id
        """), {"docs": new_docs})
        tasks.update(created.tuples().all())

    offsets = dict((await db.execute(text("""
        SELECT task_id,max(ordinal)+1 FROM project_index_chunks
        WHERE task_id=ANY(CAST(:tasks AS bigint[])) GROUP BY task_id
    """), {"tasks": [tasks[doc] for doc in missing]})).tuples().all())
    records = [
        {"task": tasks[doc], "ordinal": offsets.get(tasks[doc], 0) + i,
         "heading": scope.documents[doc].chunks[body], "body": body}
        for doc, bodies in missing.items() for i, body in enumerate(bodies)
    ]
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
        WHERE id=ANY(CAST(:tasks AS bigint[]))
    """), {"tasks": [tasks[doc] for doc in missing], "whole_document": whole_document})
    await db.commit()
    return {"status": "indexing", "queued_chunks": len(records),
            "estimated_cost_cny": str(cost), "matches": []}
