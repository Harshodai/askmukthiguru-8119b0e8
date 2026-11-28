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
