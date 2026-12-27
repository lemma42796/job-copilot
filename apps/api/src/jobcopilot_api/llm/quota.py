"""Per-account text model admission. All timestamps in the script are milliseconds."""
import asyncio
import logging
import math
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from uuid import uuid4

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from jobcopilot_api.settings import settings

log = logging.getLogger(__name__)

# A pending key ties a settlement to exactly one successful reservation.
# Redis TIME avoids clock skew between workers. Integrate the warm-up ramp
# instead of applying the final rate to the entire elapsed interval.
_SCRIPT = """
local bucket, pending = KEYS[1], KEYS[2]
local op = ARGV[1]
local amount, cap, warm, gap = tonumber(ARGV[2]), tonumber(ARGV[3]),
                               tonumber(ARGV[4]), tonumber(ARGV[5])
local clock = redis.call('TIME')
local now = clock[1]*1000 + math.floor(clock[2]/1000)
local state = redis.call('HMGET', bucket, 'start','last','balance','next')
local start = tonumber(state[1]) or now
local last = tonumber(state[2]) or now
now = math.max(now,last)
local function area(t)
    if t < warm then return t*t/(2*warm) end
    return t-warm/2
end
local rate = cap/60000
local balance = math.min(cap, (tonumber(state[3]) or 0)
    + rate*(area(now-start)-area(last-start)))
local next_send = tonumber(state[4]) or 0
local wait = 0
if op == 'settle' then
    if redis.call('DEL', pending) == 0 then return 0 end
    balance = math.min(cap, balance-amount)
else
    wait = math.max(0,next_send-now,(amount-balance)/rate)
    if wait == 0 then
        redis.call('SET', pending, amount, 'EX', 86400)
        balance = balance-amount
        next_send = now+gap
    end
end
redis.call('HSET', bucket,'start',start,'last',now,'balance',balance,'next',next_send)
return math.ceil(wait)
"""


@dataclass
class LocalBucket:
    last: float
    balance: float = 0
    next_send: float = 0

    def reserve(self, amount: int, capacity: float, gap: float) -> float:
        now = time.monotonic()
        rate = capacity / 60
        self.balance = min(capacity, self.balance + (now - self.last) * rate)
        self.last = now
        wait = max(0.0, self.next_send - now, (amount - self.balance) / rate)
        if not wait:
            self.balance -= amount
            self.next_send = now + gap
        return wait


class Quota:
    def __init__(self) -> None:
        self.redis = Redis.from_url(
            settings.llm_redis_url, socket_timeout=0.3, socket_connect_timeout=0.3,
            retry=Retry(NoBackoff(), 0),
        )
        self.local: dict[str, LocalBucket] = {}
        self.retry_at = 0.0

    async def run(self, key: str, ticket: str, op: str, amount: int) -> float:
        ms = await self.redis.eval(
            _SCRIPT, 2, key, ticket, op, amount, settings.llm_tpm,
            settings.llm_warmup_seconds * 1000, math.ceil(60000 / settings.llm_rpm),
        )
        return int(ms) / 1000

    async def acquire(
        self, model: str, amount: int, stack: AsyncExitStack, gate: asyncio.Semaphore | None
    ) -> "Reservation":
        key = f"jc:quota:{{{settings.llm_quota_account}:{model}}}"
        ticket = f"{key}:{uuid4().hex}"
        if amount > settings.llm_tpm:
            raise TimeoutError("input exceeds bucket capacity")
        while True:
            if gate is not None:
                await stack.enter_async_context(gate)
            local = None
            wait = 0.0
            if time.monotonic() >= self.retry_at:
                try:
                    wait = await self.run(key, ticket, "reserve", amount)
                except (RedisError, OSError):
                    if not self.retry_at:
                        log.warning("Model quota Redis unavailable, using local limits")
                    self.retry_at = time.monotonic() + 2
                else:
                    if self.retry_at:
                        log.info("Model quota Redis recovered")
                        self.retry_at = 0
                        self.local.clear()
            if self.retry_at:
                local = self.local.setdefault(key, LocalBucket(time.monotonic()))
                share = settings.llm_fallback_ratio / settings.llm_max_processes
                wait = local.reserve(amount, settings.llm_tpm * share, 60 / settings.llm_rpm / share)
            if not wait:
                return Reservation(self, key, ticket, amount, local)
            # Release the process slot while waiting for the next global send time.
            await stack.aclose()
            await asyncio.sleep(min(wait, 2.0))


@dataclass
class Reservation:
    quota: Quota
    key: str
    ticket: str
    reserved: int
    local: LocalBucket | None
    output_bytes: int = 0
    actual: int | None = None
    settled: bool = False

    async def settle(self) -> None:
        if self.settled:
            return
        self.settled = True
        delta = (self.actual - self.reserved if self.actual is not None
                 else math.ceil(self.output_bytes / 3))
        if self.local is not None:
            self.local.balance -= delta
            return
        for attempt in range(3):
            try:
                await self.quota.run(self.key, self.ticket, "settle", delta)
                return
            except (RedisError, OSError):
                if attempt < 2:
                    await asyncio.sleep(0.1 * 2**attempt)
        log.error("Quota settlement unavailable key=%s delta=%d", self.key, delta)
