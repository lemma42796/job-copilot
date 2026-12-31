"""百炼文本精排。只接受已截断的候选集，返回候选在原列表中的位置。"""
import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from decimal import Decimal

import httpx

from jobcopilot_api.infra.llm import get_quota, get_rerank_client
from jobcopilot_api.llm import breaker
from jobcopilot_api.llm.admission import get_llm_admission_gate
from jobcopilot_api.llm.errors import LLMUpstreamError
from jobcopilot_api.llm.usage import FEATURE_RERANK
from jobcopilot_api.models.llm_call import LlmCall
from jobcopilot_api.services.billing_service import CHANNEL_RERANK, InsufficientBalanceError
from jobcopilot_api.services.model_billing import metered
from jobcopilot_api.services.retrieval import RERANK_LIMIT, RESULT_LIMIT
from jobcopilot_api.settings import settings

log = logging.getLogger(__name__)
MODEL = "qwen3.7-text-rerank"
PRICE_PER_MILLION = Decimal("0.5")  # 百炼北京，按输入 token 计费


@dataclass(frozen=True)
class Ranking:
    indices: list[int] | None
    tokens_in: int
    provider_id: str | None


def _indices(rows: object, count: int) -> list[int] | None:
    # 不完整、重复或越界的排名不能覆盖原有 RRF 顺序。
    if not isinstance(rows, list) or len(rows) != min(count, RESULT_LIMIT):
        return None
    indices = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        index = row.get("index")
        if type(index) is not int or not 0 <= index < count or index in indices:
            return None
        indices.append(index)
    return indices


async def _request(query: str, documents: list[str]) -> Ranking:
    response = await get_rerank_client().post(
        "/compatible-api/v1/reranks",
        headers={"Authorization": f"Bearer {settings.dashscope_api_key}"},
        json={"model": MODEL, "query": query, "documents": documents,
              "top_n": min(RESULT_LIMIT, len(documents)), "return_documents": False},
    )
    if not response.is_success:
        if response.status_code == 429:
            breaker.record_rate_limited(MODEL)
        raise LLMUpstreamError("精排请求失败", status_code=response.status_code)
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("精排响应格式无效")
    usage = data.get("usage")
    tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
    if type(tokens) is not int or tokens <= 0:
        raise ValueError("精排用量缺失")
    # 排名异常但用量已知时仍须结算。
    breaker.record_success(MODEL)
    return Ranking(_indices(data.get("results"), len(documents)), tokens,
                   data.get("id") or data.get("request_id") or response.headers.get("x-request-id"))


async def rerank(query: str, documents: list[str], *, owner: int, project: int) -> list[int] | None:
    if not 1 < len(documents) <= RERANK_LIMIT:
        raise ValueError("精排候选数超出范围")
    if settings.llm_provider == "stub":
        from jobcopilot_api.llm.providers.stub import stub_upstream_call

        async with get_llm_admission_gate():
            await stub_upstream_call()
        return list(range(min(RESULT_LIMIT, len(documents))))
    if not settings.dashscope_api_key:
        return None

    # 每篇文档都要与 query 配对。预留按字节保守估计，实际结算使用返回的总量。
    estimate = (len(query.encode()) + 32) * len(documents) + sum(len(d.encode()) for d in documents)
    call = LlmCall(user_id=owner, model=MODEL, feature=FEATURE_RERANK, tier="none",
                   billing_channel=CHANNEL_RERANK, related_entity="project", related_id=project,
                   metadata_json={"doc_count": len(documents), "top_n": min(RESULT_LIMIT, len(documents))})
    try:
        breaker.check(MODEL)
        async with AsyncExitStack() as stack:
            quota = get_quota()
            gate = get_llm_admission_gate()
            reservation = None
            async with asyncio.timeout(settings.llm_wait_seconds):
                if quota is None:
                    await stack.enter_async_context(gate)
                else:
                    reservation = await quota.acquire(MODEL, (estimate + 2) // 3, stack, gate)
                    stack.push_async_callback(reservation.settle)
            try:
                result = await metered(
                    call, estimate * PRICE_PER_MILLION / 1_000_000,
                    lambda: _request(query, documents),
                    lambda r: r.tokens_in * PRICE_PER_MILLION / 1_000_000,
                )
            except InsufficientBalanceError:
                if reservation:
                    reservation.actual = 0
                raise
            if reservation:
                reservation.actual = result.tokens_in
            return result.indices
    except (TimeoutError, httpx.HTTPError, LLMUpstreamError, breaker.UpstreamCircuitOpenError,
            InsufficientBalanceError, ValueError) as exc:
        log.warning("Rerank unavailable: %s", type(exc).__name__)
        return None
