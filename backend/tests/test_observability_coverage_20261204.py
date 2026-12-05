"""Observability coverage for outbox delivery, media render and Celery propagation (26.9.3, 26.3.9).

What is real here: the OpenTelemetry SDK (in-memory span exporter), the real prometheus_client
registry, the real workflow_telemetry signal handlers, the real tasks._dispatch_observed and
EvidenceGovernanceStore.dispatch_one/resolve code, and the real answer_outcome record builder.

What is fixture-backed: the Postgres RPC client (a scripted Mock), Redis (mirror is stubbed),
and the Celery broker (handlers are called directly with the arguments Celery passes; no
message is published). A real-broker round trip is NOT proven here.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY

from app import workflow_telemetry as wt
from app.answer_outcome import build_answer_outcome
from services.evidence_governance import EvidenceGovernanceStore, EvidenceGovernanceUnavailable
from tasks import editorial_media_tasks, evidence_outbox_tasks

_EXPORTER = InMemorySpanExporter()
_PROVIDER = TracerProvider()
_PROVIDER.add_span_processor(SimpleSpanProcessor(_EXPORTER))


@pytest.fixture
def exporter():
    return _EXPORTER


@pytest.fixture(autouse=True)
def _clean(exporter, monkeypatch):
    # Private provider, patched per test. Setting the GLOBAL provider here (it
    # can be set only once per process) broke the later init_observability
    # privacy-processor test in the full suite (2026-12-04).
    monkeypatch.setattr(trace, "get_tracer", _PROVIDER.get_tracer)
    exporter.clear()
    # Keep the Redis mirror out of unit tests; the mirror is best effort by design.
    monkeypatch.setattr("tasks.celery_metrics._get_client", Mock(side_effect=OSError("no redis")))


def _count(workflow: str, event: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "guru_workflow_events_total", {"workflow": workflow, "event": event}
        )
        or 0.0
    )


def _spans(exporter):
    return {s.name: s for s in exporter.get_finished_spans()}


# ---- outbox: claim, lease, project, ack, retry, fence rejection ---------------------------


def _store(*rpc_results):
    client = Mock()
    client.rpc.return_value.execute.side_effect = [SimpleNamespace(data=d) for d in rpc_results]
    return EvidenceGovernanceStore(client)


def test_outbox_success_counts_claim_project_ack_and_spans(exporter):
    before = {e: _count("evidence_outbox.qdrant", e) for e in ("claimed", "projected", "acked")}
    store = _store([{"id": 7, "delivery_token": "t"}], True)
    assert evidence_outbox_tasks._dispatch_observed(store, "qdrant", Mock(), lease_seconds=120)
    for event, prior in before.items():
        assert _count("evidence_outbox.qdrant", event) == prior + 1
    spans = _spans(exporter)
    project = spans["evidence_outbox.qdrant.project"]
    assert project.attributes["workflow.delivery_id"] == 7
    assert project.attributes["workflow.lease_seconds"] == 120
    # the project span is a child of the dispatch span: one trace per delivery
    assert project.parent.span_id == spans["evidence_outbox.qdrant.dispatch"].context.span_id


def test_outbox_idle_is_counted_without_projection():
    before = _count("evidence_outbox.okf", "idle")
    assert not evidence_outbox_tasks._dispatch_observed(_store([]), "okf", Mock(), lease_seconds=60)
    assert _count("evidence_outbox.okf", "idle") == before + 1


def test_outbox_handler_failure_counts_retry_and_marks_span_error_without_message(exporter):
    before = _count("evidence_outbox.memgraph", "retried")
    store = _store([{"id": 1, "delivery_token": "t"}], True)
    handler = Mock(side_effect=RuntimeError("user said something private"))
    with pytest.raises(RuntimeError):
        evidence_outbox_tasks._dispatch_observed(store, "memgraph", handler, lease_seconds=60)
    assert _count("evidence_outbox.memgraph", "retried") == before + 1
    span = _spans(exporter)["evidence_outbox.memgraph.project"]
    assert span.status.status_code == trace.StatusCode.ERROR
    assert span.attributes["error.type"] == "RuntimeError"
    # privacy: the exception message must not reach the span (no event, no attribute)
    assert not span.events
    assert "private" not in repr(dict(span.attributes))


def test_outbox_refused_ack_counts_fence_rejection_not_retry():
    # projection succeeds, then complete_evidence_delivery returns False (lease/fence lost)
    store = _store([{"id": 2, "delivery_token": "t"}], False)
    before_f = _count("evidence_outbox.qdrant", "fence_rejected")
    before_r = _count("evidence_outbox.qdrant", "retried")
    with pytest.raises(EvidenceGovernanceUnavailable):
        evidence_outbox_tasks._dispatch_observed(store, "qdrant", Mock(), lease_seconds=60)
    assert _count("evidence_outbox.qdrant", "fence_rejected") == before_f + 1
    assert _count("evidence_outbox.qdrant", "retried") == before_r


def test_outbox_claim_failure_is_distinguished():
    client = Mock()
    client.rpc.return_value.execute.side_effect = OSError("db down")
    before = _count("evidence_outbox.okf", "claim_error")
    with pytest.raises(OSError):
        evidence_outbox_tasks._dispatch_observed(
            EvidenceGovernanceStore(client), "okf", Mock(), lease_seconds=60
        )
    assert _count("evidence_outbox.okf", "claim_error") == before + 1


# ---- editorial media render ---------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["completed", "invalidated", "retry_or_failed", "idle"])
def test_media_render_task_counts_each_outcome(monkeypatch, exporter, outcome):
    monkeypatch.setattr(editorial_media_tasks.settings, "editorial_media_root", "/media")
    monkeypatch.setattr("app.telemetry_db._get_client", Mock())
    monkeypatch.setattr(
        "services.editorial.media_render.run_one_render", Mock(return_value=outcome)
    )
    monkeypatch.setattr(
        "services.editorial.media_render.editorial_media_root", Mock(return_value="/media")
    )
    before = _count("editorial_render", outcome)
    assert editorial_media_tasks.drain_editorial_render.run() == outcome
    assert _count("editorial_render", outcome) == before + 1
    assert _spans(exporter)["editorial_render.run"].attributes["workflow.outcome"] == outcome


def test_media_render_unexpected_error_is_counted_and_reraised(monkeypatch):
    monkeypatch.setattr(editorial_media_tasks.settings, "editorial_media_root", "/media")
    monkeypatch.setattr("app.telemetry_db._get_client", Mock())
    monkeypatch.setattr(
        "services.editorial.media_render.run_one_render", Mock(side_effect=ValueError("x"))
    )
    monkeypatch.setattr(
        "services.editorial.media_render.editorial_media_root", Mock(return_value="/media")
    )
    before = _count("editorial_render", "error")
    with pytest.raises(ValueError):
        editorial_media_tasks.drain_editorial_render.run()
    assert _count("editorial_render", "error") == before + 1


# ---- label hygiene ------------------------------------------------------------------------


def test_unknown_labels_raise_instead_of_minting_series():
    with pytest.raises(ValueError):
        wt.record_event("evidence_outbox.qdrant", "user:alice@example.com")
    with pytest.raises(ValueError):
        wt.record_event("tenant-123", "acked")


def test_free_text_attributes_are_dropped_from_spans(exporter):
    with wt.workflow_span("t.attr", note="Why am I so sad? please help", delivery_id=3):
        pass
    attrs = _spans(exporter)["t.attr"].attributes
    assert attrs["workflow.delivery_id"] == 3
    assert "workflow.note" not in attrs


# ---- Celery propagation: enqueue -> worker -----------------------------------------------


def test_trace_context_and_correlation_id_reach_the_worker(exporter):
    tracer = trace.get_tracer("test")
    headers: dict = {}
    with tracer.start_as_current_span("api.enqueue") as api_span:
        wt._inject_context(headers=headers)
        api_ctx = api_span.get_span_context()
    assert headers["traceparent"].split("-")[1] == f"{api_ctx.trace_id:032x}"
    assert headers["mg_correlation_id"] == f"{api_ctx.trace_id:032x}"

    # The worker sees message headers as attributes of task.request, but Celery's own
    # AMQP correlation_id (the task id) is set from message properties and must not be
    # confused with ours: deliver both, as Celery really does.
    task = SimpleNamespace(
        name="tasks.x", request=SimpleNamespace(**headers, correlation_id="celery-task-id")
    )
    wt._start_task_span(task_id="tid-1", task=task)
    assert wt.correlation_id_var.get() == headers["mg_correlation_id"]
    assert headers["mg_correlation_id"] in wt.log_context()
    wt._end_task_span(task_id="tid-1", task=task, state="SUCCESS")
    assert wt.correlation_id_var.get() is None

    run = _spans(exporter)["celery.run tasks.x"]
    assert run.context.trace_id == api_ctx.trace_id  # same trace as the API request
    assert run.parent.span_id == api_ctx.span_id
    assert run.attributes["workflow.correlation_id"] == headers["mg_correlation_id"]
    assert run.attributes["workflow.correlation_id"] != "celery-task-id"


def test_correlation_id_is_carried_even_without_a_trace():
    headers: dict = {}
    wt._inject_context(headers=headers)  # no active span: beat or tracing off
    assert len(headers["mg_correlation_id"]) == 32
    assert "traceparent" not in headers


def test_task_failure_state_marks_span_error_and_is_counted(exporter):
    task = SimpleNamespace(name="tasks.y", request=SimpleNamespace())
    before = (
        REGISTRY.get_sample_value(
            "guru_workflow_duration_seconds_count",
            {"workflow": "celery_task", "outcome": "failure"},
        )
        or 0.0
    )
    wt._start_task_span(task_id="tid-2", task=task)
    wt._end_task_span(task_id="tid-2", task=task, state="FAILURE")
    assert _spans(exporter)["celery.run tasks.y"].status.status_code == trace.StatusCode.ERROR
    after = REGISTRY.get_sample_value(
        "guru_workflow_duration_seconds_count",
        {"workflow": "celery_task", "outcome": "failure"},
    )
    assert after == before + 1


def test_signals_are_connected_by_celery_config():
    # Importing celery_config is what wires the publish-side hook into API and beat processes.
    from celery.signals import before_task_publish

    import celery_config  # noqa: F401

    # weak=False receivers are stored as the function itself, weak ones as a weakref.
    assert any(
        (r() if isinstance(r, __import__("weakref").ref) else r) is wt._inject_context
        for _, r in before_task_publish.receivers
    )


# ---- 26.3.9 replay: what a recorded outcome lets us reproduce ----------------------------


def _row(evidence_id: str, text: str) -> dict:
    return {
        "evidence_id": evidence_id,
        "source_id": "s",
        "text": text,
        "speaker_verified": True,
        "rights_status": "licensed",
        "retrieval_source": "canonical",
        "content_hash": hashlib.sha256(text.encode()).hexdigest(),
        "provenance": {"tenant_id": "t", "corpus_id": "c"},
    }


def test_recorded_span_ids_replay_to_identical_evidence_against_same_store():
    served = [{"clip_id": "e2"}, {"clip_id": "e1"}]
    record = build_answer_outcome(
        request_id="r1",
        route_decision="first_person_bridge",
        route_reason="x",
        grounding_state="grounded",
        citations=served,
        verification={"passed": True, "method": "m", "citations_verified": True},
        cache_hit=False,
        latency_ms=1,
        model_used=None,
    )
    rows = [_row("e1", "one"), _row("e2", "two")]

    def replay():
        client = Mock()
        client.rpc.return_value.execute.return_value.data = rows
        found = EvidenceGovernanceStore(client).resolve(
            record["span_ids"], corpus_id="c", tenant_id="t"
        )
        return {k: (v.text, v.content_hash) for k, v in sorted(found.items())}

    assert replay() == replay()
    assert set(replay()) == {"e1", "e2"}

    # Same record against a store where e2 was withdrawn: replay must DIFFER (and say why),
    # never silently serve the withdrawn span.
    client = Mock()
    client.rpc.return_value.execute.return_value.data = [rows[0]]
    withdrawn = EvidenceGovernanceStore(client).resolve(
        record["span_ids"], corpus_id="c", tenant_id="t"
    )
    assert set(withdrawn) == {"e1"}


def test_replay_record_carries_config_span_and_query_fingerprints():
    """§26.3.9: the outcome record now carries what a replay needs to prove equivalence.

    config_fingerprint comes from runtime_config_fingerprint(); span_versions carries the
    per-span source version and content hash; query_fingerprint is a caller-supplied keyed
    digest (never raw text) and stays None when the caller gave none.
    """
    record = build_answer_outcome(
        request_id="r",
        route_decision="first_person_bridge",
        route_reason="x",
        grounding_state="grounded",
        citations=[{"clip_id": "e1", "source_version": "3", "content_hash": "h1"}],
        verification={"passed": True, "method": "m", "citations_verified": True},
        cache_hit=False,
        latency_ms=1,
        model_used=None,
        query_fingerprint="abcd1234",
    )
    assert record["config_fingerprint"]
    assert record["span_versions"] == [
        {"span_id": "e1", "source_version": "3", "content_hash": "h1"}
    ]
    assert record["query_fingerprint"] == "abcd1234"


# ---- minor review fixes --------------------------------------------------------------


def test_graph_degraded_warning_is_throttled_but_counter_is_not(caplog):
    # Why: an outage degrades every request; the counter must stay exact while the WARNING
    # is limited to once per (stage, reason) per window, and no_driver warns only once.
    import logging

    from services import first_person_graph_expansion as exp

    def count(stage, reason):
        return (
            REGISTRY.get_sample_value(
                "guru_graph_degraded_total", {"stage": stage, "reason": reason}
            )
            or 0.0
        )

    exp._last_warned.clear()  # isolate from other tests that hit the same module state
    before = count("s_throttle", "r")
    with caplog.at_level(logging.DEBUG, logger=exp.logger.name):
        for _ in range(5):
            exp.record_graph_degraded("s_throttle", "r", "RuntimeError")
    assert count("s_throttle", "r") == before + 5
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=exp.logger.name):
        exp.record_graph_degraded("s_nodrv", "unavailable", "no_driver")
        # even past the window, a permanent no_driver state stays at DEBUG
        exp._last_warned[("s_nodrv", "unavailable")] -= 3600
        exp.record_graph_degraded("s_nodrv", "unavailable", "no_driver")
    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.DEBUG]

    caplog.clear()
    exp._last_warned[("s_throttle", "r")] -= 3600  # window elapsed
    with caplog.at_level(logging.DEBUG, logger=exp.logger.name):
        exp.record_graph_degraded("s_throttle", "r", "RuntimeError")
    assert caplog.records[0].levelno == logging.WARNING


def test_editorial_unknown_outcome_is_counted_as_error_not_raised(monkeypatch, caplog):
    # Why: the render already committed; raising here would fail a finished task.
    import logging

    import tasks.editorial_media_tasks as em

    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(em, "record_event", lambda w, e: seen.append((w, e)))
    monkeypatch.setattr(em.settings, "editorial_media_root", "/tmp/x", raising=False)
    import app.telemetry_db as tdb
    import services.editorial.media_render as mr

    monkeypatch.setattr(tdb, "_get_client", lambda: None)
    monkeypatch.setattr(mr, "EditorialMediaStore", lambda c: c)
    monkeypatch.setattr(mr, "editorial_media_root", lambda: "/tmp/x")
    monkeypatch.setattr(mr, "run_one_render", lambda s, r: "brand_new_outcome")
    task = getattr(em.drain_editorial_render, "run", em.drain_editorial_render)
    with caplog.at_level(logging.WARNING):
        assert task() == "brand_new_outcome"
    assert seen == [("editorial_render", "error")]
    assert "brand_new_outcome" in caplog.text


@pytest.mark.asyncio
async def test_whatsapp_evidence_refusal_is_logged_and_counted(caplog):
    # Why: this refusal used to return silently; it must leave a log line (no message text
    # or phone number) and a counter series so it is visible apart from the chat paths.
    import logging

    from services import chat_evidence
    from tests.test_evidence_contract_parity_20261204 import _drive_whatsapp_turn

    def count():
        return (
            REGISTRY.get_sample_value(
                "guru_canonical_evidence_unavailable_total", {"site": "whatsapp"}
            )
            or 0.0
        )

    async def refuse(_result):
        return False

    before = count()
    with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.WARNING):
        mp.setattr(chat_evidence, "pipeline_evidence_current", refuse)
        delivered, _ = await _drive_whatsapp_turn(mp)
    assert delivered is False
    assert count() == before + 1
    assert "reason=evidence_not_current" in caplog.text
    assert "what is suffering" not in caplog.text and "911234567890" not in caplog.text


def test_citation_support_fields_are_copied_only_when_correctly_typed():
    # Why: a wrong-typed related/is_answer/label must be dropped, never coerced (a "false"
    # string would otherwise be truthy and mislabel a related clip as an answer).
    from app.orchestrator import _coerce_citations

    base = {
        "source_url": "https://www.youtube.com/watch?v=vid00000001",
        "title": "Talk",
    }
    good = _coerce_citations([{**base, "related": True, "is_answer": False, "label": "Related"}])[0]
    assert (good.get("related"), good.get("is_answer"), good.get("label")) == (
        True,
        False,
        "Related",
    )
    bad = _coerce_citations([{**base, "related": "false", "is_answer": 1, "label": 7}])[0]
    for field in ("related", "is_answer", "label"):
        assert bad.get(field) is None, field
