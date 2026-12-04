"""Real Redis/Celery/OTLP proof for Celery trace propagation (26.9.3)."""

from __future__ import annotations

import os
import secrets
import time
from urllib.parse import urlsplit

import pytest
import requests
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from celery_config import celery_app

TASK = "tests.integration.celery_otel_fixture_worker.emit_trace"
# Per-run IDs ensure a stale collector result can never satisfy a retry.
TRACE_ID = secrets.randbits(128) or 1
PARENT_SPAN_ID = secrets.randbits(64) or 1


@pytest.mark.skipif(
    os.environ.get("CELERY_OTEL_INTEGRATION") != "1",
    reason="Requires the isolated Redis/Celery/Jaeger Compose project",
)
def test_real_celery_task_exports_the_propagated_trace_to_otlp():
    assert os.environ.get("OTEL_ENABLED") == "true"
    assert os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") == "http://jaeger-test:4317"
    parts = urlsplit(os.environ.get("CELERY_BROKER_URL", ""))
    assert (
        parts.scheme == "redis"
        and parts.hostname == "redis-test"
        and str(parts.port) == "6379"
        and parts.path == "/5"
        and not parts.username
        and not parts.password
    ), "Refusing any non-disposable Celery broker"
    assert celery_app.conf.task_always_eager is False

    # The producer need not export a span: it attaches a synthetic parent, then
    # the real Celery publish signal writes traceparent to Redis.
    parent = SpanContext(
        trace_id=TRACE_ID,
        span_id=PARENT_SPAN_ID,
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    token = trace.context_api.attach(trace.set_span_in_context(NonRecordingSpan(parent)))
    try:
        result = celery_app.send_task(TASK, queue="celery")
    finally:
        trace.context_api.detach(token)

    task_result = result.get(timeout=25, propagate=True)
    assert task_result["trace_id"] == f"{TRACE_ID:032x}"

    # BatchSpanProcessor exports asynchronously. Poll Jaeger's local query API
    # for at most 20s; no hosted collector or provider call is involved.
    query_url = f"http://jaeger-test:16686/api/traces/{TRACE_ID:032x}"
    deadline = time.monotonic() + 20
    spans = []
    while time.monotonic() < deadline:
        response = requests.get(query_url, timeout=2)
        if response.status_code == 404:
            # Jaeger returns 404 until the first batch containing this trace
            # arrives; that is normal immediately after task completion.
            time.sleep(0.25)
            continue
        response.raise_for_status()
        payload = response.json()
        spans = [span for item in payload.get("data", []) for span in item.get("spans", [])]
        if spans:
            names = {span.get("operationName") for span in spans}
            if {"celery.otel.fixture", f"celery.run {TASK}"} <= names:
                break
        time.sleep(0.25)

    assert spans, "No spans for the synthetic trace ID reached the disposable collector"
    by_name = {span["operationName"]: span for span in spans}
    celery_span = by_name.get("celery.run tests.integration.celery_otel_fixture_worker.emit_trace")
    workflow_span = by_name.get("celery.otel.fixture")
    assert celery_span is not None
    assert workflow_span is not None
    tags = {tag["key"]: tag["value"] for tag in workflow_span["tags"]}
    assert "user_id" not in tags
    assert tags["status"] == "synthetic-status-must-be-preserved"
    assert celery_span["traceID"] == f"{TRACE_ID:032x}"
    celery_parent_refs = [
        ref for ref in celery_span.get("references", []) if ref.get("refType") == "CHILD_OF"
    ]
    assert any(
        ref.get("traceID") == f"{TRACE_ID:032x}" and ref.get("spanID") == f"{PARENT_SPAN_ID:016x}"
        for ref in celery_parent_refs
    ), f"Celery span did not reference the synthetic parent: {celery_span.get('references')}"
    assert workflow_span["traceID"] == f"{TRACE_ID:032x}"
    workflow_parent_refs = [
        ref for ref in workflow_span.get("references", []) if ref.get("refType") == "CHILD_OF"
    ]
    assert any(
        ref.get("traceID") == f"{TRACE_ID:032x}" and ref.get("spanID") == celery_span["spanID"]
        for ref in workflow_parent_refs
    ), f"Workflow span did not reference its Celery task: {workflow_span.get('references')}"
