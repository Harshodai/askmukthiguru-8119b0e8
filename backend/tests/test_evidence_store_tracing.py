"""Retrieval traces describe store outcomes without exposing retrieval inputs."""

from unittest.mock import Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness


@pytest.fixture
def exporter(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **kw: provider.get_tracer(name))
    yield exporter
    provider.shutdown()


@pytest.mark.parametrize("failing", [None, "qdrant", "memgraph", "okf"])
def test_store_spans_are_private_and_preserve_failure_fallback(exporter, failing):
    adapters = {name: Mock() for name in ("qdrant", "memgraph", "okf")}
    calls = {
        "qdrant": adapters["qdrant"].search,
        "memgraph": adapters["memgraph"].discover_by_concepts,
        "okf": adapters["okf"].search,
    }
    for name, call in calls.items():
        call.return_value = []
        if name == failing:
            call.side_effect = ValueError("private query and source text")
    harness = UnifiedEvidenceHarness(
        qdrant_adapter=adapters["qdrant"],
        memgraph_adapter=adapters["memgraph"],
        okf_adapter=adapters["okf"],
        config=HarnessConfig(tenant_scoped_teachers=True),
    )
    result = harness.retrieve_and_verify(
        query="private query and source text", query_dense=[1.0], research_mode=True
    )
    assert result.status == "abstained"
    if failing:
        assert f"{failing}:ValueError" in result.degraded_stores
    spans = exporter.get_finished_spans()
    assert len(spans) == 3
    assert {span.attributes["workflow.store"] for span in spans} == set(adapters)
    for span in spans:
        assert span.name == "evidence.retrieve"
        assert span.end_time >= span.start_time
        assert not span.events
        assert set(span.attributes) <= {"workflow.store", "workflow.outcome", "error.type"}
        store = span.attributes["workflow.store"]
        assert span.attributes["workflow.outcome"] == ("error" if store == failing else "ok")
        if store == failing:
            assert span.attributes["error.type"] == "ValueError"
            assert span.status.status_code == trace.StatusCode.ERROR
        assert "private" not in str(span.attributes)


def test_disabled_providers_emit_no_store_spans(exporter):
    harness = UnifiedEvidenceHarness(
        config=HarnessConfig(qdrant_configured=False, vector_only=True, tenant_scoped_teachers=True)
    )
    result = harness.retrieve_and_verify(
        query="private query", query_dense=[1.0], research_mode=True
    )
    assert result.status == "abstained"
    assert not exporter.get_finished_spans()
