"""按每次实际发送的模型请求冻结资金。网络等待期间不持有数据库连接。"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from time import monotonic
from typing import Any, Protocol, TypeVar

import sqlalchemy as sa
import structlog
from fastapi import HTTPException

from jobcopilot_api.infra.db import get_sessionmaker
from jobcopilot_api.llm.errors import LLMAuthError, LLMUpstreamError
from jobcopilot_api.models.balance import CHARGE, BalanceTransaction, UserBalance
from jobcopilot_api.models.llm_call import LlmCall
from jobcopilot_api.services.billing_service import InsufficientBalanceError, get_balance

log = structlog.get_logger(__name__)
UNIT = Decimal("0.000001")


# 随 Worker 协程传播到生成、摘要、向量查询和精排。异步索引任务独立计费。
turn_budget: ContextVar[tuple[str, Decimal] | None] = ContextVar("turn_budget", default=None)


async def check_turn_budget(db, call: LlmCall, amount: Decimal) -> None:
    budget = turn_budget.get()
    if budget is None:
        return
    trace, limit = budget
    call.trace_id = trace
    # 此时已锁定账户行。新事务能看到同一回合上次冻结，包括切换 Worker 前的请求。
    prior = await db.scalar(sa.select(sa.func.coalesce(sa.func.sum(sa.case(
        (LlmCall.billing_status.in_(("reserved", "review")), LlmCall.reserved_cny),
        else_=LlmCall.cost_cny)), 0)).where(LlmCall.trace_id == trace, LlmCall.user_id == call.user_id))
    if prior + amount > limit:
        raise HTTPException(422, "本次请求预估费用超过本轮剩余预算，未提交修改")


class Usage(Protocol):
    @property
    def tokens_in(self) -> int: ...


Response = TypeVar("Response", bound=Usage)


async def reserve(call: LlmCall, estimate: Decimal) -> int:
    if call.user_id is None:
        raise ValueError("冻结资金需要用户 ID")
    amount = estimate.quantize(UNIT, rounding=ROUND_CEILING)
    if amount <= 0:
        raise ValueError(f"缺少模型计价或预估金额无效: {call.model}")
    async with get_sessionmaker().begin() as db:
        owner = await db.scalar(sa.update(UserBalance).where(
            UserBalance.user_id == call.user_id,
            UserBalance.balance_cny - UserBalance.frozen_cny >= amount,
        ).values(frozen_cny=UserBalance.frozen_cny + amount).returning(UserBalance.user_id))
        if owner is None:
            balance = await get_balance(db, call.user_id)
            raise InsufficientBalanceError("可用余额不足以预留本次模型费用", balance_cny=balance.balance_cny)
        await check_turn_budget(db, call, amount)
        call.billing_status = "reserved"
        call.reserved_cny = amount
        call.success = False
        call.cost_cny = Decimal(0)
        call.tokens_in = call.tokens_out = call.latency_ms = 0
        db.add(call)
        await db.flush()
        return call.id


async def settle(call_id: int) -> bool:
    """只有 pending 的首次结算可以修改余额。任一写入失败整个事务回滚。"""
    async with get_sessionmaker().begin() as db:
        call = await db.scalar(sa.update(LlmCall).where(
            LlmCall.id == call_id, LlmCall.billing_status == "pending",
        ).values(billing_status=sa.case((LlmCall.cost_cny > 0, "charged"), else_="released"))
            .returning(LlmCall))
        if call is None:
            return False
        cost = call.cost_cny
        remaining = UserBalance.frozen_cny - call.reserved_cny
        after = await db.scalar(sa.update(UserBalance).where(
            UserBalance.user_id == call.user_id,
            UserBalance.frozen_cny >= call.reserved_cny,
            UserBalance.balance_cny - cost >= remaining,
        ).values(balance_cny=UserBalance.balance_cny - cost, frozen_cny=remaining,
                 total_spent_cny=UserBalance.total_spent_cny + cost).returning(UserBalance.balance_cny))
        if after is None:
            # 实际费用超出预估且没有足够的可用余额。保留原冻结，充值后重试。
            log.warning("settlement_balance_shortfall", call_id=call_id)
            call.billing_status = "pending"
            return False
        if cost:
            db.add(BalanceTransaction(user_id=call.user_id, kind=CHARGE, amount_cny=-cost,
                balance_after_cny=after, channel=call.billing_channel, feature=call.feature,
                llm_call_id=call_id))
        return True


async def record_result(call_id: int, cost: Decimal | None, **usage: Any) -> None:
    if cost is not None:
        if not cost.is_finite() or cost < 0:
            raise ValueError("模型费用无效")
        usage["cost_cny"] = cost.quantize(UNIT, rounding=ROUND_HALF_UP)
    # 先独立保存已知费用，结算失败时 Worker 可以依据这行记录重试。
    async with get_sessionmaker().begin() as db:
        await db.execute(sa.update(LlmCall).where(
            LlmCall.id == call_id, LlmCall.billing_status.in_(("reserved", "review")),
        ).values(billing_status="review" if cost is None else "pending", **usage))
    if cost is not None:
        try:
            await settle(call_id)
        except Exception:
            log.exception("settlement_deferred", call_id=call_id)


async def metered(
    call: LlmCall, estimate: Decimal, send: Callable[[], Awaitable[Response]], price: Callable[[Response], Decimal],
) -> Response:
    call_id = await reserve(call, estimate)
    started = monotonic()
    try:
        result = await send()
    except (Exception, asyncio.CancelledError) as exc:
        rejected = isinstance(exc, LLMAuthError) or (
            isinstance(exc, LLMUpstreamError) and exc.upstream_status_code in (400, 401, 403, 404, 422, 429)
        )
        await record_result(call_id, Decimal(0) if rejected else None, success=False,
                            error_code=type(exc).__name__, latency_ms=int((monotonic() - started) * 1000))
        raise
    metadata = dict(call.metadata_json or {})
    if provider_id := getattr(result, "provider_id", None):
        metadata["provider_id"] = provider_id
    if transport := getattr(result, "input_transport", None):
        metadata["input_transport"] = transport
    amount = price(result) if result.tokens_in else None
    if web_usage := getattr(result, "web_usage", None):
        metadata["web_usage"] = web_usage
        if web_usage["search"] is None:
            amount = None  # 缺失收费搜索次数时保留冻结，等待账单核对。
    await record_result(call_id, amount, metadata_json=metadata,
                        success=True, tokens_in=result.tokens_in, tokens_out=getattr(result, "tokens_out", 0),
                        cached_tokens=getattr(result, "cached_tokens", 0),
                        cache_creation_input_tokens=getattr(result, "cache_creation_input_tokens", 0),
                        latency_ms=int((monotonic() - started) * 1000))
    return result


async def reconcile(call_id: int, confirmed_cost: Decimal, reference: str) -> bool:
    """运营对账入口。仅允许确认未知费用，确认未消费时传 0。"""
    if (not reference.strip() or not confirmed_cost.is_finite() or confirmed_cost < 0
            or confirmed_cost > Decimal("9999.999999") or confirmed_cost != confirmed_cost.quantize(UNIT)):
        raise ValueError("需要有效的核账凭证和非负费用")
    async with get_sessionmaker().begin() as db:
        call = await db.scalar(sa.select(LlmCall).where(
            LlmCall.id == call_id, LlmCall.billing_status == "review").with_for_update())
        if call is None:
            return False
        call.metadata_json = {**(call.metadata_json or {}), "reconciliation": reference}
        call.cost_cny = confirmed_cost.quantize(UNIT, rounding=ROUND_HALF_UP)
        call.billing_status = "pending"
    return await settle(call_id)


async def recover_forever(stop: asyncio.Event) -> None:
    cursor = 0
    while not stop.is_set():
        try:
            async with get_sessionmaker().begin() as db:
                await db.execute(sa.text("""UPDATE llm_calls SET billing_status='review'
                    WHERE billing_status='reserved' AND created_at < now() - interval '30 minutes'"""))
                ids = (await db.scalars(sa.select(LlmCall.id).where(
                    LlmCall.billing_status == "pending", LlmCall.id > cursor
                ).order_by(LlmCall.id).limit(100))).all()
            for call_id in ids:
                cursor = call_id
                try:
                    await settle(call_id)
                except Exception:
                    log.exception("settlement_retry_failed", call_id=call_id)
            if len(ids) < 100:
                cursor = 0
        except Exception:
            log.exception("settlement_scan_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=10 if not cursor else 0.5)
        except TimeoutError:
            pass
