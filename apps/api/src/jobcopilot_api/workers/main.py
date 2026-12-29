"""独立进程运行项目对话、资料索引和计费恢复。"""

from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path

import structlog

from jobcopilot_api.infra import telemetry
from jobcopilot_api.infra.logging import setup_logging
from jobcopilot_api.infra.llm import close_llm, start_llm_buffer
from jobcopilot_api.infra.project_live_preview import close as close_live_preview
from jobcopilot_api.services.model_billing import recover_forever
from jobcopilot_api.settings import settings
from jobcopilot_api.workers import project_chat, project_index

logger = structlog.get_logger(__name__)


async def _heartbeat(directory: Path, stop: asyncio.Event, *consumers: asyncio.Event) -> None:
    ready = directory / "ready"
    try:
        while not stop.is_set():
            (directory / "live").touch()
            if all(event.is_set() for event in consumers):
                ready.touch()
            else:
                ready.unlink(missing_ok=True)
            await asyncio.sleep(2)
    finally:
        ready.unlink(missing_ok=True)


async def _amain() -> None:
    # 只在 Worker 入口继承任务并发，API 保留独立默认值。
    if "llm_max_concurrency" not in settings.model_fields_set:
        settings.llm_max_concurrency = settings.job_worker_concurrency
    setup_logging()
    buffer = start_llm_buffer()
    stop_telemetry = telemetry.start("worker")
    stop = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - 非 POSIX
            pass

    logger.info(
        "worker_process_starting",
        job_worker_concurrency=settings.job_worker_concurrency,
        llm_max_concurrency=settings.llm_max_concurrency,
    )
    index_ready, chat_ready = asyncio.Event(), asyncio.Event()
    writes = asyncio.create_task(buffer.consume(), name="llm_writes")
    tasks = [
        asyncio.create_task(recover_forever(stop), name="billing_recovery"),
        asyncio.create_task(project_index.run_forever(stop, index_ready), name="project_index"),
        asyncio.create_task(project_chat.run_forever(stop, chat_ready), name="project_chat"),
    ]
    if directory := os.getenv("JOBCOPILOT_PROBE_DIR"):
        tasks.append(asyncio.create_task(_heartbeat(Path(directory), stop, index_ready, chat_ready)))

    await stop.wait()
    logger.info("worker_process_stopping")
    # 业务任务完成前保留统计写入和模型客户端。未确认的统计批次会重投。
    await asyncio.gather(*tasks)
    writes.cancel()
    await asyncio.gather(writes, return_exceptions=True)

    if stop_telemetry:
        stop_telemetry()
    await close_llm()
    await close_live_preview()
    logger.info("worker_process_stopped")


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
