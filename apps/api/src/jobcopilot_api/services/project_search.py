"""只检索当前项目已完整发布的文档版本。"""
import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.services.query_embedding_cache import embed_query_cached


async def semantic_search(db: AsyncSession, project: int, owner: int, query: str):
    scope = """FROM coach_documents d JOIN coach_projects p ON p.id=d.project_id
        JOIN coach_index_tasks t ON t.document_id=d.id AND t.version=d.version
        WHERE d.project_id=:project AND p.user_id=:owner"""
    args = {"project": project, "owner": owner}
    counts = (await db.execute(text("SELECT count(*) AS total, count(*) FILTER "
        "(WHERE t.state='ready') AS ready " + scope), args)).mappings().one()
    if not counts["ready"]:
        return {**counts, "matches": []}
    vector = await embed_query_cached(query, user_id=owner)
    result = await db.execute(text("""SELECT d.id AS document_id,d.name,t.version,c.heading,
        c.ordinal,c.content AS excerpt
        FROM coach_documents d JOIN coach_projects p ON p.id=d.project_id
        JOIN coach_index_tasks t ON t.document_id=d.id AND t.version=d.version
        JOIN coach_index_chunks c ON c.task_id=t.id
        WHERE d.project_id=:project AND p.user_id=:owner AND t.state='ready'
        ORDER BY c.embedding <=> CAST(:vector AS vector), d.id,c.ordinal LIMIT 8"""),
        {**args, "vector": json.dumps(vector.vectors[0])})
    return {**counts, "matches": [dict(r) for r in result.mappings()]}
