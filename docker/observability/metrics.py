"""Gunicorn master serves one merged registry per API container."""
from prometheus_client import CollectorRegistry, multiprocess, start_http_server


def when_ready(server):
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)
    start_http_server(9464, registry=registry)


def child_exit(server, worker):
    multiprocess.mark_process_dead(worker.pid)
