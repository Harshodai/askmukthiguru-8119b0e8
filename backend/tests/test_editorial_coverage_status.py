"""Editorial coverage does not equate historical rows or outages with a corpus gap."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.api.editorial import _book_coverage_status
from services.editorial.editorial_service import EditorialIntelligenceService, LaneResults


@pytest.mark.parametrize(
    "registration,projection,expected",
    [
        ("none", "unknown", "No active licensed book"),
        ("unknown", "unknown", "registration could not be established"),
        ("present", "present", "Some active licensed book"),
        ("present", "none", "none was found"),
        ("present", "unknown", "projection availability is unknown"),
    ],
)
def test_opportunity_note_reports_scope_not_completeness(registration, projection, expected):
    service = EditorialIntelligenceService(
        search_fn=lambda *_: [],
        seeker_demand_fn=lambda: [{"topic": "awareness", "query_count": 3}],
        ingestion_status_fn=lambda: {
            "book_registration": registration,
            "book_projection": projection,
        },
    )
    [opportunity] = service.discover_opportunities()
    assert expected in opportunity.ingestion_completeness_note
    assert "All registered source formats" not in opportunity.ingestion_completeness_note
    assert (opportunity.opportunity_type == "missing_source_ingestion") is (registration == "none")


def test_retrieval_failure_does_not_claim_source_absence():
    service = EditorialIntelligenceService(
        search_fn=lambda *_: LaneResults([], ["qdrant:unavailable"]),
        seeker_demand_fn=lambda: [{"topic": "awareness", "query_count": 3}],
        ingestion_status_fn=lambda: {"book_registration": "none", "book_projection": "unknown"},
    )
    [opportunity] = service.discover_opportunities()
    assert opportunity.opportunity_type == "coverage_unknown"
    assert "retrieval was degraded" in opportunity.rationale


def test_registration_failure_is_unknown_and_does_not_query_projection():
    db = MagicMock()
    db.table.side_effect = RuntimeError("unavailable")
    qdrant = MagicMock()
    assert _book_coverage_status(db, qdrant, "governed_evidence_x", "tenant", "corpus") == {
        "book_registration": "unknown",
        "book_projection": "unknown",
    }
    qdrant.scroll.assert_not_called()


def test_current_registry_and_projection_are_separate(monkeypatch):
    db = MagicMock()
    query = db.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.range.return_value
    query.execute.return_value.data = [{"evidence_id": "old"}, {"evidence_id": "current"}]
    store = MagicMock()
    store.resolve.return_value = {"current": SimpleNamespace()}
    monkeypatch.setattr("app.api.editorial.EvidenceGovernanceStore", lambda _: store)
    adapter = MagicMock()
    adapter.fetch_by_ids.return_value = {}
    monkeypatch.setattr("app.api.editorial.QdrantEvidenceAdapter", lambda *a, **kw: adapter)
    assert _book_coverage_status(db, object(), "governed_evidence_x", "tenant", "corpus") == {
        "book_registration": "present",
        "book_projection": "none",
    }
    store.resolve.assert_called_once_with(
        ["old", "current"], corpus_id="corpus", tenant_id="tenant"
    )
    adapter.fetch_by_ids.assert_called_once_with(["current"])
    adapter.fetch_by_ids.side_effect = RuntimeError("qdrant offline")
    assert (
        _book_coverage_status(db, object(), "governed_evidence_x", "tenant", "corpus")[
            "book_projection"
        ]
        == "unknown"
    )


@pytest.mark.parametrize(
    "collection, overrides, expected",
    [
        ("governed_evidence_x", {}, "present"),
        ("governed_evidence_x", {"source_id": "other"}, "none"),
        ("governed_evidence_x", {"source_release_checksum": "stale"}, "none"),
        ("governed_evidence_x", {"verbatim_text": "Modified text"}, "none"),
        ("governed_evidence_x", {"tenant_id": "other"}, "none"),
        ("legacy_books", {}, "unknown"),
    ],
)
def test_book_coverage_checks_governed_payload_against_registry(
    monkeypatch, collection, overrides, expected
):
    import hashlib

    passage = "Canonical book passage."
    checksum = hashlib.sha256(passage.encode()).hexdigest()
    candidate = SimpleNamespace(
        content_hash=checksum,
        source_version="1",
        source_id="book-source",
        provenance={"release_checksum": "release-hash"},
    )
    store = MagicMock()
    store.resolve.return_value = {"book-id": candidate}
    monkeypatch.setattr("app.api.editorial.EvidenceGovernanceStore", lambda _: store)
    db = MagicMock()
    query = db.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.range.return_value
    query.execute.return_value.data = [{"evidence_id": "book-id"}]
    payload = {
        "evidence_id": "book-id",
        "tenant_id": "tenant",
        "corpus_id": "corpus",
        "source_id": "book-source",
        "source_type": "book",
        "source_url": "https://example.invalid/book",
        "source_release_version": "1",
        "source_release_checksum": "release-hash",
        "source_text_hash": checksum,
        "domain_rights_status": "licensed",
        "verbatim_text": passage,
        **overrides,
    }
    qdrant = MagicMock()
    qdrant.scroll.return_value = ([SimpleNamespace(id="point", payload=payload)], None)

    assert _book_coverage_status(db, qdrant, collection, "tenant", "corpus") == {
        "book_registration": "present",
        "book_projection": expected,
    }
    if collection == "legacy_books":
        qdrant.scroll.assert_not_called()


@pytest.mark.parametrize(
    "sources, expected",
    [
        (["s1", "s1", "s1"], "single_source_depth"),
        (["s1", "s2", "s1"], "cross_source_synthesis"),
    ],
)
def test_synthesis_opportunities_require_independent_sources(sources, expected):
    service = EditorialIntelligenceService(
        search_fn=lambda *_: [
            SimpleNamespace(evidence_id=str(index), source_id=source)
            for index, source in enumerate(sources)
        ],
        seeker_demand_fn=lambda: [{"topic": "awareness", "query_count": 3}],
    )
    [opportunity] = service.discover_opportunities()
    assert opportunity.opportunity_type == expected
