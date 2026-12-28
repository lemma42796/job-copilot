"""Opt-in project chat telemetry. Never export SQL, message content or exception text."""
from __future__ import annotations

import os
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from time import time_ns

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import Histogram, start_http_server
from sqlalchemy import event

_endpoint = os.getenv("JOBCOPILOT_TRACE_ENDPOINT", "")
_propagator = TraceContextTextMapPropagator()
_tracer: trace.Tracer | None = None
_duration = Histogram(
    "jobcopilot_chat_duration_seconds", "Project chat stage latency in seconds", ["stage"],
    buckets=(.001, .005, .01, .025, .05, .1, .25, .5, 1, 2, 3, 5, 8, 10, 15, 30, 60, 120, 300),
)

# Resolve the latest submission even after resume or a redelivery of an old run ID.
# All three queries use r as the alias for project_turn_runs.
QUEUE_CONTEXT = """(SELECT e.data FROM project_session_events e
    WHERE e.run_id=r.id AND e.kind='queued' ORDER BY e.id DESC LIMIT 1)""" if _endpoint else "NULL"


def active() -> bool:
    return _tracer is not None and trace.get_current_span().get_span_context().is_valid


def start(role: str):
    if not _endpoint:
        return None
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    from jobcopilot_api.infra.db import get_engine

    global _tracer
    provider = TracerProvider(resource=Resource.create({"service.name": f"jobcopilot-{role}"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=_endpoint, timeout=3)))
    _tracer = provider.get_tracer(__name__)
    # Emit zero counters before the first request so rate() sees the first observation.
    stages = ("chat.submit", "chat.control", "sse.first_visible") if role == "api" else (
        "chat.queue", "chat.claim", "rabbitmq.publish", "chat.execute",
    )
    for name in (*stages, "db.query", "model.quota", "model.request", "model.first_chunk"):
        _duration.labels(name)
    engine = get_engine().sync_engine
    listener = None if os.getenv("PROMETHEUS_MULTIPROC_DIR") else start_http_server(9464)
    event.listen(engine, "before_cursor_execute", _before_sql)
    event.listen(engine, "after_cursor_execute", _after_sql)
    event.listen(engine, "handle_error", _sql_error)

    def stop():
        global _tracer
        _tracer = None
        event.remove(engine, "before_cursor_execute", _before_sql)
        event.remove(engine, "after_cursor_execute", _after_sql)
        event.remove(engine, "handle_error", _sql_error)
        if listener:
            server, thread = listener
            server.shutdown()
            server.server_close()
            thread.join()
        provider.shutdown()

    return stop


def set_trace_header(headers: MutableMapping[str, str]) -> None:
    if active():
        headers["X-Trace-ID"] = trace.format_trace_id(trace.get_current_span().get_span_context().trace_id)


def queued(run_id: int) -> dict:
    if _tracer is None:
        return {}
    trace.get_current_span().set_attribute("run.id", run_id)
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return {**carrier, "queued_ns": time_ns()}


def failed() -> None:
    if _tracer is not None:
        trace.get_current_span().set_status(trace.StatusCode.ERROR)


@contextmanager
def stage(name: str, *, carrier: dict | None = None, run_id: int | None = None,
          since: int | None = None, enabled: bool = True) -> Iterator[None]:
    if _tracer is None or not enabled:
        yield
        return
    parent = _propagator.extract(carrier, context=Context()) if carrier is not None else None
    started = since or time_ns()
    with _tracer.start_as_current_span(
        name, context=parent, start_time=started, record_exception=False, set_status_on_exception=False,
    ) as span:
        if run_id is not None:
            span.set_attribute("run.id", run_id)
        try:
            yield
        except BaseException:
            span.set_status(trace.StatusCode.ERROR)
            raise
        finally:
            _duration.labels(name).observe(max(0, time_ns() - started) / 1e9)


def milestone(name: str, carrier: dict | None, run_id: int) -> None:
    if _tracer is None or not carrier:
        return
    started = carrier.get("queued_ns")
    if isinstance(started, int) and 0 < started <= time_ns():
        with stage(name, carrier=carrier, run_id=run_id, since=started):
            pass


def _before_sql(conn, cursor, statement, parameters, context, executemany):
    if trace.get_current_span().is_recording():
        context._chat_started = time_ns()


def _finish_sql(context, error=False):
    started = getattr(context, "_chat_started", None)
    if started:
        context._chat_started = None
        with stage("db.query", since=started):
            if error:
                failed()


def _after_sql(conn, cursor, statement, parameters, context, executemany):
    _finish_sql(context)


def _sql_error(exception_context):
    _finish_sql(exception_context.execution_context, error=True)
