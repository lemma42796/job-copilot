from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jobcopilot_api.workers import project_chat as worker


@pytest.mark.parametrize("first", [[], [{"versions": worker.EXECUTION_VERSIONS.copy()}]])
async def test_first_claim_or_compatible_resume(monkeypatch, first):
    monkeypatch.setattr(worker, "rows", AsyncMock(return_value=first))
    event = AsyncMock()
    monkeypatch.setattr(worker, "add_event", event)
    run = SimpleNamespace(id=1, session_id=2, end=AsyncMock())
    db = AsyncMock()
    assert await worker.start_execution(db, run)
    event.assert_awaited_once_with(db, 2, "running", {"versions": worker.EXECUTION_VERSIONS}, run_id=1)
    run.end.assert_not_awaited()


@pytest.mark.parametrize("key", [None, *worker.EXECUTION_VERSIONS])
async def test_reject_unversioned_or_incompatible_resume(monkeypatch, key):
    versions = None if key is None else {**worker.EXECUTION_VERSIONS, key: "old"}
    monkeypatch.setattr(worker, "rows", AsyncMock(return_value=[{"versions": versions}]))
    run = SimpleNamespace(id=1, session_id=2, end=AsyncMock())
    db = AsyncMock()
    assert not await worker.start_execution(db, run)
    run.end.assert_awaited_once()
    assert run.end.await_args.args[:2] == (db, "failed")
    assert "重新发送" in run.end.await_args.args[2]
