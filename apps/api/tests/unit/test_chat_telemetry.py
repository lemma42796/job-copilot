from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from jobcopilot_api.infra import project_live_preview, telemetry
from jobcopilot_api.services import project_sessions


def test_queued_context_joins_independent_consumers(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "_tracer", provider.get_tracer("test"))
    headers = {}
    with telemetry.stage("chat.submit"):
        telemetry.set_trace_header(headers)
        carrier = telemetry.queued(11)
    with telemetry.stage("rabbitmq.publish", carrier=carrier, run_id=11):
        pass
    telemetry.milestone("chat.queue", carrier, 11)
    with telemetry.stage("chat.execute", carrier=carrier, run_id=11):
        with pytest.raises(ValueError, match="private"), telemetry.stage("model.request"):
            raise ValueError("private")
    telemetry.milestone("sse.first_visible", carrier, 11)
    spans = {s.name: s for s in exporter.get_finished_spans()}
    provider.shutdown()
    root = spans["chat.submit"]
    assert {s.context.trace_id for s in spans.values()} == {int(headers["X-Trace-ID"], 16)}
    for name in ("rabbitmq.publish", "chat.queue", "chat.execute", "sse.first_visible"):
        assert spans[name].parent.span_id == root.context.span_id
        assert spans[name].attributes["run.id"] == 11
    model = spans["model.request"]
    assert model.parent.span_id == spans["chat.execute"].context.span_id
    assert model.status.status_code == StatusCode.ERROR
    assert not model.events and not model.status.description


@pytest.mark.parametrize("cursor", ["", "lease:1-0"])
async def test_first_visible_once_per_fresh_stream(monkeypatch, cursor):
    carrier = {"queued_ns": 123}
    row = dict(state="running", lease="lease", error=None, queued_context=carrier)
    monkeypatch.setattr(project_sessions, "ensure_turn_listener", AsyncMock())
    monkeypatch.setattr(project_sessions, "rows", AsyncMock(return_value=[row]))
    record = Mock()
    monkeypatch.setattr(telemetry, "milestone", record)
    monkeypatch.setattr(project_live_preview, "read", AsyncMock(return_value=[
        ("2-0", {"reset": "1", "summary": " ", "reply": ""}),
        ("3-0", {"reset": "0", "summary": "摘要", "reply": ""}),
        ("4-0", {"reset": "0", "summary": "", "reply": "正文"}),
    ]))
    stream = project_sessions.observe_turn(nullcontext, 11, delta=True, cursor=cursor)
    try:
        await anext(stream)
        await anext(stream)
        record.assert_not_called()
        await anext(stream)
        await anext(stream)
        if cursor:
            record.assert_not_called()
        else:
            record.assert_called_once_with("sse.first_visible", carrier, 11)
    finally:
        await stream.aclose()
