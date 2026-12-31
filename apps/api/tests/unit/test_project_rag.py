from unittest.mock import AsyncMock

import httpx
import pytest

from jobcopilot_api.services import project_rag, reranker
from jobcopilot_api.services.project_agent import Decision
from jobcopilot_api.services.project_vectors import SearchDocument, SearchScope
from jobcopilot_api.services.retrieval import fuse, lexical_rank


def test_lexical_and_rrf_limits():
    chunks = [f"消息确认 {i}" for i in range(70)]
    assert len(lexical_rank("消息确认", chunks)) == 50
    assert lexical_rank("Redis", ["数据库", "REDIS"]) == ["REDIS"]
    assert fuse(["a", "b", "b"], ["c", "b"]) == ["b", "a", "c"]
    assert fuse(chunks, [chunks[50]]) == [chunks[0], chunks[50], *chunks[1:29]]


@pytest.mark.parametrize("rows", [
    [{"index": 0}], [{"index": 0}, {"index": 0}], [{"index": -1}, {"index": 1}],
    [{"index": 0}, {"index": 2}], [{"index": True}, {"index": 0}], None,
])
def test_invalid_ranking_falls_back(rows):
    assert reranker._indices(rows, 2) is None


@pytest.mark.parametrize("unavailable", [False, True])
async def test_rag_limits_and_fallback(monkeypatch, unavailable):
    req = Decision.model_validate({"rag_search": {"query": "消息", "name": "a.md"}}).rag_search
    lexical = [f"消息{i}" for i in range(50)]
    vector = [lexical[1], *(f"向量{i}" for i in range(49))]
    doc = SearchDocument(4, 5, "a.md", dict.fromkeys(lexical + vector, "标题"))
    scope = SearchScope(1, 2, 3, {4: doc}, lexical)
    monkeypatch.setattr(SearchScope, "check_current", AsyncMock())
    monkeypatch.setattr(project_rag, "resolve_scope", AsyncMock(return_value=scope))
    search = AsyncMock(return_value={"status": "ready", "matches": [{"excerpt": s} for s in vector]})
    monkeypatch.setattr(project_rag, "search_vectors", search)
    order = list(range(29, 21, -1))
    rank = AsyncMock(return_value=None if unavailable else order)
    monkeypatch.setattr(project_rag, "rerank", rank)
    db = AsyncMock()
    result = await project_rag.rag_search(db, 1, 2, req, revision=3)
    search.assert_awaited_once_with(db, scope, req, limit=50)
    candidates = fuse(lexical, vector)
    assert len(candidates) == 30
    assert candidates[0] == lexical[1]
    rank.assert_awaited_once_with("消息", candidates, owner=2, project=1)
    expected = candidates[:8] if unavailable else [candidates[i] for i in order]
    assert [m["excerpt"] for m in result["matches"]] == expected
    if unavailable:
        assert result["ranking"] == "rrf"
        assert result["matches"][0]["lexical_rank"] == 2
        assert result["matches"][0]["vector_rank"] == 1


async def test_rerank_timeout_settles_quota(monkeypatch):
    monkeypatch.setattr(reranker.settings, "llm_provider", "dashscope")
    monkeypatch.setattr(reranker.settings, "dashscope_api_key", "test")
    ticket = AsyncMock()
    quota = AsyncMock()
    quota.acquire.return_value = ticket
    monkeypatch.setattr(reranker, "get_quota", lambda: quota)
    monkeypatch.setattr(reranker, "metered", AsyncMock(side_effect=httpx.ReadTimeout("timeout")))
    assert await reranker.rerank("消息", ["a", "b"], owner=1, project=2) is None
    quota.acquire.assert_awaited_once()
    ticket.settle.assert_awaited_once()
