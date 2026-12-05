"""Rights and speaker decisions must survive ingestion validation without payload trust."""

from __future__ import annotations

import pytest

from domain.evidence_contract import (
    EvidenceCandidate,
    SourceType,
    content_sha256,
    make_evidence_id,
    make_source_id,
)
from services.canonical_evidence_registry import CanonicalEvidenceRegistry
from services.evidence_governance import EvidenceGovernanceUnavailable, resolve_active_candidates

SOURCE_URL = "https://www.youtube.com/watch?v=fixture12345"
TEXT = "Awareness begins with observing the movement of thought."


def _register(*, rights_status="licensed", rights_basis_ref="fixture/rights/123", segments=None):
    return CanonicalEvidenceRegistry().register_and_ingest(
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
    registry = CanonicalEvidenceRegistry()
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
    registry = CanonicalEvidenceRegistry()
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
    registry = CanonicalEvidenceRegistry()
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
