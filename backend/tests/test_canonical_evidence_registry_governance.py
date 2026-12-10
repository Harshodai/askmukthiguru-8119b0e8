"""Rights and speaker decisions must survive ingestion validation without payload trust."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from domain.evidence_contract import (
    EvidenceCandidate,
    SourceType,
    content_sha256,
    make_evidence_id,
    make_source_id,
)
from services.canonical_evidence_registry import (
    CanonicalEvidenceRegistry,
    CanonicalSourceReleaseNotFound,
)
from services.evidence_governance import EvidenceGovernanceUnavailable, resolve_active_candidates

SOURCE_URL = "https://www.youtube.com/watch?v=fixture12345"
TEXT = "Awareness begins with observing the movement of thought."


class _FakeQuery:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self._filters: list[tuple[str, object]] = []

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column: str, value: object):
        self._filters.append((column, value))
        return self

    def execute(self):
        rows = [
            row
            for row in self._rows
            if all(row.get(column) == value for column, value in self._filters)
        ]
        return SimpleNamespace(data=rows)


class _FakeClient:
    def __init__(self, tables: dict[str, list[dict]]) -> None:
        self._tables = tables

    def table(self, name: str):
        return _FakeQuery(self._tables.get(name, []))


class _FakeGovernanceStore:
    """Duck-typed EvidenceGovernanceStore covering only the delegated reads/writes."""

    def __init__(
        self,
        *,
        tables: dict[str, list[dict]] | None = None,
        original: dict | None = None,
        candidates: dict[str, EvidenceCandidate] | None = None,
    ) -> None:
        self.client = _FakeClient(tables or {})
        self.original = original
        self.candidates = candidates or {}
        self.original_reads: list[str] = []
        self.resolve_calls: list[tuple[list[str], str | None, str | None]] = []
        self.withdrawn: list[tuple[str, str]] = []

    def get_original(self, evidence_id: str) -> dict | None:
        self.original_reads.append(evidence_id)
        return self.original

    def resolve(self, evidence_ids: list[str], *, corpus_id: str, tenant_id: str):
        self.resolve_calls.append((list(evidence_ids), corpus_id, tenant_id))
        return {eid: self.candidates[eid] for eid in evidence_ids if eid in self.candidates}

    def withdraw(self, release_id: str, reason: str) -> None:
        self.withdrawn.append((release_id, reason))


RELEASE_ID = "9f1c5d75-4d3f-4f5f-9a3e-0d5f4b3c2a10"


def _register(*, rights_status="licensed", rights_basis_ref="fixture/rights/123", segments=None):
    return CanonicalEvidenceRegistry(allow_in_memory=True).register_and_ingest(
        canonical_uri=SOURCE_URL,
        source_type=SourceType.VIDEO,
        title="Synthetic governance fixture",
        teacher_id="preethaji",
        rights_status=rights_status,
        rights_basis_ref=rights_basis_ref,
        segments=segments if segments is not None else [{"original_text": TEXT}],
    )


def _verified_segment(text: str = TEXT) -> dict:
    locator = "t:0-4000"
    source_id = make_source_id(SOURCE_URL)
    text_hash = content_sha256(text)
    evidence_id = make_evidence_id(
        source_id=source_id,
        source_version="1",
        segment_version="1",
        locator=locator,
        text_hash=text_hash,
    )
    return {
        "original_text": text,
        "start_time_ms": 0,
        "end_time_ms": 4000,
        "speaker_verified": True,
        "speaker_verification": {
            "evidence_id": evidence_id,
            "source_id": source_id,
            "source_version": "1",
            "content_hash": text_hash,
            "locator": locator,
            "speaker_id": "preethaji",
            "artifact": {
                "speaker_id": "preethaji",
                "speaker_verified": True,
                "speaker_verification_status": "verified",
                "voice_verification_method": "ecapa_voxceleb_windowed_v1",
                "voice_model_revision": "fixture-model-sha",
                "voice_score": 0.92,
                "voice_margin": 0.24,
                "voice_threshold_applied": {
                    "cosine_floor": 0.75,
                    "margin_threshold": 0.15,
                },
                "voice_calibration_id": "fixture-calibration-v1",
                "voice_window_check": "pass",
            },
        },
    }


def _candidate(evidence_id: str, *, source_version="1") -> EvidenceCandidate:
    return EvidenceCandidate(
        evidence_id=evidence_id,
        source_id=make_source_id(SOURCE_URL),
        source_type="video",
        teacher_id="preethaji",
        speaker_verified=True,
        text=TEXT,
        retrieval_source="qdrant",
        source_version=source_version,
        rights_status="licensed",
    )


def test_segment_payload_cannot_upgrade_unverified_source_rights():
    registry = CanonicalEvidenceRegistry(allow_in_memory=True)
    source, report = registry.register_and_ingest(
        canonical_uri=SOURCE_URL,
        source_type=SourceType.VIDEO,
        title="Synthetic governance fixture",
        teacher_id="preethaji",
        rights_status="unverified",
        rights_basis_ref="",
        segments=[{"original_text": TEXT, "rights_status": "licensed"}],
    )

    record = report.accepted_records[0]
    assert record.rights_status == "unverified"
    assert record.verification_status.value == "unverified"
    assert registry.is_candidate_active(_candidate(record.evidence_id)) == (
        False,
        "rights_unverified",
    )
    assert source.rights_status == "unverified"


def test_license_claim_without_source_rights_reference_is_not_eligible():
    registry = CanonicalEvidenceRegistry(allow_in_memory=True)
    _source, report = registry.register_and_ingest(
        canonical_uri=SOURCE_URL,
        source_type=SourceType.VIDEO,
        title="Synthetic governance fixture",
        teacher_id="preethaji",
        rights_status="licensed",
        rights_basis_ref="",
        segments=[{"original_text": TEXT, "rights_status": "licensed"}],
    )

    record = report.accepted_records[0]
    assert record.rights_status == "unverified"
    assert registry.is_candidate_active(_candidate(record.evidence_id)) == (
        False,
        "rights_unverified",
    )


@pytest.mark.parametrize("value", ["false", "true", 1, 0])
def test_non_boolean_speaker_claim_is_rejected(value):
    _source, report = _register(segments=[{"original_text": TEXT, "speaker_verified": value}])

    assert report.accepted_records == []
    assert [rejection.reason_code for rejection in report.rejections] == [
        "invalid_speaker_verification_type"
    ]


def test_boolean_speaker_claim_without_span_artifact_is_rejected():
    _source, report = _register(segments=[{"original_text": TEXT, "speaker_verified": True}])

    assert report.accepted_records == []
    assert report.rejections[0].reason_code == "speaker_verification_provenance_missing"


def test_speaker_artifact_must_match_the_exact_canonical_span():
    segment = _verified_segment()
    segment["speaker_verification"]["content_hash"] = "0" * 64
    _source, report = _register(segments=[segment])

    assert report.accepted_records == []
    assert report.rejections[0].reason_code == "speaker_verification_provenance_missing"


def test_complete_synthetic_span_artifact_is_retained_with_its_binding():
    _source, report = _register(segments=[_verified_segment()])

    record = report.accepted_records[0]
    proof = record.provenance["speaker_verification"]
    assert record.speaker_verified is True
    assert proof["evidence_id"] == record.evidence_id
    assert proof["source_id"] == record.source_id
    assert proof["source_version"] == record.source_version
    assert proof["content_hash"] == record.content_hash
    assert proof["locator"] == "t:0-4000"
    assert proof["artifact"]["voice_verification_method"] == "ecapa_voxceleb_windowed_v1"


def test_registry_eligibility_rejects_unknown_stale_and_withdrawn_evidence():
    registry = CanonicalEvidenceRegistry(allow_in_memory=True)
    source, report = registry.register_and_ingest(
        canonical_uri=SOURCE_URL,
        source_type=SourceType.VIDEO,
        title="Synthetic governance fixture",
        teacher_id="preethaji",
        rights_status="licensed",
        rights_basis_ref="fixture/rights/123",
        segments=[{"original_text": TEXT}],
    )
    record = report.accepted_records[0]

    assert registry.is_candidate_active(_candidate("missing")) == (
        False,
        "unregistered_evidence",
    )
    assert registry.is_candidate_active(_candidate(record.evidence_id, source_version="0")) == (
        False,
        "stale_source_version:0!=1",
    )
    assert registry.is_candidate_active(_candidate(record.evidence_id)) == (True, "ok")

    assert registry.withdraw_source(source.source_id, reason="synthetic revoke") == 1
    assert registry.is_candidate_active(_candidate(record.evidence_id)) == (
        False,
        "source_revoked",
    )


@pytest.mark.asyncio
async def test_missing_or_unavailable_database_never_returns_payload_candidates(monkeypatch):
    import app.telemetry_db as telemetry_db

    monkeypatch.setattr(telemetry_db, "_get_client", lambda: None)
    with pytest.raises(EvidenceGovernanceUnavailable, match="store is unavailable"):
        await resolve_active_candidates(["caller-claimed-evidence"])

    class _UnavailableClient:
        def rpc(self, *_args, **_kwargs):
            raise ConnectionError("synthetic registry outage")

    monkeypatch.setattr(telemetry_db, "_get_client", lambda: _UnavailableClient())
    with pytest.raises(EvidenceGovernanceUnavailable, match="lookup failed"):
        await resolve_active_candidates(["caller-claimed-evidence"])


def test_in_memory_canonical_registry_is_quarantined_and_production_forbidden(monkeypatch):
    from app.config import settings

    with pytest.raises(RuntimeError, match="governance_store"):
        CanonicalEvidenceRegistry()

    monkeypatch.setattr(settings, "is_production", True)
    with pytest.raises(RuntimeError, match="forbidden in production"):
        CanonicalEvidenceRegistry(allow_in_memory=True)


def test_outbox_event_contract_matches_sql_corpus_sync_outbox():
    registry = CanonicalEvidenceRegistry(allow_in_memory=True)
    source, _report = registry.register_and_ingest(
        canonical_uri=SOURCE_URL,
        source_type=SourceType.VIDEO,
        title="SQL Outbox Contract",
        teacher_id="preethaji",
        rights_status="licensed",
        rights_basis_ref="fixture/rights/outbox",
        segments=[{"original_text": TEXT}],
    )
    pending = registry.get_outbox(status="pending")
    assert pending and all(ev.event_type == "upsert_evidence" for ev in pending)
    stats = registry.dispatch_outbox(
        {"qdrant": lambda _e: None, "memgraph": lambda _e: None, "okf": lambda _e: None}
    )
    assert stats["completed"] == 3
    assert len(registry.get_outbox(status="completed")) == 3

    registry.withdraw_source(source.source_id, reason="rights revoked")
    revoked_pending = registry.get_outbox(status="pending")
    assert revoked_pending and all(ev.event_type == "revoke_source" for ev in revoked_pending)


def _canonical_evidence_row(**overrides) -> dict:
    row = {
        "evidence_id": "evid-1",
        "source_id": make_source_id(SOURCE_URL),
        "source_type": "video",
        "source_title": "Synthetic governance fixture",
        "canonical_uri": SOURCE_URL,
        "teacher_id": "preethaji",
        "original_text": TEXT,
        "start_time_ms": 0,
        "end_time_ms": 4000,
        "language": "en",
        "verification_status": "automated_candidate",
        "rights_status": "licensed",
        "speaker_verified": False,
        "source_version": "1",
        "transcript_version": "1",
        "segment_version": "1",
        "chunker_version": "boundary_v1:semantic",
        "content_hash": content_sha256(TEXT),
        "ingestion_model_version": "fixture",
        "provenance": {"tenant_id": "tenant", "corpus_id": "corpus"},
    }
    row.update(overrides)
    return row


def test_withdraw_source_passes_resolved_release_uuid_not_source_id():
    source_id = make_source_id(SOURCE_URL)
    store = _FakeGovernanceStore(
        tables={"canonical_evidence": [{"source_id": source_id, "release_id": RELEASE_ID}]}
    )
    registry = CanonicalEvidenceRegistry(governance_store=store)

    assert registry.withdraw_source(source_id, reason="rights revoked") == 1
    assert store.withdrawn == [(RELEASE_ID, "rights revoked")]


def test_withdraw_source_resolves_legacy_release_by_source_identity():
    source_id = make_source_id(SOURCE_URL)
    store = _FakeGovernanceStore(
        tables={
            "canonical_evidence": [{"source_id": source_id, "release_id": None}],
            "source_releases": [{"id": RELEASE_ID, "source_identity": source_id}],
        }
    )
    registry = CanonicalEvidenceRegistry(governance_store=store)

    assert registry.withdraw_source(source_id, reason="rights revoked") == 1
    assert store.withdrawn == [(RELEASE_ID, "rights revoked")]


def test_withdraw_source_fails_closed_when_source_has_no_release():
    store = _FakeGovernanceStore(tables={"canonical_evidence": [], "source_releases": []})
    registry = CanonicalEvidenceRegistry(governance_store=store)

    with pytest.raises(CanonicalSourceReleaseNotFound, match="withdrawal refused"):
        registry.withdraw_source(make_source_id(SOURCE_URL), reason="rights revoked")
    assert store.withdrawn == []


def test_get_record_delegates_to_injected_governance_store():
    store = _FakeGovernanceStore(original=_canonical_evidence_row())
    registry = CanonicalEvidenceRegistry(governance_store=store)

    record = registry.get_record("evid-1")

    assert store.original_reads == ["evid-1"]
    assert record is not None
    assert record.original_text == TEXT
    assert record.rights_status == "licensed"
    assert record.speaker_verified is False


def test_get_record_never_coerces_non_boolean_speaker_verification():
    store = _FakeGovernanceStore(original=_canonical_evidence_row(speaker_verified="true"))
    registry = CanonicalEvidenceRegistry(governance_store=store)

    record = registry.get_record("evid-1")

    assert record is not None
    assert record.speaker_verified is False


def test_resolve_delegates_to_injected_governance_store():
    candidate = _candidate("evid-1")
    store = _FakeGovernanceStore(candidates={"evid-1": candidate})
    registry = CanonicalEvidenceRegistry(governance_store=store)

    resolved = registry.resolve(["evid-1", "missing"], corpus_id="corpus", tenant_id="tenant")

    assert resolved == {"evid-1": candidate}
    assert store.resolve_calls == [(["evid-1", "missing"], "corpus", "tenant")]


def test_in_memory_resolve_excludes_withdrawn_records():
    registry = CanonicalEvidenceRegistry(allow_in_memory=True)
    source, report = registry.register_and_ingest(
        canonical_uri=SOURCE_URL,
        source_type=SourceType.VIDEO,
        title="Synthetic governance fixture",
        teacher_id="preethaji",
        rights_status="licensed",
        rights_basis_ref="fixture/rights/resolve",
        segments=[{"original_text": TEXT}],
    )
    evidence_id = report.accepted_records[0].evidence_id
    assert list(registry.resolve([evidence_id])) == [evidence_id]

    registry.withdraw_source(source.source_id, reason="rights revoked")

    assert registry.resolve([evidence_id]) == {}
