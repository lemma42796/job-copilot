"""One replayable stream per execution. PostgreSQL selects the active lease."""
import asyncio
from dataclasses import dataclass, field
from time import monotonic

import structlog
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from jobcopilot_api.settings import settings

log = structlog.get_logger(__name__)
_client: Redis | None = None
TTL = 1800

# Compare the tail and append atomically. An AOF rollback can leave a nonempty
# stream missing its last few frames. Never append a delta to that prefix.
_WRITE = """
local tail = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
if ARGV[1] ~= '' and (#tail == 0 or tail[1][1] ~= ARGV[1]
    or redis.call('XLEN', KEYS[1]) ~= tonumber(ARGV[6])) then
    return 0
end
if ARGV[2] ~= '' then
    if ARGV[1] == '' then
        redis.call('XADD', KEYS[1], 'MAXLEN', 1, ARGV[2], 'reset', '1',
                   'summary', ARGV[3], 'reply', ARGV[4], 'tool', ARGV[7], 'tool_state', ARGV[8])
    else
        redis.call('XADD', KEYS[1], ARGV[2], 'reset', '0',
                   'summary', ARGV[3], 'reply', ARGV[4], 'tool', ARGV[7], 'tool_state', ARGV[8])
    end
end
return redis.call('EXPIRE', KEYS[1], ARGV[5])
"""


def client() -> Redis | None:
    global _client
    url = settings.project_redis_url.strip() or settings.llm_redis_url.strip()
    if url and _client is None:
        _client = Redis.from_url(url, decode_responses=True, socket_connect_timeout=0.5,
                                 socket_timeout=1.5, retry=Retry(NoBackoff(), 0))
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def stream_key(run_id: int, lease: str) -> str:
    return f"project:turn:{run_id}:{lease}"


@dataclass
class Preview:
    run_id: int
    lease: str
    current: tuple[str, str] = ("", "")
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    valid_until: float = 0
    tool: tuple[str, str] = ("", "")

    def set_tool(self, name: str, state: str) -> None:
        self.tool = name, state
        self.changed.set()

    def update(self, summary: str, reply: str) -> None:
        value = (summary.replace("\0", "")[:1200], reply.replace("\0", ""))
        if value != self.current:
            self.current = value
            self.changed.set()

    async def finish(self) -> None:
        if _client is None:
            return
        try:
            async with asyncio.timeout(0.25):
                await _client.expire(stream_key(self.run_id, self.lease), TTL)
        except (RedisError, OSError, TimeoutError):
            pass  # Every successful append already has a TTL.

    async def publish(self) -> None:
        # Keep only the latest unsent text. Redis backpressure must never
        # block model callbacks or the transaction saving the final answer.
        redis = client()
        if redis is None:
            return
        key = stream_key(self.run_id, self.lease)
        seq = length = 0
        tail = ""
        sent = sent_tool = ("", "")
        await self.changed.wait()
        while monotonic() < self.valid_until:
            self.changed.clear()
            summary, reply = self.current
            tool = self.tool
            if not summary.startswith(sent[0]) or not reply.startswith(sent[1]):
                tail = ""
            message_id = ""
            if not tail or sent != self.current or tool != sent_tool:
                # Reserve even on timeout: the write might already have committed.
                seq += 1
                message_id = f"{seq}-0"
            try:
                async with asyncio.timeout(1):
                    ok = await redis.eval(_WRITE, 1, key, tail, message_id,
                                          summary[len(sent[0]):] if tail else summary,
                                          reply[len(sent[1]):] if tail else reply, TTL, length, *tool)
                if not ok:
                    tail = ""
                    continue
                if message_id:
                    length = length + 1 if tail else 1
                    tail = message_id
                sent = summary, reply
                sent_tool = tool
            except (RedisError, OSError, TimeoutError) as exc:
                if tail or seq == 1:
                    log.warning("preview_write_unavailable", run_id=self.run_id, error=type(exc).__name__)
                tail = ""
                await asyncio.sleep(1)
                continue
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=2)
            except TimeoutError:
                pass  # Probe for stream loss even during long tool calls.


async def read(run_id: int, lease: str, cursor: str, *, resume: bool):
    redis = client()
    if redis is None:
        return None
    try:
        async with asyncio.timeout(1):
            key = stream_key(run_id, lease)
            if resume and not await redis.xrange(key, cursor, cursor, count=1):
                cursor = "0-0"
            streams = await redis.xread({key: cursor}, count=64, block=250)
        return streams[0][1] if streams else []
    except (RedisError, OSError, TimeoutError):
        return None
