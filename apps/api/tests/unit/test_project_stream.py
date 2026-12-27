import asyncio
import json
from contextlib import nullcontext
from time import monotonic
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from jobcopilot_api.infra import project_live_preview as live
from jobcopilot_api.services import project_sessions as sessions


@pytest.fixture
def running(monkeypatch):
    lease = str(uuid4())
    row = dict(state="running", lease=lease, error=None, summary=None, reply=None)
    monkeypatch.setattr(sessions, "ensure_turn_listener", AsyncMock())
    monkeypatch.setattr(sessions, "rows", AsyncMock(return_value=[row]))
    return row


async def test_resume_skips_gap_until_replacement_snapshot(monkeypatch, running):
    lease = running["lease"]
    read = AsyncMock(return_value=[
        ("3-0", {"reset": "0", "summary": "", "reply": "二"}),
        ("5-0", {"reset": "0", "summary": "", "reply": "缺口"}),
        ("6-0", {"reset": "0", "summary": "", "reply": "仍缺"}),
        ("7-0", {"reset": "1", "summary": "摘要", "reply": "完整"}),
    ])
    monkeypatch.setattr(live, "read", read)
    stream = sessions.observe_turn(nullcontext, 11, delta=True, cursor=f"{lease}:2-0")
    try:
        await anext(stream)
        delta = json.loads((await anext(stream))["data"])
        read.assert_awaited_once_with(11, lease, "2-0", resume=True)
        assert delta["append"] and delta["reply"] == "二"
        full = json.loads((await anext(stream))["data"])
        assert not full["append"] and full["reply"] == "完整"
    finally:
        await stream.aclose()


async def test_old_lease_and_redis_outage_still_return_committed_reply(monkeypatch, running):
    async def unavailable(run_id, lease, cursor, *, resume):
        assert cursor == "0-0" and not resume
        running.update(state="succeeded", lease=None, summary="摘要", reply="最终回答")
        changed.set()
        return None

    changed = asyncio.Event()
    monkeypatch.setattr(sessions, "subscribe", lambda _: nullcontext(changed))
    monkeypatch.setattr(live, "read", unavailable)
    stream = sessions.observe_turn(nullcontext, 11, delta=True, cursor=f"{uuid4()}:99-0")
    frames = [json.loads(frame["data"]) async for frame in stream]
    assert frames[-1]["state"] == "succeeded"
    assert frames[-1]["reply"] == "最终回答"


async def test_missing_tail_replaces_delta_with_latest_text(monkeypatch):
    preview = live.Preview(11, str(uuid4()), valid_until=monotonic() + 60)
    preview.update("摘要", "一")
    writes = []

    async def write(script, count, key, tail, message_id, summary, reply, ttl, length):
        writes.append((tail, summary, reply))
        if len(writes) == 1:
            preview.update("摘要", "一二")
            return 1
        if len(writes) == 2:
            return 0
        preview.valid_until = 0
        preview.changed.set()
        return 1

    redis = AsyncMock()
    redis.eval.side_effect = write
    monkeypatch.setattr(live, "client", lambda: redis)
    await asyncio.wait_for(preview.publish(), 1)
    assert writes == [("", "摘要", "一"), ("1-0", "", "二"), ("", "摘要", "一二")]
