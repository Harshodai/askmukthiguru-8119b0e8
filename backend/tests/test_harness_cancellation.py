"""Tests for Task 4: cooperative threading.Event cancellation in UnifiedEvidenceHarness."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest


def test_harness_retrieve_and_verify_stops_before_expansion_and_rerank_when_cancelled():
    from domain.evidence_contract import EvidenceCandidate
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    cancel_ev = threading.Event()
    rerank_called = False
    expand_called = False

    candidate = EvidenceCandidate(
        evidence_id="ev-1",
        source_id="src-1",
        source_url="https://example.org/watch?v=123",
        source_version="v1",
        teacher_id="preethaji",
        speaker_verified=True,
        text="Stillness is the ground of clarity.",
        content_hash="h1",
        retrieval_source="qdrant",
        rights_status="licensed",
    )

    def fake_qdrant_search(**_kwargs):
        cancel_ev.set()
        return [candidate]

    def fake_expand(*_args, **_kwargs):
        nonlocal expand_called
        expand_called = True
        return []

    def fake_rerank(_q, docs):
        nonlocal rerank_called
        rerank_called = True
        return docs

    harness = UnifiedEvidenceHarness(
        qdrant_adapter=SimpleNamespace(search=fake_qdrant_search),
        memgraph_adapter=SimpleNamespace(
            discover_by_concepts=lambda *_a, **_kw: [],
            expand_from_evidence_ids=fake_expand,
        ),
        resolve_candidates=lambda ids: {"ev-1": candidate} if "ev-1" in ids else {},
        rerank_fn=fake_rerank,
        config=HarnessConfig(store_timeout_s=5.0, min_coverage_candidates=3, okf_enabled=False),
    )

    pkg = harness.retrieve_and_verify(
        query="What is stillness?",
        query_dense=[1.0, 0.0, 0.0],
        cancel_event=cancel_ev,
    )
    assert pkg.status == "abstained"
    assert pkg.abstain_reason == "cancelled"
    assert "harness:cancelled" in pkg.degraded_stores
    assert expand_called is False
    assert rerank_called is False


@pytest.mark.asyncio
async def test_retrieve_teaching_documents_sets_cancel_event_on_asyncio_cancel(monkeypatch):
    import services.chat_evidence as chat_evidence
    import services.unified_evidence_harness as harness_module

    seen_events: list[threading.Event] = []
    started = threading.Event()

    class SlowHarness:
        def retrieve_and_verify(self, **kwargs):
            ev = kwargs.get("cancel_event")
            assert isinstance(ev, threading.Event)
            seen_events.append(ev)
            started.set()
            ev.wait(timeout=2.0)
            return SimpleNamespace(
                evidence_items=[],
                source_discovery={},
                retrieval_strategy="vector",
                degraded_stores=["harness:cancelled"],
                abstain_reason="cancelled",
            )

    monkeypatch.setattr(
        "app.dependencies.get_container",
        lambda: SimpleNamespace(
            embedding=SimpleNamespace(
                encode=lambda texts: [[1.0, 0.0] for _ in texts],
                encode_single_full_async=lambda _q: asyncio.sleep(
                    0, result={"dense": [1.0, 0.0], "sparse": {}}
                ),
            ),
            qdrant_client=None,
            memgraph_driver=None,
        ),
    )
    monkeypatch.setattr(
        "services.evidence_adapters.qdrant_projection.governed_collection_name",
        lambda: "gov_col",
    )
    monkeypatch.setattr(
        harness_module,
        "build_governed_evidence_harness",
        lambda **_kw: SlowHarness(),
    )

    scope = SimpleNamespace(tenant_id="oneness", corpus_id="askmukthiguru", teacher_id=None)
    task = asyncio.create_task(
        chat_evidence.retrieve_teaching_documents("What is stillness?", scope, [], budget_s=2.0)
    )
    while not started.is_set() and not task.done():
        await asyncio.sleep(0.01)
    if task.done():
        await task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen_events and seen_events[0].is_set()
