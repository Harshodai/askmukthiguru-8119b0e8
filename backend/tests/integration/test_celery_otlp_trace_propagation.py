"""Real Redis/Celery/OTLP proof for Celery trace propagation (26.9.3)."""

from __future__ import annotations

import os
import time
from urllib.parse import urlsplit

import pytest
import requests

from celery_config import celery_app

TASK = "tests.integration.celery_otel_fixture_worker.emit_trace"
API_URL = "http://celery-otel-api:8081/api/chat"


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

    # This request enters the real FastAPI instrumentation helper, then that
    # request's middleware span is propagated through Celery signals to Redis.
    private_marker = "fixture-private-data-must-never-be-exported-7f84c0"
    response = requests.post(
        API_URL,
        json={"fixture_private_marker": private_marker},
        timeout=30,
    )
    assert response.status_code == 200, (
        f"Fixture HTTP enqueue failed with status {response.status_code}; body omitted"
    )
    result = response.json()
    trace_id = result["trace_id"]
    server_span_id = result["server_span_id"]
    assert result["task_trace_id"] == trace_id
    assert len(trace_id) == 32 and int(trace_id, 16) != 0
    assert len(server_span_id) == 16 and int(server_span_id, 16) != 0

    # BatchSpanProcessor exports asynchronously. Poll Jaeger's local query API
    # for at most 20s; no hosted collector or provider call is involved.
    query_url = f"http://jaeger-test:16686/api/traces/{trace_id}"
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
            if {
                "POST /api/chat",
                "celery.otel.fixture",
                f"celery.run {TASK}",
            } <= names:
                break
        time.sleep(0.25)

    assert spans, "No spans for the HTTP request trace reached the disposable collector"
    assert private_marker not in str(payload), "HTTP request body leaked into exported spans"
    by_name = {span["operationName"]: span for span in spans}
    celery_span = by_name.get("celery.run tests.integration.celery_otel_fixture_worker.emit_trace")
    workflow_span = by_name.get("celery.otel.fixture")
    server_span = by_name.get("POST /api/chat")
    assert celery_span is not None
    assert workflow_span is not None
    assert server_span is not None
    server_tags = {tag["key"]: tag["value"] for tag in server_span.get("tags", [])}
    assert server_tags.get("span.kind") == "server"
    tags = {tag["key"]: tag["value"] for tag in workflow_span["tags"]}
    assert "user_id" not in tags
    assert tags["status"] == "synthetic-status-must-be-preserved"
    assert celery_span["traceID"] == trace_id
    assert server_span["traceID"] == trace_id
    assert celery_span["processID"] != server_span["processID"]
    celery_parent_refs = [
        ref for ref in celery_span.get("references", []) if ref.get("refType") == "CHILD_OF"
    ]
    assert any(
        ref.get("traceID") == trace_id and ref.get("spanID") == server_span_id
        for ref in celery_parent_refs
    ), f"Celery span did not reference the HTTP server span: {celery_span.get('references')}"
    assert workflow_span["traceID"] == trace_id
    workflow_parent_refs = [
        ref for ref in workflow_span.get("references", []) if ref.get("refType") == "CHILD_OF"
    ]
    assert any(
        ref.get("traceID") == trace_id and ref.get("spanID") == celery_span["spanID"]
        for ref in workflow_parent_refs
    ), f"Workflow span did not reference its Celery task: {workflow_span.get('references')}"
