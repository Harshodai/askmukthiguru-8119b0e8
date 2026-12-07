import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evaluation.governed_retrieval import evaluate_candidates


def package(*, evidence=(), status="answered", degraded=()):
    return SimpleNamespace(
        evidence_items=list(evidence),
        status=status,
        latency_ms=0.5,
        retrieval_strategy="fixture",
        degraded_stores=list(degraded),
        abstain_reason=None,
    )


def test_review_export_preserves_candidate_without_assigning_grade():
    evidence = SimpleNamespace(
        evidence_id="registered-passage",
        source_id="recording",
        source_version="1",
        content_hash="test-content-hash",
        teacher_id="teacher",
        speaker_verified=True,
        rights_status="licensed",
        provenance={"rights_basis_ref": "internal-reference"},
        source_url="https://example.invalid/recording",
        start_time=0,
        text="The registered passage.",
    )
    harness = Mock()
    harness.retrieve_and_verify.return_value = package(evidence=[evidence])
    report = evaluate_candidates(
        [{"id": "case", "query": "What is quiet reflection?", "expected_status": "answered"}],
        lambda _: [1.0],
        harness,
        research_mode=True,
    )
    assert report["mechanical_passed"]
    assert report["human_labeled_quality_status"] == "UNVERIFIED"
    [case] = report["candidate_cases_for_human_review"]
    assert case["top_evidence_id"] == evidence.evidence_id
    assert case["top_start_time_s"] == 0
    assert case["top_text_snippet"] == evidence.text
    assert "human_verdict" not in case
    [observation] = report["observations"]
    assert len(observation["evidence_fingerprints"][evidence.evidence_id]) == 64
    assert "internal-reference" not in json.dumps(report)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_url", "https://example.invalid/changed"),
        ("start_time", 42),
        ("text", "Changed text."),
        ("speaker_verified", False),
        ("rights_status", "revoked"),
    ],
)
def test_evidence_fingerprint_catches_citation_and_authority_drift(field, value):
    from evaluation.governed_retrieval import evidence_fingerprint

    evidence = SimpleNamespace(
        evidence_id="e",
        source_id="s",
        source_version="1",
        content_hash="unchanged",
        source_url="https://example.invalid/original",
        start_time=1,
        text="Original text.",
        speaker_verified=True,
        rights_status="licensed",
        provenance={},
    )
    before = evidence_fingerprint(evidence)
    setattr(evidence, field, value)
    assert evidence_fingerprint(evidence) != before


def test_mechanical_failures_account_for_every_case_without_leaking_driver_error():
    harness = Mock()
    harness.retrieve_and_verify.side_effect = [
        package(status="abstained", degraded=["memgraph:ServiceUnavailable"]),
        RuntimeError("private driver details"),
    ]
    cases = [
        {"id": "one", "query": "Reflection", "expected_status": "answered"},
        {"id": "two", "query": "Another question"},
        {"id": "three", "query": "Invalid input vector"},
    ]

    def embed(query):
        return [float("nan")] if query.startswith("Invalid") else [1.0]

    report = evaluate_candidates(cases, embed, harness)
    assert not report["mechanical_passed"]
    assert report["mechanical_failures"] == [
        {"item_id": "one", "reason": "degraded_store"},
        {"item_id": "one", "reason": "unexpected_status"},
        {"item_id": "two", "reason": "retrieval:RuntimeError"},
        {"item_id": "three", "reason": "embedding:ValueError"},
    ]


def test_duplicate_cases_fail_before_embedding():
    embed = Mock()
    harness = Mock()
    with pytest.raises(ValueError, match="duplicate"):
        evaluate_candidates([{"id": "one", "query": "Reflection"}] * 2, embed, harness)
    embed.assert_not_called()


def test_collection_fingerprint_detects_same_id_vector_and_payload_drift(monkeypatch):
    from qdrant_client.models import Record

    scripts = Path(__file__).resolve().parents[2] / "scripts" / "ops"
    monkeypatch.syspath_prepend(str(scripts))
    cli = importlib.import_module("run_governed_retrieval_eval")
    point = Record(
        id=1,
        vector={"passage_dense": [0.0, 1.0]},
        payload={"tenant_id": "tenant", "corpus_id": "corpus", "speaker_verified": True},
    )
    store = Mock()
    store.scroll.return_value = ([point], None)
    original = cli.collection_fingerprint(store, "governed_evidence_fixture", "tenant", "corpus")
    called = store.scroll.call_args.kwargs
    assert called["with_vectors"] and called["with_payload"]
    assert {condition.key: condition.match.value for condition in called["scroll_filter"].must} == {
        "tenant_id": "tenant",
        "corpus_id": "corpus",
    }
    for change in (
        {"vector": {"passage_dense": [1.0, 0.0]}},
        {"payload": {**point.payload, "speaker_verified": False}},
    ):
        store.scroll.return_value = ([point.model_copy(update=change)], None)
        changed = cli.collection_fingerprint(store, "governed_evidence_fixture", "tenant", "corpus")
        assert changed["ids_sha256"] == original["ids_sha256"]
        assert changed["points_sha256"] != original["points_sha256"]


def test_cli_reports_mechanical_failure_without_creating_review_packet(monkeypatch, tmp_path):
    scripts = Path(__file__).resolve().parents[2] / "scripts" / "ops"
    monkeypatch.syspath_prepend(str(scripts))
    cli = importlib.import_module("run_governed_retrieval_eval")
    output = tmp_path / "report.json"
    packet = tmp_path / "packet"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_governed_retrieval_eval.py",
            "--dataset",
            "cases.jsonl",
            "--collection",
            "governed_evidence_fixture",
            "--tenant",
            "fixture-tenant",
            "--corpus",
            "fixture-corpus",
            "--qdrant-url",
            "http://localhost:6333",
            "--memgraph-url",
            "bolt://localhost:7687",
            "--output",
            str(output),
            "--packet-dir",
            str(packet),
        ],
    )
    result = {"mechanical_passed": False, "mechanical_failures": [{"reason": "degraded_store"}]}
    monkeypatch.setattr(cli, "run", lambda _: result)

    assert cli.main() == 1
    assert json.loads(output.read_text(encoding="utf-8")) == result
    assert not packet.exists()
    with pytest.raises(SystemExit) as refused:
        cli.main()
    assert refused.value.code == 2
    assert json.loads(output.read_text(encoding="utf-8")) == result


@pytest.mark.parametrize("vector_answers", [True, False])
def test_vector_vs_graph_ablation_reports_graph_contribution(monkeypatch, vector_answers):
    from evaluation.governed_retrieval import evaluate_vector_vs_graph_ablation
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    def _ev(evidence_id: str, source_id: str, text: str) -> SimpleNamespace:
        return SimpleNamespace(
            evidence_id=evidence_id,
            source_id=source_id,
            source_version="1",
            content_hash=f"hash-{evidence_id}",
            teacher_id="preethaji",
            speaker_verified=True,
            rights_status="licensed",
            provenance={"rights_basis_ref": "ok"},
            source_url=f"https://example.invalid/{evidence_id}",
            start_time=0,
            text=text,
        )

    vec_item = _ev("vec-only-1", "src-vec", "Vector passage.")
    graph_item = _ev("graph-added-2", "src-graph", "Graph discovered passage.")

    class _FakeQdrant:
        def search(self, **_kwargs):
            return [SimpleNamespace(evidence_id=vec_item.evidence_id, score=0.9)]

    class _FakeMemgraph:
        def discover_by_concepts(self, *_args, **_kwargs):
            return [SimpleNamespace(evidence_id=graph_item.evidence_id, score=1.0)]

    resolved = {vec_item.evidence_id: vec_item, graph_item.evidence_id: graph_item}
    base = UnifiedEvidenceHarness(
        qdrant_adapter=_FakeQdrant(),
        memgraph_adapter=_FakeMemgraph(),
        okf_adapter=None,
        resolve_candidates=lambda ids: {eid: resolved[eid] for eid in ids if eid in resolved},
        config=HarnessConfig(require_licensed=True, require_speaker_verified=True),
    )

    def _fake_retrieve(self, *, query, query_dense, research_mode=False):
        if self._config.vector_only:
            if vector_answers:
                return package(evidence=[vec_item])
            return package(status="abstained")
        return package(evidence=[graph_item, vec_item])

    monkeypatch.setattr(UnifiedEvidenceHarness, "retrieve_and_verify", _fake_retrieve)
    ablation = evaluate_vector_vs_graph_ablation(
        [
            {
                "id": "case-1",
                "query": "What connects stillness and breath?",
                "expected_status": "answered",
            }
        ],
        lambda _: [1.0, 0.0],
        base,
        research_mode=True,
    )
    assert ablation["summary"]["total_cases"] == 1
    assert ablation["summary"]["vector_only_answered"] == int(vector_answers)
    assert ablation["summary"]["vector_only_mechanical_passed"] is True
    assert ablation["summary"]["comparable_cases"] == 1
    assert ablation["summary"]["combined_answered"] == 1
    assert ablation["summary"]["combined_added_evidence_count"] == (1 if vector_answers else 2)
    assert ablation["summary"]["top1_changed_count"] == 1
    expected_additions = ["graph-added-2"] if vector_answers else ["graph-added-2", "vec-only-1"]
    assert ablation["per_item"][0]["added_evidence_ids"] == expected_additions
    assert len(ablation["vector_only_observations"]) == 1
    assert ablation["combined_report"]["mechanical_passed"] is True


def test_vector_vs_graph_ablation_reuses_the_same_embedding_for_both_arms(monkeypatch):
    from evaluation.governed_retrieval import evaluate_vector_vs_graph_ablation
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    class _FakeQdrant:
        def search(self, **_kwargs):
            return []

    class _FakeMemgraph:
        def discover_by_concepts(self, *_args, **_kwargs):
            return []

    harness = UnifiedEvidenceHarness(
        qdrant_adapter=_FakeQdrant(),
        memgraph_adapter=_FakeMemgraph(),
        okf_adapter=None,
        resolve_candidates=lambda _ids: {},
        config=HarnessConfig(require_licensed=True, require_speaker_verified=True),
    )
    vectors_seen = []

    def _fake_retrieve(self, *, query, query_dense, research_mode=False):
        vectors_seen.append(list(query_dense))
        return package(evidence=[], status="abstained")

    monkeypatch.setattr(UnifiedEvidenceHarness, "retrieve_and_verify", _fake_retrieve)
    embed_calls = []

    def _changing_embed(query):
        embed_calls.append(query)
        return [float(len(embed_calls)), 1.0]

    result = evaluate_vector_vs_graph_ablation(
        [{"id": "case-1", "query": "same paired query"}],
        _changing_embed,
        harness,
        research_mode=True,
    )

    assert result["summary"]["total_cases"] == 1
    assert embed_calls == ["same paired query"]
    assert vectors_seen == [[1.0, 1.0]] * 8


def test_vector_vs_graph_ablation_does_not_count_failed_arm_as_empty_retrieval(monkeypatch):
    from evaluation.governed_retrieval import evaluate_vector_vs_graph_ablation
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    graph_evidence = SimpleNamespace(
        evidence_id="graph-item",
        source_id="source",
        source_version="1",
        content_hash="hash",
        teacher_id="teacher",
        speaker_verified=True,
        rights_status="licensed",
        provenance={},
        source_url="https://example.invalid/source",
        start_time=0,
        text="Evidence found by the combined arm.",
    )

    class _Qdrant:
        def search(self, **_kwargs):
            return []

    harness = UnifiedEvidenceHarness(
        qdrant_adapter=_Qdrant(),
        memgraph_adapter=object(),
        okf_adapter=None,
        resolve_candidates=lambda _ids: {},
        config=HarnessConfig(),
    )

    def _retrieve(self, *, query, query_dense, research_mode=False):
        if self._memgraph is None:
            raise RuntimeError("vector store unavailable")
        return package(evidence=[graph_evidence])

    monkeypatch.setattr(UnifiedEvidenceHarness, "retrieve_and_verify", _retrieve)
    result = evaluate_vector_vs_graph_ablation(
        [{"id": "case", "query": "question"}], lambda _: [1.0], harness
    )

    assert result["summary"]["vector_only_mechanical_passed"] is False
    assert result["summary"]["combined_mechanical_passed"] is True
    assert result["summary"]["combined_added_evidence_count"] == 0
    assert result["summary"]["top1_changed_count"] == 0
    assert result["summary"]["comparable_cases"] == 0
    assert result["per_item"][0]["comparison_status"] == "incomplete"
    assert result["per_item"][0]["top1_changed"] is False
    assert result["per_item"][0]["added_evidence_ids"] == []
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
    cli = importlib.import_module("run_governed_retrieval_eval")
    assert {"reason": "incomplete_ablation"} in cli._ablation_report(result)["mechanical_failures"]


def test_four_arm_ablation_isolates_stores_and_invalidates_one_sided_failure(monkeypatch):
    from evaluation.governed_retrieval import evaluate_vector_vs_graph_ablation
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    harness = UnifiedEvidenceHarness(
        qdrant_adapter=object(),
        memgraph_adapter=object(),
        okf_adapter=object(),
        resolve_candidates=lambda _ids: {},
        config=HarnessConfig(),
    )
    calls = []

    def retrieve(self, *, query, query_dense, research_mode):
        config = self._config
        arm = (
            "vector"
            if config.vector_only
            else (
                "combined"
                if config.graph_enabled and config.okf_enabled
                else "graph"
                if config.graph_enabled
                else "okf"
            )
        )
        calls.append((arm, list(query_dense), research_mode))
        if arm == "okf":
            return package(status="abstained", degraded=["okf:TimeoutError"])
        return package(status="abstained")

    monkeypatch.setattr(UnifiedEvidenceHarness, "retrieve_and_verify", retrieve)
    embed = Mock(return_value=[0.5, 0.25])
    result = evaluate_vector_vs_graph_ablation(
        [{"id": "one", "query": "question"}], embed, harness, research_mode=True
    )
    assert [call[0] for call in calls] == ["vector", "graph", "okf", "combined"] * 2
    assert all(call[1:] == ([0.5, 0.25], True) for call in calls)
    embed.assert_called_once_with("question")
    assert result["arm_comparisons"]["vector_graph"]["comparable_cases"] == 1
    assert result["arm_comparisons"]["vector_okf"]["comparable_cases"] == 0
    assert result["arm_reports"]["vector_okf"]["mechanical_failures"] == [
        {"item_id": "one", "reason": "degraded_store"}
    ]
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
    report = importlib.import_module("run_governed_retrieval_eval")._ablation_report(result)
    assert {"reason": "incomplete_ablation"} in report["mechanical_failures"]
    json.dumps(report)


def test_four_arm_ablation_calls_only_selected_real_harness_lanes(monkeypatch):
    from evaluation.governed_retrieval import evaluate_vector_vs_graph_ablation
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    qdrant = Mock()
    qdrant.search.return_value = []
    graph = Mock()
    graph.discover_by_concepts.return_value = []
    okf = Mock()
    okf.search.return_value = []
    harness = UnifiedEvidenceHarness(
        qdrant_adapter=qdrant,
        memgraph_adapter=graph,
        okf_adapter=okf,
        resolve_candidates=lambda _ids: {},
        config=HarnessConfig(),
    )
    original = UnifiedEvidenceHarness.retrieve_and_verify
    lane_counts = []

    def retrieve(self, **kwargs):
        before = (
            qdrant.search.call_count,
            graph.discover_by_concepts.call_count,
            okf.search.call_count,
        )
        result = original(self, **kwargs)
        after = (
            qdrant.search.call_count,
            graph.discover_by_concepts.call_count,
            okf.search.call_count,
        )
        lane_counts.append(tuple(end - start for start, end in zip(before, after)))
        return result

    monkeypatch.setattr(UnifiedEvidenceHarness, "retrieve_and_verify", retrieve)
    result = evaluate_vector_vs_graph_ablation(
        [{"id": "one", "query": "How can I find inner peace?"}],
        lambda _: [1.0, 0.0],
        harness,
        research_mode=True,
    )
    assert [(q > 0, g > 0, o > 0) for q, g, o in lane_counts] == [
        (True, False, False),
        (True, True, False),
        (True, False, True),
        (True, True, True),
    ] * 2
    assert all(arm["mechanical_passed"] for arm in result["arm_reports"].values())
    assert all(pair["comparable_cases"] == 1 for pair in result["arm_comparisons"].values())


def test_four_arm_replay_drift_fails_mechanical_gate(monkeypatch):
    from evaluation.governed_retrieval import evaluate_vector_vs_graph_ablation
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    harness = UnifiedEvidenceHarness(config=HarnessConfig())
    calls = []

    def retrieve(self, **kwargs):
        calls.append(1)
        return package(status="abstained" if len(calls) <= 4 else "crisis_preempted")

    monkeypatch.setattr(UnifiedEvidenceHarness, "retrieve_and_verify", retrieve)
    result = evaluate_vector_vs_graph_ablation(
        [{"id": "one", "query": "question"}], lambda _: [1.0], harness
    )
    assert all(not row["stable"] for row in result["replay_status"].values())
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
    report = importlib.import_module("run_governed_retrieval_eval")._ablation_report(result)
    assert {"reason": "ablation_replay_changed"} in report["mechanical_failures"]


def test_runner_scopes_graph_discovery_to_its_corpus_under_enforce(monkeypatch, tmp_path):
    """Sol P1: the runner built MemgraphEvidenceAdapter with tenant only. Under
    multitenancy_guard_mode=enforce the real adapter refuses that, and in log mode a
    mixed-corpus graph spends discovery limits on other corpora before canonical
    rejection, biasing the ablation arms. The real adapter must get args.corpus.
    """
    import argparse

    import neo4j
    import qdrant_client

    import app.telemetry_db as telemetry_db
    import evaluation.governed_retrieval as governed
    import services.embedding_service as embedding_service
    import services.unified_evidence_harness as harness_module
    from app.config import settings

    scripts = Path(__file__).resolve().parents[2] / "scripts" / "ops"
    monkeypatch.syspath_prepend(str(scripts))
    cli = importlib.import_module("run_governed_retrieval_eval")
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", lambda *a, **k: Mock())
    monkeypatch.setattr(qdrant_client, "QdrantClient", lambda *a, **k: Mock())
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: Mock())
    monkeypatch.setattr(cli, "collection_fingerprint", lambda *a: {"points": 1})
    monkeypatch.setattr(embedding_service, "get_embedding_service", lambda: Mock())
    built = {}

    class CapturingHarness:
        def __init__(self, **kwargs):
            built.update(kwargs)

    monkeypatch.setattr(harness_module, "UnifiedEvidenceHarness", CapturingHarness)
    monkeypatch.setattr(
        governed,
        "evaluate_candidates",
        lambda *a, **k: {"observations": [], "mechanical_failures": []},
    )
    dataset = tmp_path / "cases.jsonl"
    dataset.write_text('{"id": "c1", "question": "q"}\n', encoding="utf-8")
    args = argparse.Namespace(
        dataset=dataset,
        collection="governed_evidence_fixture",
        tenant="tenant-a",
        corpus="corpus-one",
        qdrant_url="http://localhost:6333",
        memgraph_url="bolt://localhost:7687",
        ablation=False,
        shadow_build_report=None,
    )

    cli.run(args)

    graph = built["memgraph_adapter"]
    assert graph._tenant_id == "tenant-a"
    assert graph._corpus_id == "corpus-one"
