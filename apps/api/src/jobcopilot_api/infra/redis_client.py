"""Direct Redis URLs or sentinel://host:port,host:port/service on the private network."""
import asyncio
from typing import cast
from urllib.parse import urlsplit

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.asyncio.sentinel import Sentinel, SentinelConnectionPool
from redis.backoff import NoBackoff


def redis_client(url: str, *, timeout: float, decode: bool = False) -> Redis:
    options = dict(
        socket_connect_timeout=min(timeout, 0.5),
        socket_timeout=timeout,
        decode_responses=decode,
        retry=Retry(NoBackoff(), 0),
    )
    if not url.startswith("sentinel://"):
        return Redis.from_url(url, **options)

    hosts, _, service = url.removeprefix("sentinel://").partition("/")
    if not service or any(c in service for c in "/?#"):
        raise ValueError("Expected sentinel://host:port,.../service")
    nodes = []
    for host in hosts.split(","):
        address = urlsplit("//" + host)
        if (
            not address.hostname or address.username is not None or address.port == 0
            or address.query or address.fragment
        ):
            raise ValueError("Invalid Redis Sentinel address")
        nodes.append((address.hostname, address.port or 26379))
    sentinel = Sentinel(nodes, sentinel_kwargs={
        "socket_connect_timeout": 0.2,
        "socket_timeout": 0.2,
        "retry": Retry(NoBackoff(), 0),
    })
    return cast(Redis, sentinel.master_for(service, **options))


async def close_redis(client: Redis) -> None:
    pool = client.connection_pool
    await client.aclose()
    if isinstance(pool, SentinelConnectionPool):
        await asyncio.gather(*(node.aclose() for node in pool.sentinel_manager.sentinels))
