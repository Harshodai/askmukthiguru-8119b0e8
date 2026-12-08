"""Governed chat reports missing vector configuration without discarding other lanes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from domain.evidence_contract import EvidenceCandidate
from services.chat_evidence import retrieve_teaching_documents


@pytest.mark.asyncio
@pytest.mark.parametrize("collection,other_lane", [("", True), ("   ", False), ("governed", False)])
async def test_governed_qdrant_configuration_is_distinct_from_empty_results(
    monkeypatch, collection, other_lane
):
    import app.dependencies as dependencies
    import services.unified_evidence_harness as harness_module

    monkeypatch.setattr(settings, "canonical_evidence_collection", collection)
    monkeypatch.setattr(settings, "canonical_evidence_okf_projection_enabled", False)
    monkeypatch.setattr(
        dependencies,
        "get_container",
        lambda: SimpleNamespace(
            embedding=SimpleNamespace(
                encode_single_full_async=AsyncMock(return_value={"dense": [1.0, 0.0], "sparse": {}})
            ),
            qdrant_client=object(),
            memgraph_driver=object(),
        ),
    )
    candidate = EvidenceCandidate(
        evidence_id="e1",
        source_id="s1",
        source_url="https://example.org/source",
        source_version="1",
        teacher_id="preethaji",
        speaker_verified=True,
        text="A governed passage.",
        content_hash="hash",
        retrieval_source="graph",
        rights_status="licensed",
        provenance={},
    )
    adapters = []

    class FakeHarness:
        def __init__(self, **kwargs):
            adapters.append(kwargs)

        def retrieve_and_verify(self, **_kwargs):
            return SimpleNamespace(
                evidence_items=[candidate] if other_lane else [],
                source_discovery={},
                retrieval_strategy="graph" if other_lane else "vector",
                degraded_stores=[] if collection.strip() else ["qdrant:unconfigured"],
                abstain_reason=None if other_lane else "no_verified_evidence",
            )

    monkeypatch.setattr(harness_module, "UnifiedEvidenceHarness", FakeHarness)
    docs, trace = await retrieve_teaching_documents(
        "What is awareness?",
        SimpleNamespace(tenant_id="t", corpus_id="c", teacher_id=None),
        [],
        budget_s=2,
    )
    assert ("qdrant:unconfigured" in trace["degraded_stores"]) is (not collection.strip())
    assert "qdrant:unavailable" not in trace["degraded_stores"]
    assert adapters[0]["config"].qdrant_configured is bool(collection.strip())
    assert (adapters[0]["qdrant_adapter"] is None) is (not collection.strip())
    assert adapters[0]["memgraph_adapter"] is not None
    assert [doc["evidence_id"] for doc in docs] == (["e1"] if other_lane else [])
    assert trace["abstain_reason"] == (None if other_lane else "no_verified_evidence")


@pytest.mark.parametrize(
    "configured,graph,reason",
    [
        (False, True, "no_verified_evidence"),
        (False, False, "stores_unavailable"),
        (True, True, "stores_unavailable"),
    ],
)
def test_real_harness_distinguishes_missing_configuration_from_failure(configured, graph, reason):
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    def fail_search(**_):
        raise OSError("fixture")

    harness = UnifiedEvidenceHarness(
        qdrant_adapter=SimpleNamespace(search=fail_search) if configured else None,
        memgraph_adapter=SimpleNamespace(discover_by_concepts=lambda *a, **k: [])
        if graph
        else None,
        config=HarnessConfig(qdrant_configured=configured),
    )
    result = harness.retrieve_and_verify(
        query="What is awareness?", query_dense=[1.0], research_mode=True
    )
    assert result.abstain_reason == reason
    assert ("qdrant:unconfigured" in result.degraded_stores) is (not configured)
    assert ("qdrant:OSError" in result.degraded_stores) is configured
