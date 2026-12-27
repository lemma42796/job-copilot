"""JD 库 REST IO schema(M2.5,OpenAPI / Pydantic schemas)。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

JdCreateSource = Literal["text_paste"]
JdSource = Literal["text_paste", "image_upload"]


class JdCreateIn(BaseModel):
    """JD 上传 — M2.5 第一刀先支持文本粘贴。

    截图/OCR 输入已从 M2.5 范围砍掉,只保留文本粘贴。
    """

    source: JdCreateSource = "text_paste"
    raw_text: str = Field(min_length=1, max_length=10_000)


class JdPatchIn(BaseModel):
    """JD 库里用户可改 LLM 自动抽出的 title。"""

    title: str | None = Field(default=None, max_length=255)


class JdOut(BaseModel):
    id: int
    source: JdSource
    title: str
    raw_text: str
    parsed_payload: dict[str, Any]
    parse_model: str | None = None
    parse_prompt_version: str | None = None
    parse_tokens_in: int | None = None
    parse_tokens_out: int | None = None
    parse_cost_cny: Decimal | None = None
    created_at: datetime
    updated_at: datetime


class JdListItemOut(BaseModel):
    id: int
    title: str
    source: JdSource
    raw_text_preview: str
    hard_skills_count: int
    created_at: datetime


class JdListOut(BaseModel):
    items: list[JdListItemOut]
    next_cursor: int | None = None
    has_more: bool = False
