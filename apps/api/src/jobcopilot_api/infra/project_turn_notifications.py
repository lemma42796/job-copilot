"""每个 API 进程通过一条 PostgreSQL 连接接收对话变更通知。"""
import asyncio
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic

import asyncpg
import structlog

from jobcopilot_api.infra.db import get_engine

_CHANNEL = "project_turn_change"
_subscribers: dict[str, set[asyncio.Event]] = defaultdict(set)
_connection: asyncpg.Connection | None = None
_lock = asyncio.Lock()
_retry_after = 0.0
logger = structlog.get_logger(__name__)


def _notify(_connection: asyncpg.Connection, _pid: int, _channel: str, run_id: str) -> None:
    for event in _subscribers.get(run_id, set()):
        event.set()


def _listening() -> bool:
    return _connection is not None and not _connection.is_closed()


async def ensure_turn_listener() -> None:
    global _connection, _retry_after
    if _listening() or monotonic() < _retry_after:
        return
    async with _lock:
        if _listening() or monotonic() < _retry_after:
            return
        dsn = get_engine().url.set(drivername="postgresql").render_as_string(hide_password=False)
        connection = None
        try:
            async with asyncio.timeout(2):
                connection = await asyncpg.connect(dsn)
                await connection.add_listener(_CHANNEL, _notify)
            _connection = connection
        except (OSError, TimeoutError, ValueError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            _retry_after = monotonic() + 2
            logger.warning("project_turn_listener_unavailable", error=type(exc).__name__)
        finally:
            if connection is not None and connection is not _connection:
                connection.terminate()


@contextmanager
def subscribe(run_id: int) -> Iterator[asyncio.Event]:
    key = str(run_id)
    event = asyncio.Event()
    _subscribers[key].add(event)
    try:
        yield event
    finally:
        _subscribers[key].discard(event)
        if not _subscribers[key]:
            del _subscribers[key]


async def close_turn_notifications() -> None:
    global _connection, _retry_after
    async with _lock:
        if _connection is not None:
            _connection.terminate()
            _connection = None
        _retry_after = 0.0
