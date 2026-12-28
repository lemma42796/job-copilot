"""Embedder Protocol + Dummy + Dashscope(S8 C2)。

文本 → 1024 维向量 + tokens_in。S8 阶段不写 `llm_calls`(M2 #12 把 schema
通用化时再统一);service 层(C4)结构化日志打印 token + cost。

错误沿用 S2 LLM* 体系(同 DashscopeProvider 的映射);L1 基础重试 = 同
LLMClient 的 3 次 exp backoff,只 retry `LLMTimeoutError` / `LLMUpstreamError`。

百炼 wire 契约:OpenAI 兼容端点 `/compatible-mode/v1/embeddings`,
请求 `model + input(str|list[str]) + dimensions + encoding_format`,
响应 `data[].embedding` + `usage.total_tokens`(无 completion_tokens)。
应用侧每批最多 10 条。
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)
from tenacity.wait import wait_base

from jobcopilot_api.infra.langfuse import (
    build_async_openai_client,
    start_generation,
)
from jobcopilot_api.llm.errors import LLMAuthError, LLMTimeoutError, LLMUpstreamError
from jobcopilot_api.settings import settings

# ---------- 常量 ----------

EMBED_DIMENSIONS = 1024
EMBED_BATCH_LIMIT = 10
DEFAULT_EMBED_MODEL = "qwen3.7-text-embedding"
DEFAULT_DUMMY_MODEL = "dummy-embed-v0"

# 百炼 embedding 实时单价(CNY / 1M input tokens)。Batch 价是其一半,M2 接 batch 时再补。
EMBED_PRICE_PER_MILLION: dict[str, Decimal] = {
    "qwen3.7-text-embedding": Decimal("0.5"),  # 华北2（北京）
    "text-embedding-v4": Decimal("0.5"),  # 0.0005 元 / 千 tokens
    "text-embedding-v3": Decimal("0.7"),  # 0.0007 元 / 千 tokens
}


def embed_cost_for(*, model: str, tokens_in: int) -> Decimal:
    """CNY 成本。模型不在表中返回 0(同 chat pricing 的容错)。"""
    rate = EMBED_PRICE_PER_MILLION.get(model)
    if rate is None:
        return Decimal("0")
    return Decimal(tokens_in) * rate / Decimal("1000000")


# ---------- 结果 ----------


@dataclass(frozen=True)
class EmbeddingResult:
    vectors: list[list[float]]  # parallel to input texts
    tokens_in: int  # `usage.total_tokens`(embedding 无 completion_tokens)
    model: str
    cost_cny: Decimal
    provider_id: str | None = None


# ---------- Protocol ----------


class Embedder(Protocol):
    """Service 层只看这个;C4 通过它把 chunk 文本批量转成向量。"""

    @property
    def model(self) -> str: ...

    async def embed(self, texts: list[str]) -> EmbeddingResult: ...


# ---------- Dummy ----------


def _hash_to_unit_vector(text: str, dim: int) -> list[float]:
    """sha256 链 → dim 个 float32-范围数 → L2 归一化到单位向量。

    确定性:同输入同向量,可在测试里 freeze。无碰撞保证(sha256 输出
    分布均匀,1024 维相同的概率 ≈ 0)。
    """
    seed = text.encode("utf-8")
    raw = b""
    counter = 0
    needed = dim * 4
    while len(raw) < needed:
        raw += hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
        counter += 1
    raw = raw[:needed]

    floats = [
        int.from_bytes(raw[i * 4 : (i + 1) * 4], "big", signed=True) / (1 << 31) for i in range(dim)
    ]
    norm = math.sqrt(sum(x * x for x in floats))
    if norm == 0:  # pragma: no cover - 32 字节全零的概率 ≈ 0
        return floats
    return [x / norm for x in floats]


class DummyEmbedder:
    """Hash-based embedder for tests + offline runs(STATUS.md S8 已锁规则)。"""

    def __init__(
        self,
        *,
        model: str = DEFAULT_DUMMY_MODEL,
        dimensions: int = EMBED_DIMENSIONS,
    ) -> None:
        self._model = model
        self._dim = dimensions

    @property
    def model(self) -> str:
        return self._model

    @property
    def dimensions(self) -> int:
        return self._dim

    async def embed(self, texts: list[str]) -> EmbeddingResult:
        if len(texts) > EMBED_BATCH_LIMIT:
            raise ValueError(f"batch size {len(texts)} > {EMBED_BATCH_LIMIT}; chunk 上游应预切")
        if not texts:
            return EmbeddingResult(
                vectors=[], tokens_in=0, model=self._model, cost_cny=Decimal("0")
            )
        vectors = [_hash_to_unit_vector(t, self._dim) for t in texts]
        # 只是给 service 层一个 deterministic 数字,不是真 token 计数
        tokens = sum(len(t) for t in texts)
        return EmbeddingResult(
            vectors=vectors,
            tokens_in=tokens,
            model=self._model,
            cost_cny=Decimal("0"),
        )


class StubEmbedder:
    """压测专用 stub embedding(P8):hash 向量 + 固定延迟 / 固定并发上限。

    向量算法与 DummyEmbedder 同源(确定性 hash,无语义),但每次调用
    占用 stub 上游并发位并模拟 `stub_latency_s` 延迟,让 embedding
    链路的吞吐与队列行为可测。零网络、零真实 token。
    """

    def __init__(
        self,
        *,
        model: str = "stub-embed-v0",
        dimensions: int = EMBED_DIMENSIONS,
    ) -> None:
        self._model = model
        self._dim = dimensions

    @property
    def model(self) -> str:
        return self._model

    @property
    def dimensions(self) -> int:
        return self._dim

    async def embed(self, texts: list[str]) -> EmbeddingResult:
        from jobcopilot_api.llm.providers.stub import stub_upstream_call

        if len(texts) > EMBED_BATCH_LIMIT:
            raise ValueError(f"batch size {len(texts)} > {EMBED_BATCH_LIMIT}; chunk 上游应预切")
        if not texts:
            return EmbeddingResult(
                vectors=[], tokens_in=0, model=self._model, cost_cny=Decimal("0")
            )
        await stub_upstream_call()
        vectors = [_hash_to_unit_vector(t, self._dim) for t in texts]
        tokens = sum(len(t) for t in texts)
        return EmbeddingResult(
            vectors=vectors,
            tokens_in=tokens,
            model=self._model,
            cost_cny=Decimal("0"),
        )


# ---------- Dashscope ----------


DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_WAIT: wait_base = wait_exponential(multiplier=0.5, max=4) + wait_random(0, 0.5)


class DashscopeEmbedder:
    """百炼 OpenAI-compat embedding 客户端。

    错误映射、retry 配置与 `DashscopeProvider` 对齐,只是 endpoint
    走 `embeddings` 而非 `chat.completions`。
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_EMBED_MODEL,
        dimensions: int = EMBED_DIMENSIONS,
        base_url: str | None = None,
        timeout_s: float = 30.0,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_wait: wait_base = DEFAULT_RETRY_WAIT,
        client: Any | None = None,
    ) -> None:
        if not api_key and client is None:
            raise ValueError("DashscopeEmbedder requires a non-empty api_key")
        if base_url is None:
            base_url = settings.dashscope_openai_base_url
        self._client = client or build_async_openai_client(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
        )
        self._model = model
        self._dim = dimensions
        self._timeout_s = timeout_s
        self._retry_attempts = retry_attempts
        self._retry_wait = retry_wait

    @property
    def model(self) -> str:
        return self._model

    @property
    def dimensions(self) -> int:
        return self._dim

    async def embed(self, texts: list[str], *, user_id: int | None = None) -> EmbeddingResult:
        if len(texts) > EMBED_BATCH_LIMIT:
            raise ValueError(f"batch size {len(texts)} > {EMBED_BATCH_LIMIT}; chunk 上游应预切")
        if not texts:
            return EmbeddingResult(
                vectors=[], tokens_in=0, model=self._model, cost_cny=Decimal("0")
            )

        result: EmbeddingResult | None = None
        async for attempt in AsyncRetrying(
            retry=retry_if_exception_type((LLMTimeoutError, LLMUpstreamError)),
            stop=stop_after_attempt(self._retry_attempts),
            wait=self._retry_wait,
            reraise=True,
        ):
            with attempt:
                if user_id is None:
                    result = await self._call(texts)
                else:
                    from jobcopilot_api.models.llm_call import LlmCall
                    from jobcopilot_api.services.model_billing import metered

                    estimate = embed_cost_for(model=self.model, tokens_in=sum(len(t.encode()) + 8 for t in texts))
                    call = LlmCall(user_id=user_id, model=self.model, tier="none", feature="embedding",
                                   billing_channel="embedding", metadata_json={"batch_size": len(texts)})
                    result = await metered(call, estimate, lambda: self._call(texts), lambda r: r.cost_cny)
        assert result is not None  # tenacity reraise=True 保证执行到这里 result 已赋值
        return result

    async def _call(self, texts: list[str]) -> EmbeddingResult:
        # Langfuse 2.x 的 OpenAI auto-instrument 不覆盖 embeddings.create。
        # 无 Langfuse key 时 start_generation 返回 no-op,避免 CLI 评测脚本
        # 因 disabled SDK background threads 卡在解释器退出阶段。
        generation = start_generation(
            name="embedder",
            model=self._model,
            input=texts,
            metadata={"dimensions": self._dim, "batch_size": len(texts)},
        )
        try:
            resp = await self._client.embeddings.create(
                model=self._model,
                input=texts,
                dimensions=self._dim,
                encoding_format="float",
                timeout=self._timeout_s,
            )
        except (APITimeoutError, APIConnectionError) as e:
            generation.end(level="ERROR", status_message=f"timeout: {e}")
            raise LLMTimeoutError(str(e)) from e
        except RateLimitError as e:
            generation.end(level="ERROR", status_message=f"rate_limit: {e}")
            raise LLMUpstreamError(str(e), status_code=429) from e
        except InternalServerError as e:
            generation.end(level="ERROR", status_message=f"upstream_5xx: {e}")
            raise LLMUpstreamError(str(e), status_code=e.status_code or 500) from e
        except (
            AuthenticationError,
            PermissionDeniedError,
            BadRequestError,
            NotFoundError,
            UnprocessableEntityError,
        ) as e:
            generation.end(level="ERROR", status_message=f"auth: {e}")
            raise LLMAuthError(str(e)) from e
        except APIStatusError as e:
            generation.end(level="ERROR", status_message=f"status_{e.status_code}: {e}")
            status = e.status_code or 0
            if status >= 500 or status == 429:
                raise LLMUpstreamError(str(e), status_code=status) from e
            raise LLMAuthError(str(e)) from e

        vectors = [list(d.embedding) for d in resp.data]
        tokens_in = int(resp.usage.total_tokens) if resp.usage is not None else 0
        cost = embed_cost_for(model=self._model, tokens_in=tokens_in)
        generation.end(
            output=f"{len(vectors)} vectors × {self._dim}d",
            usage={"input": tokens_in, "output": 0, "total": tokens_in, "unit": "TOKENS"},
            metadata={"cost_cny": str(cost)},
        )
        return EmbeddingResult(
            vectors=vectors,
            tokens_in=tokens_in,
            model=self._model,
            cost_cny=cost,
            provider_id=getattr(resp, "id", None) or getattr(resp, "_request_id", None),
        )
