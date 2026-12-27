"""单条岗位描述的解析与管理。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from jobcopilot_api.agents.jd_parser import agent as jd_parser_agent
from jobcopilot_api.agents.jd_parser.prompts import PROMPT_VERSION as JD_PARSE_VERSION
from jobcopilot_api.errors import JobCopilotError, NotFoundError, ValidationError
from jobcopilot_api.llm.errors import LLMError
from jobcopilot_api.models.jd import Jd
from jobcopilot_api.schemas.agents.jd_parser import JdParseInput, JdParseOutput
from jobcopilot_api.schemas.jd import (
    JdCreateIn,
    JdListItemOut,
    JdListOut,
    JdOut,
    JdPatchIn,
)

JD_RAW_TEXT_MAX_LENGTH = 10_000


class JdNotFoundError(NotFoundError):
    code = "jd_not_found"
    title = "JD 不存在"


class JdParseFailedError(JobCopilotError):
    status_code = 500
    code = "jd_parse_failed"
    title = "JD 解析失败"


async def upload_jd(
    session: AsyncSession, payload: JdCreateIn, *, user_id: int
) -> JdOut:
    """上传一条文本 JD,立即解析并落库。"""
    if payload.source != "text_paste":
        raise ValidationError("M2.5 第一刀只支持 source=text_paste")

    raw_text = _normalize_raw_text(payload.raw_text)
    try:
        parse_result = await jd_parser_agent.run(
            JdParseInput(raw_text=raw_text), user_id=user_id
        )
    except LLMError as exc:
        raise JdParseFailedError(f"jd_parser 调用失败:{exc.detail}") from exc

    parsed = parse_result.parsed
    if not isinstance(parsed, JdParseOutput):
        raise JdParseFailedError("jd_parser 未返回合法 parsed payload")

    parsed_payload = _normalize_parsed_payload(parsed, raw_text)
    jd = Jd(
        user_id=user_id,
        source=payload.source,
        raw_text=raw_text,
        title=parsed_payload["title"],
        parsed_payload=parsed_payload,
        parse_model=parse_result.model,
        parse_prompt_version=JD_PARSE_VERSION,
        parse_tokens_in=parse_result.tokens_in,
        parse_tokens_out=parse_result.tokens_out,
        parse_cost_cny=parse_result.cost_cny,
    )
    session.add(jd)
    await session.flush()
    return _to_out(jd)


async def list_jds(
    session: AsyncSession,
    cursor: int | None,
    limit: int = 20,
    title: str | None = None,
    *,
    user_id: int,
) -> JdListOut:
    limit = max(1, min(limit, 100))
    title_query = title.strip() if title else ""
    stmt = (
        sa.select(Jd)
        .where(Jd.user_id == user_id)
        .where(Jd.deleted_at.is_(None))
        .order_by(Jd.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        stmt = stmt.where(Jd.id < cursor)
    if title_query:
        stmt = stmt.where(Jd.title.ilike(f"%{title_query}%"))

    rows = list((await session.execute(stmt)).scalars().all())
    has_more = len(rows) > limit
    items = [_to_list_item(jd) for jd in rows[:limit]]
    return JdListOut(
        items=items,
        next_cursor=items[-1].id if has_more and items else None,
        has_more=has_more,
    )


async def get_jd(session: AsyncSession, jd_id: int, *, user_id: int) -> JdOut:
    return _to_out(await _get_active_or_404(session, jd_id, user_id=user_id))


async def patch_jd(
    session: AsyncSession, jd_id: int, payload: JdPatchIn, *, user_id: int
) -> JdOut:
    jd = await _get_active_or_404(session, jd_id, user_id=user_id)
    if payload.title is not None:
        normalized = payload.title.strip()
        jd.title = _normalize_title(normalized, jd.raw_text)
    await session.flush()
    return _to_out(jd)


async def delete_jd(session: AsyncSession, jd_id: int, *, user_id: int) -> None:
    jd = await _get_active_or_404(session, jd_id, user_id=user_id)
    jd.deleted_at = datetime.now(timezone.utc)
    await session.flush()


async def _get_active_or_404(session: AsyncSession, jd_id: int, *, user_id: int) -> Jd:
    jd = (
        await session.execute(
            sa.select(Jd)
            .where(Jd.id == jd_id)
            .where(Jd.user_id == user_id)
            .where(Jd.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if jd is None:
        raise JdNotFoundError(f"jd {jd_id} not found")
    return jd


def _normalize_raw_text(raw_text: str) -> str:
    normalized = raw_text.strip()
    if not normalized:
        raise ValidationError("raw_text 不能为空")
    if len(normalized) > JD_RAW_TEXT_MAX_LENGTH:
        raise ValidationError(
            f"raw_text 长度 {len(normalized)} > {JD_RAW_TEXT_MAX_LENGTH}"
        )
    return normalized


def _normalize_parsed_payload(
    parsed: JdParseOutput,
    raw_text: str,
) -> dict[str, Any]:
    payload = parsed.model_dump(mode="json")
    title = (payload.get("title") or "").strip()
    payload["title"] = _normalize_title(title, raw_text)
    for key in ("responsibilities", "hard_skills", "soft_skills"):
        payload[key] = _dedupe_non_empty_strings(payload.get(key) or [])
    extras = payload.get("extras")
    payload["extras"] = extras if isinstance(extras, dict) else {}
    return payload


def _dedupe_non_empty_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        normalized = value.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


def _fallback_title(raw_text: str) -> str:
    compact = " ".join(raw_text.split())
    if not compact:
        return "未标注岗位"
    return f"{compact[:50]}(未明确岗位)"


def _normalize_title(title: str, raw_text: str) -> str:
    return (title or _fallback_title(raw_text))[:255]


def _to_out(jd: Jd) -> JdOut:
    return JdOut(
        id=jd.id,
        source=jd.source,
        title=jd.title or _fallback_title(jd.raw_text),
        raw_text=jd.raw_text,
        parsed_payload=dict(jd.parsed_payload or {}),
        parse_model=jd.parse_model,
        parse_prompt_version=jd.parse_prompt_version,
        parse_tokens_in=jd.parse_tokens_in,
        parse_tokens_out=jd.parse_tokens_out,
        parse_cost_cny=jd.parse_cost_cny,
        created_at=jd.created_at,
        updated_at=jd.updated_at,
    )


def _to_list_item(jd: Jd) -> JdListItemOut:
    parsed_payload = dict(jd.parsed_payload or {})
    hard_skills = parsed_payload.get("hard_skills") or []
    return JdListItemOut(
        id=jd.id,
        title=jd.title or _fallback_title(jd.raw_text),
        source=jd.source,
        raw_text_preview=_preview(jd.raw_text),
        hard_skills_count=len(hard_skills) if isinstance(hard_skills, list) else 0,
        created_at=jd.created_at,
    )


def _preview(raw_text: str, limit: int = 200) -> str:
    compact = " ".join(raw_text.split())
    return compact[:limit]
