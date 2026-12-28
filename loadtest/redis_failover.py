"""Run inside the stub API container. The operator stops the primary separately."""
import asyncio
from time import monotonic
from uuid import uuid4

from redis.exceptions import RedisError

from jobcopilot_api.infra.redis_client import close_redis, redis_client
from jobcopilot_api.settings import settings

# Each acknowledged write has a unique field. Lost replies cannot overwrite
# previous evidence, and the test key expires even if this process is killed.
WRITE = """
redis.call('HSET', KEYS[1], ARGV[1], '1')
return redis.call('EXPIRE', KEYS[1], 300)
"""


async def main():
    url = settings.llm_redis_url
    if (settings.env != "test" or settings.llm_provider != "stub"
            or not settings.stub_project_chat_loadtest or not url.startswith("sentinel://")):
        raise SystemExit("Only run in the isolated project chat Sentinel load test")
    client = redis_client(url, timeout=0.3, decode=True)
    key = f"test:redis-failover:{uuid4().hex}"
    acknowledged = set()
    start = monotonic()
    last_ok = None
    seq = 0
    try:
        pool = client.connection_pool
        original = await pool.get_master_address()
        while monotonic() - start < 60:
            seq += 1
            try:
                await client.eval(WRITE, 1, key, seq)
            except (RedisError, OSError) as exc:
                if last_ok is not None and seq - 1 in acknowledged:
                    print("First failed probe:", type(exc).__name__, flush=True)
            else:
                now = monotonic()
                if last_ok is None:
                    print("Primary:", original[0], "stop this service now", flush=True)
                elif pool.master_address != original:
                    fields = await client.hkeys(key)
                    missing = sorted(acknowledged - {int(field) for field in fields})
                    print("New primary:", pool.master_address[0],
                          "successful write gap (s):", round(now - last_ok, 3),
                          "previous acknowledgements:", len(acknowledged),
                          "missing:", len(missing), "first missing IDs:", missing[:10])
                    if now - last_ok > 15 or missing:
                        raise SystemExit("Recovery target missed")
                    return
                acknowledged.add(seq)
                last_ok = now
            await asyncio.sleep(0.1)
        raise SystemExit("No writable replacement primary observed in 60 seconds")
    finally:
        await close_redis(client)


asyncio.run(main())
