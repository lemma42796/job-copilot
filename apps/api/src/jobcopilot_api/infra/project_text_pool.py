"""执行项目会话中较长的纯文本计算。"""
import asyncio
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context


PROJECT_TEXT_POOL_MIN_CHARS = 100_000


class ProjectTextPool:
    def __init__(self) -> None:
        self._pool: ProcessPoolExecutor | None = None

    async def run[T](self, operation: Callable[..., T], *args) -> T:
        pool = self._pool
        if pool is None:
            pool = self._pool = ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"))
        try:
            return await asyncio.get_running_loop().run_in_executor(pool, operation, *args)
        except BrokenProcessPool:
            if self._pool is pool:
                self._pool = None
                pool.shutdown(wait=False, cancel_futures=True)
            raise

    async def close(self) -> None:
        if self._pool is not None:
            await asyncio.to_thread(self._pool.shutdown, cancel_futures=True)
