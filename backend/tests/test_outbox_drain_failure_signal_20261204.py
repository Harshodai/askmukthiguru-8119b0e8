"""Drain task must fail visibly when a projection fails (§26.3.8/§26.9.6).

REAL vs FIXTURE: everything here is a fixture. The Celery task body is real
(`drain_evidence_outbox.run()`), but the outbox store, container and projections are
in-memory fakes monkeypatched in; no Redis/Qdrant/Memgraph/Postgres is contacted. This proves
the failure signalling logic, not live-store behaviour (the live outage runner does that).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.config import settings
from app.workflow_telemetry import WORKFLOW_EVENTS
from tasks.evidence_outbox_tasks import drain_evidence_outbox


class _Outbox:
    """Stands in for EvidenceGovernanceStore: one pending row per drain, lease released on error."""

    def __init__(self, *_a, **_k):
        self.pending = 1
        self.released = 0

    def dispatch_one(self, _target, handler, *, lease_seconds):
        if not self.pending:
            return False
        try:
            handler({"id": 1})
        except Exception:
            self.released += 1  # lease released, row stays retryable
            raise
        self.pending -= 1
        return True


def _count(target: str) -> float:
    return WORKFLOW_EVENTS.labels(
        workflow=f"evidence_outbox.{target}", event="projection_failed"
    )._value.get()


def _wire(monkeypatch, outbox, *, qdrant_apply, okf_apply):
    monkeypatch.setattr(settings, "canonical_evidence_collection", "c")
    monkeypatch.setattr(settings, "canonical_evidence_memgraph_projection_enabled", False)
    monkeypatch.setattr(settings, "canonical_evidence_okf_projection_enabled", True)
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: object())
    monkeypatch.setattr("app.dependencies.get_container", lambda: SimpleNamespace(qdrant_client=1))
    monkeypatch.setattr(
        "services.embedding_service.get_embedding_service",
        lambda: SimpleNamespace(encode_single=lambda _t: [0.0]),
    )
    monkeypatch.setattr("services.evidence_governance.EvidenceGovernanceStore", lambda _c: outbox)

    class _Q:
        def __init__(self, *_a, **_k):
            self.apply = qdrant_apply

    class _O:
        def __init__(self, *_a, **_k):
            self.apply = okf_apply

    monkeypatch.setattr("services.evidence_adapters.qdrant_projection.GovernedQdrantProjection", _Q)
    monkeypatch.setattr("services.evidence_adapters.okf_projection.GovernedOKFProjection", _O)


def _boom(_delivery):
    raise ConnectionError("qdrant refused")


def test_failed_target_raises_but_later_targets_still_run(monkeypatch):
    outbox = _Outbox()
    ran = []
    # qdrant is first and fails; okf must still be attempted before the task fails.
    _wire(monkeypatch, outbox, qdrant_apply=_boom, okf_apply=lambda d: ran.append(d))
    before_q, before_o = _count("qdrant"), _count("okf")

    with pytest.raises(RuntimeError, match=r"qdrant \(ConnectionError\)"):
        drain_evidence_outbox.run()

    assert ran == [{"id": 1}]  # okf ran despite the qdrant failure
    assert outbox.released == 1  # lease released for retry (kept behaviour)
    assert _count("qdrant") == before_q + 1
    assert _count("okf") == before_o  # healthy target is not counted as failed


def test_all_healthy_returns_counts_and_counts_nothing(monkeypatch):
    _wire(monkeypatch, _Outbox(), qdrant_apply=lambda d: None, okf_apply=lambda d: None)
    before = _count("qdrant")
    assert drain_evidence_outbox.run() == {"qdrant": 1, "okf": 0}  # one row, drained by qdrant
    assert _count("qdrant") == before


def test_error_message_has_exception_type_not_message(monkeypatch):
    _wire(monkeypatch, _Outbox(), qdrant_apply=_boom, okf_apply=lambda d: None)
    with pytest.raises(RuntimeError) as err:
        drain_evidence_outbox.run()
    assert "refused" not in str(err.value)  # messages can echo user text
