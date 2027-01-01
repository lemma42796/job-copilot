"""Application settings (pydantic-settings)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Anchor `.env` to monorepo root so launching uvicorn from any subdirectory
# (apps/api vs project root) loads the same file. Layout:
# apps/api/src/jobcopilot_api/settings.py → parents[4] = monorepo root
_PROJECT_ROOT = Path(__file__).resolve().parents[4]
PROJECT_ROOT = _PROJECT_ROOT


class QuotaGroup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    models: list[Annotated[str, Field(min_length=1, pattern=r"^\S+$")]] = Field(min_length=1)
    rpm: PositiveInt | None = None
    tpm: PositiveInt | None = None
    concurrency: PositiveInt | None = None

    @model_validator(mode="after")
    def require_limit(self) -> "QuotaGroup":
        if not (self.rpm or self.tpm or self.concurrency):
            raise ValueError("Each quota group needs at least one limit")
        return self


GroupName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+$")]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        env_prefix="JOBCOPILOT_",
        extra="ignore",
    )

    env: str = Field(default="dev", description="dev | prod | test")
    api_host: str = Field(default="0.0.0.0")
    api_port: int = Field(default=8000)

    cors_allow_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ],
    )

    database_url: str = Field(
        default="postgresql+asyncpg://jobcopilot:jobcopilot@localhost:5432/jobcopilot",
    )

    dashscope_store_responses: bool = True
    dashscope_api_key: str = Field(default="")
    deepseek_api_key: str = Field(default="", repr=False)
    dashscope_api_host: str = Field(default="")
    llm_provider: str = Field(default="dashscope")

    # 压测专用 stub 上游(loadtest/,P8):上游在压测中是常量不是变量 ——
    # 固定延迟、固定并发上限(超限排队不报错)、永远返回合法响应。
    stub_latency_s: float = Field(default=2.0, ge=0)
    stub_max_concurrency: int = Field(default=450, ge=1)
    stub_project_chat_loadtest: bool = Field(default=False)

    # S21 4-B: response cache 默认开 — dogfood/评测命中率 70%+,直接降一个数量级
    # 成本。需要每次都走真 LLM(prompt 调试 / token 流式)时设 false 关掉。
    llm_cache_enabled: bool = Field(default=True)

    # 同一进程内的文本生成和向量化请求共享并发上限。
    project_max_model_steps: int = Field(default=16, ge=1)
    project_max_tool_calls: int = Field(default=32, ge=1)
    project_max_cost_cny: Decimal = Field(default=Decimal("2.00"), gt=0)
    project_redis_url: str = ""
    llm_redis_url: str = ""
    llm_quota_account: str = Field(default="default", pattern=r"^[A-Za-z0-9_-]+$")
    llm_quota_groups: dict[GroupName, QuotaGroup] = Field(default_factory=lambda: {
        "qwen": QuotaGroup(models=["qwen3.8-flash"], tpm=5_000_000),
        "deepseek": QuotaGroup(models=["deepseek-flash"], concurrency=2250),
    })
    llm_quota_lease_seconds: int = Field(default=60, ge=3)
    # 未配置分组的模型沿用各自独立的旧桶。
    llm_tpm: int = Field(default=5_000_000, ge=1)
    llm_rpm: int = Field(default=600, ge=1)
    llm_warmup_seconds: float = Field(default=30, ge=0)
    llm_wait_seconds: float = Field(default=90, gt=0)
    llm_max_concurrency: int = Field(default=32, ge=1)

    # Query embedding cache 专用守门。评测脚本默认打开 cache-only,避免重复
    # 跑 smoke 时继续请求 embedding provider;产品链路默认允许 miss 后实时计算。
    query_embedding_cache_only: bool = Field(default=False)

    # Local filesystem root that corresponds to logical `notes/`.
    # Empty = dev auto-detects test-notes/llm-notes when present, otherwise
    # falls back to <project>/notes. Used only for generated recall markdown.
    notes_fs_root: str = Field(default="")

    # Langfuse 三件套(M0 v2)— SDK 走 LANGFUSE_* 命名,本项目走 JOBCOPILOT_ 前缀,
    # main.py 启动时把字段镜像到 os.environ 给 SDK 用。public_key 留空 = noop 模式
    # (dev 不污染主 trace project,详见 README / AGENTS.md)。
    langfuse_host: str = Field(default="")
    langfuse_public_key: str = Field(default="")
    langfuse_secret_key: str = Field(default="")

    # ---------- P0 认证 ----------

    # 令牌 HMAC 签名密钥。留空 = 认证链路直接 401,避免"空密钥可伪造令牌"。
    auth_secret: str = Field(default="")
    auth_token_ttl_seconds: int = Field(default=7 * 24 * 3600, ge=60)

    # ---------- P1 余额 ----------

    # 注册即发放的模拟赠额(CNY)。0 = 不发,用户必须先充值。
    billing_signup_grant_cny: Decimal = Field(default=Decimal("0"))

    # ---------- P2 连接池 ----------

    # 单进程 40 条连接(20 + 20)。校验:API 进程数 × 40 + worker 副本数 ×
    # worker 池大小 必须小于 PostgreSQL max_connections(默认 100)。
    db_pool_size: int = Field(default=20, ge=1)
    db_max_overflow: int = Field(default=20, ge=0)
    db_pool_timeout_s: float = Field(default=30.0, gt=0)
    db_pool_recycle_s: int = Field(default=1800, ge=-1)

    # ---------- P3 / P4 任务与队列 ----------

    rabbitmq_url: str = Field(default="amqp://jobcopilot:jobcopilot@127.0.0.1:5672/", min_length=1)
    rabbitmq_fallback_hosts: list[str] = Field(default_factory=list)
    rabbitmq_queue_type: Literal["classic", "quorum"] = "classic"
    job_queue_name: str = Field(default="jobcopilot.jobs")
    job_poll_interval_s: float = Field(default=1.0, gt=0)
    job_worker_concurrency: int = Field(default=450, ge=1)
    job_sse_idle_timeout_s: float = Field(default=900.0, gt=0)

    # ---------- P6 减少上游调用 ----------

    # 语义缓存近似命中。缓存按 user_id 隔离,跨用户不共享(笔记内容私有)。
    llm_semantic_cache_enabled: bool = Field(default=False)
    llm_semantic_cache_min_similarity: float = Field(default=0.97, ge=0.0, le=1.0)
    llm_semantic_cache_candidates: int = Field(default=20, ge=1)

    project_index_concurrency: int = Field(default=1, ge=1)

    # ---------- P7 过载保护 ----------

    # 项目对话排队、运行和暂停中任务合计达到水位 → 提交接口直接 503 + Retry-After。
    queue_high_watermark: int = Field(default=2250, ge=1)
    queue_retry_after_seconds: int = Field(default=30, ge=1)

    # 上游连续 429 达阈值 → 熔断,期间不再发送(现有 tenacity 重试在过载
    # 时会放大压力,必须有熔断兜底)。
    upstream_breaker_threshold: int = Field(default=8, ge=1)
    upstream_breaker_cooldown_s: float = Field(default=20.0, gt=0)

    @field_validator("llm_quota_groups")
    @classmethod
    def unique_membership(cls, groups: dict[str, QuotaGroup]) -> dict[str, QuotaGroup]:
        seen = set()
        for group in groups.values():
            for model in group.models:
                if model in seen:
                    raise ValueError(f"Duplicate quota membership for {model}")
                seen.add(model)
        return groups

    @property
    def dashscope_origin(self) -> str:
        host = self.dashscope_api_host.strip() or "dashscope.aliyuncs.com"
        return f"https://{host}"

    @property
    def dashscope_openai_base_url(self) -> str:
        return f"{self.dashscope_origin}/compatible-mode/v1"


settings = Settings()
