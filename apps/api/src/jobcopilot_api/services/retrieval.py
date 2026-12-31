"""在项目、文件或小节范围内按正文去重并排序。"""
from collections import Counter
from collections.abc import Iterable
from heapq import nlargest
from math import log1p

from jobcopilot_api.services.tokenize import tokenize_ngram

ROUTE_LIMIT = 50
RERANK_LIMIT = 30
RESULT_LIMIT = 8
RRF_K = 60


def lexical_rank(query: str, chunks: Iterable[str]) -> list[str]:
    """用当前范围的片段计算 BM25，无须等待后台索引或保存另一份全文。"""
    terms = set(tokenize_ngram(query))
    if not terms:
        return []
    frequency: Counter[str] = Counter()
    hits = []
    total = count = 0
    for body in chunks:
        tokens = tokenize_ngram(body)
        total += len(tokens)
        count += 1
        matches = Counter(t for t in tokens if t in terms)
        if matches:
            frequency.update(matches.keys())
            hits.append((body, len(tokens), matches))
    if not hits:
        return []
    average = total / count
    idf = {term: log1p((count - n + 0.5) / (n + 0.5)) for term, n in frequency.items()}
    k1, b = 1.2, 0.75
    scores = {}
    for body, length, matches in hits:
        norm = k1 * (1 - b + b * length / average)
        scores[body] = sum(idf[t] * tf * (k1 + 1) / (tf + norm) for t, tf in matches.items())
    return nlargest(ROUTE_LIMIT, scores, key=scores.__getitem__)


def fuse(lexical: list[str], vector: list[str]) -> list[str]:
    """同分保留首次出现顺序，每路对同一片段只计一次。"""
    scores: dict[str, float] = {}
    for route in (lexical, vector):
        for rank, body in enumerate(dict.fromkeys(route[:ROUTE_LIMIT]), 1):
            scores[body] = scores.get(body, 0.0) + 1 / (RRF_K + rank)
    return nlargest(RERANK_LIMIT, scores, key=scores.__getitem__)
