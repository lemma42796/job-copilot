"""独立进程运行异步任务、项目向量索引和任务超期回收。"""

from __future__ import annotations

import asyncio
import signal

import structlog

from jobcopilot_api.infra.logging import setup_logging
from jobcopilot_api.infra.llm import close_quota
from jobcopilot_api.infra.project_live_preview import close as close_live_preview
from jobcopilot_api.infra.queue import close_queue
from jobcopilot_api.workers import job_worker, project_chat, project_index

logger = structlog.get_logger(__name__)


async def _amain() -> None:
    setup_logging()
    stop = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - 非 POSIX
            pass

    logger.info("worker_process_starting")
    tasks = [
        asyncio.create_task(job_worker.run_forever(stop), name="job_worker"),
        asyncio.create_task(project_index.run_forever(stop), name="project_index"),
        asyncio.create_task(project_chat.run_forever(stop), name="project_chat"),
        asyncio.create_task(job_worker.reap_forever(stop), name="job_reaper"),
    ]
    await stop.wait()
    logger.info("worker_process_stopping")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    await close_quota()
    await close_queue()
    await close_live_preview()
    logger.info("worker_process_stopped")


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
