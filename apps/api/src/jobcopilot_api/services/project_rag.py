"""项目对话的单查询混合检索工具。"""
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.infra.project_text_pool import ProjectTextPool
from jobcopilot_api.services.project_search import SemanticSearch
from jobcopilot_api.services.project_vectors import resolve_scope, search_vectors
from jobcopilot_api.services.reranker import rerank
from jobcopilot_api.services.retrieval import RESULT_LIMIT, ROUTE_LIMIT, fuse


async def rag_search(
    db: AsyncSession, project: int, owner: int, req: SemanticSearch, *,
    rerank_partial: bool = True, revision: int | None = None, text_pool: ProjectTextPool | None = None,
) -> dict:
    scope = await resolve_scope(db, project, owner, req, revision=revision, text_pool=text_pool, hybrid=True)
    if isinstance(scope, dict):
        return scope
    vector = await search_vectors(db, scope, req, limit=ROUTE_LIMIT)
    await scope.check_current(db)
    await db.commit()  # 不带着索引任务锁或数据库连接等待精排。
    semantic = [row["excerpt"] for row in vector["matches"]]
    candidates = fuse(scope.lexical, semantic)
    if not candidates:
        return vector

    ranking = "rrf"
    if len(candidates) > 1 and (vector["status"] == "ready" or
                                (rerank_partial and vector["status"] == "indexing")):
        order = await rerank(req.query, candidates, owner=owner, project=project)
        if order is not None:
            candidates = [candidates[i] for i in order]
            ranking = "rerank"
        await scope.check_current(db)

    sources = {}
    wanted = set(candidates[:RESULT_LIMIT])
    for document in scope.documents.values():
        for body in wanted.intersection(document.chunks):
            sources[body] = {"document_id": document.doc, "version": document.version,
                             "name": document.name, "heading": document.chunks[body]}
            wanted.remove(body)
        if not wanted:
            break
    lexical_ranks = {body: i for i, body in enumerate(scope.lexical, 1)}
    vector_ranks = {body: i for i, body in enumerate(semantic, 1)}
    return {
        "status": "ready", "vector_status": vector["status"], "ranking": ranking,
        "matches": [
            {**sources[body], "excerpt": body,
             "lexical_rank": lexical_ranks.get(body), "vector_rank": vector_ranks.get(body)}
            for body in candidates[:RESULT_LIMIT]
        ],
    }
