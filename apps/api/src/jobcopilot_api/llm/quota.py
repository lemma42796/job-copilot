"""Per-account text model admission. All timestamps in the script are milliseconds."""
import asyncio
import logging
import math
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from uuid import uuid4

from redis.exceptions import RedisError

from jobcopilot_api.infra.redis_client import redis_client
from jobcopilot_api.settings import QuotaGroup, settings

log = logging.getLogger(__name__)

# A pending key ties a settlement to exactly one successful reservation.
# Redis TIME avoids clock skew between workers. Integrate the warm-up ramp
# instead of applying the final rate to the entire elapsed interval.
_SCRIPT = """
local bucket, pending, leases = KEYS[1], KEYS[2], KEYS[3]
local op, amount = ARGV[1], tonumber(ARGV[2])
local cap, warm, gap = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local slots, ttl = tonumber(ARGV[6]), tonumber(ARGV[7])
local clock = redis.call('TIME')
local now = clock[1]*1000 + math.floor(clock[2]/1000)

if slots > 0 then
    redis.call('ZREMRANGEBYSCORE', leases, '-inf', now)
end
local function extend()
    redis.call('ZADD', leases, now+ttl, pending)
    redis.call('PEXPIRE', leases, ttl)
    return 0
end
if op == 'renew' then
    -- Never recreate a released or expired lease.
    if not redis.call('ZSCORE', leases, pending) then return -1 end
    return extend()
end
if op == 'settle' then
    if slots > 0 then redis.call('ZREM', leases, pending) end
    if redis.call('DEL', pending) == 0 or cap == 0 then return 0 end
elseif redis.call('EXISTS', pending) == 1 then
    -- The first grant may have succeeded despite a lost Redis reply.
    if slots == 0 then return 0 end
    if redis.call('ZSCORE', leases, pending) then return extend() end
    return -1
end

local wait, balance, last = 0, 0, now
if cap > 0 then
    local state = redis.call('HMGET', bucket, 'start','last','balance')
    local start = tonumber(state[1]) or now
    last = tonumber(state[2]) or now
    if not state[1] then
        redis.call('HSET', bucket, 'start',start,'last',last)
    end
    local function area(t)
        if t < warm then return t*t/(2*warm) end
        return t-warm/2
    end
    local rate = cap/60000
    balance = math.min(cap, (tonumber(state[3]) or 0)
        + rate*(area(math.max(now,last)-start)-area(last-start)))
    if op == 'settle' then
        redis.call('HSET', bucket, 'last',math.max(now,last),'balance',math.min(cap, balance-amount))
        return 0
    end
    wait = math.max(0, (amount-balance)/rate)
end
if gap > 0 then
    local next_send = tonumber(redis.call('HGET', bucket, 'next')) or 0
    wait = math.max(wait, next_send-now)
end
if slots > 0 and redis.call('ZCARD', leases) >= slots then
    wait = math.max(wait, 100)
end
if wait > 0 then return math.ceil(wait) end

-- No capacity is consumed until every configured limit admits this request.
if slots > 0 then extend() end
if cap > 0 then
    redis.call('HSET', bucket, 'last',math.max(now,last),'balance',balance-amount)
end
if gap > 0 then redis.call('HSET', bucket, 'next', now+gap) end
redis.call('SET', pending, 1, 'EX', 86400)
return 0
"""


class Quota:
    def __init__(self) -> None:
        self.redis = redis_client(settings.llm_redis_url, timeout=0.3)
        self.script = self.redis.register_script(_SCRIPT)
        self.retry_at = 0.0
        self.account = settings.llm_quota_account
        self.lease_seconds = settings.llm_quota_lease_seconds
        self.groups: dict[str, QuotaGroup] = {}
        self.keys: dict[str, str] = {}
        for name, group in settings.llm_quota_groups.items():
            key = f"jc:quota:{{{self.account}:group:{name}}}"
            self.groups[key] = group
            for model in group.models:
                self.keys[model] = key

    async def run(self, key: str, ticket: str, op: str, amount: int) -> float:
        group = self.groups.get(key)
        rpm = group.rpm if group else settings.llm_rpm
        tpm = group.tpm if group else settings.llm_tpm
        slots = group.concurrency if group else None
        ms = await self.script(
            keys=[key, ticket, key + ":leases"],
            args=[op, amount, tpm or 0, settings.llm_warmup_seconds * 1000,
                  math.ceil(60000 / rpm) if rpm else 0, slots or 0, self.lease_seconds * 1000],
        )
        return int(ms) / 1000

    async def acquire(
        self, model: str, amount: int, stack: AsyncExitStack, gate: asyncio.Semaphore | None
    ) -> "Reservation":
        key = self.keys.get(model, f"jc:quota:{{{self.account}:{model}}}")
        group = self.groups.get(key)
        tpm = group.tpm if group else settings.llm_tpm
        ticket = f"{key}:{uuid4().hex}"
        if tpm is not None and amount > tpm:
            raise TimeoutError("input exceeds bucket capacity")
        while True:
            if gate is not None:
                await stack.enter_async_context(gate)
            wait = self.retry_at - time.monotonic()
            if wait <= 0:
                try:
                    wait = await self.run(key, ticket, "reserve", amount)
                except (RedisError, OSError) as exc:
                    if not self.retry_at:
                        log.warning("Model admission paused: Redis %s", type(exc).__name__)
                    wait = 1.0
                    self.retry_at = time.monotonic() + wait
                else:
                    if self.retry_at:
                        log.info("Model quota Redis recovered")
                        self.retry_at = 0
                    if wait < 0:
                        raise TimeoutError("Model quota lease expired before dispatch")
                    if not wait:
                        reservation = Reservation(self, key, ticket, amount)
                        if group and group.concurrency:
                            reservation.heartbeat = asyncio.create_task(reservation.renew())
                            stack.push_async_callback(reservation.settle)
                        return reservation
            # Release the process slot while waiting for the next global send time.
            await stack.aclose()
            await asyncio.sleep(min(wait, 2.0))


@dataclass
class Reservation:
    quota: Quota
    key: str
    ticket: str
    reserved: int
    output_bytes: int = 0
    actual: int | None = None
    settled: bool = False
    heartbeat: asyncio.Task[None] | None = None

    async def renew(self) -> None:
        interval = self.quota.lease_seconds / 3
        delay = interval
        while True:
            await asyncio.sleep(delay)
            try:
                if await self.quota.run(self.key, self.ticket, "renew", 0) < 0:
                    log.error("Model quota lease lost key=%s", self.key)
                    return
                delay = interval
            except (RedisError, OSError):
                if delay == interval:
                    log.warning("Model quota renewal unavailable key=%s", self.key)
                delay = min(interval, 1.0)

    async def settle(self) -> None:
        if self.settled:
            return
        self.settled = True
        if self.heartbeat is not None:
            self.heartbeat.cancel()
            await asyncio.gather(self.heartbeat, return_exceptions=True)
        delta = (self.actual - self.reserved if self.actual is not None
                 else math.ceil(self.output_bytes / 3))
        for attempt in range(3):
            try:
                await self.quota.run(self.key, self.ticket, "settle", delta)
                return
            except (RedisError, OSError):
                if attempt < 2:
                    await asyncio.sleep(0.1 * 2**attempt)
        log.error("Quota settlement unavailable key=%s delta=%d", self.key, delta)
