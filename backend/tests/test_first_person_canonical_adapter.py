"""Strict adapter checks for joining persisted canonical evidence to fp spans."""

from __future__ import annotations

import hashlib

import pytest

from domain.evidence_contract import CanonicalEvidenceRecord, EvidenceCandidate, SourceType
from domain.first_person_context import (
    BoundaryStatus,
    CompletenessStatus,
    ProvenanceKind,
    SourceSpan,
    SpeakerRole,
    TextOrigin,
    clip_text_hash,
    make_source_span_id,
)
from services.first_person_canonical_adapter import (
    CanonicalFirstPersonMappingError,
    source_span_from_active_record,
    source_spans_from_active_records,
)

TENANT = "fixture-tenant"
CORPUS = "fixture-corpus"
VIDEO_ID = "abcde123456"
SOURCE_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
TEXT = "Stillness reveals the movement of thought."
SOURCE_ID = "fixture-source"
EVIDENCE_ID = "fixture-evidence-v1"
SOURCE_VERSION = "1"
START_MS = 5_000
END_MS = 9_000
ARTIFACT_HASH = hashlib.sha256(b"synthetic source audio").hexdigest()
VIDEO_TRANSCRIPT_HASH = hashlib.sha256(b"synthetic full source transcript").hexdigest()


def _record(**overrides):
    provenance = {
        "source_artifact_sha256": ARTIFACT_HASH,
        "first_person_span": _span().model_dump(mode="json"),
    }
    values = {
        "evidence_id": EVIDENCE_ID,
        "source_id": SOURCE_ID,
        "teacher_id": "preethaji",
        "source_type": SourceType.VIDEO,
        "canonical_uri": SOURCE_URL,
        "original_text": TEXT,
        "start_time_ms": START_MS,
        "end_time_ms": END_MS,
        "verification_status": "human_verified",
        "rights_status": "licensed",
        "speaker_verified": True,
        "source_version": SOURCE_VERSION,
        "language": "en",
        "chunker_version": "boundary_v1:timed_caption",
        "content_hash": hashlib.sha256(TEXT.encode()).hexdigest(),
        "provenance": provenance,
    }
    values.update(overrides)
    return CanonicalEvidenceRecord(**values)


def _span(**overrides):
    span_id = make_source_span_id(
        guru_id="preethaji",
        video_id=VIDEO_ID,
        corpus_version="fp-context-shadow-v1",
        word_start=10,
        word_end=17,
        transcript_hash=VIDEO_TRANSCRIPT_HASH,
    )
    values = {
        "corpus_version": "fp-context-shadow-v1",
        "guru_id": "preethaji",
        "video_id": VIDEO_ID,
        "source_asset_id": "synthetic-audio-asset-1",
        "evidence_id": EVIDENCE_ID,
        "source_version": SOURCE_VERSION,
        "source_span_id": span_id,
        "parent_unit_id": "synthetic-parent-1",
        "turn_id": "synthetic-turn-10",
        "turn_index": 10,
        "source_span_index": 0,
        "start_ms": START_MS,
        "end_ms": END_MS,
        "word_start": 10,
        "word_end": 17,
        "speaker_id": "preethaji",
        "speaker_role": SpeakerRole.GURU,
        "speaker_verified": True,
        "source_transcript_text": "A synthetic source transcript. " + TEXT,
        "verbatim_text": TEXT,
        "transcript_hash": VIDEO_TRANSCRIPT_HASH,
        "source_text_hash": clip_text_hash(TEXT),
        "boundary_status": BoundaryStatus.VERIFIED,
        "completeness_status": CompletenessStatus.COMPLETE,
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "caption_status": "human_timed_source_caption",
        "provenance_kind": ProvenanceKind.SPEECH_TURN_SPAN,
        "voice_verification_method": "human_listen_v1",
        "speaker_verification_status": "verified",
        "reviewer_id": "reviewer-fixture",
        "reviewed_at": "2026-12-01T00:00:00Z",
        "review_guidelines_version": "fixture-v1",
        "reviewed_audio_sha256": ARTIFACT_HASH,
        "review_choice": "sri_preethaji",
        "source_url": SOURCE_URL,
        "source_artifact_sha256": ARTIFACT_HASH,
        "chunker_version": "boundary_v1:timed_caption",
        "language": "en",
        "text_origin": TextOrigin.HUMAN_EDIT,
    }
    values.update(overrides)
    return SourceSpan(**values)


def _active(**overrides):
    values = {
        "evidence_id": EVIDENCE_ID,
        "source_id": SOURCE_ID,
        "source_type": "video",
        "source_url": SOURCE_URL,
        "teacher_id": "preethaji",
        "speaker_verified": True,
        "text": TEXT,
        "start_time": START_MS / 1000,
        "end_time": END_MS / 1000,
        "retrieval_source": "canonical_registry",
        "source_version": SOURCE_VERSION,
        "verification_status": "human_verified",
        "rights_status": "licensed",
        "content_hash": hashlib.sha256(TEXT.encode()).hexdigest(),
        "provenance": {
            "tenant_id": TENANT,
            "corpus_id": CORPUS,
            "rights_basis_ref": "fixture-rights-decision",
            "speaker_evidence_ref": "fixture-speaker-review",
        },
    }
    values.update(overrides)
    return EvidenceCandidate(**values)


_DEFAULT = object()


def _map(record=None, active=_DEFAULT):
    return source_span_from_active_record(
        record or _record(),
        _active() if active is _DEFAULT else active,
        tenant_id=TENANT,
        corpus_id=CORPUS,
    )


def test_maps_exact_active_registered_record_to_span():
    result = _map()
    assert result.evidence_id == EVIDENCE_ID
    assert result.source_version == SOURCE_VERSION
    assert result.verbatim_text == TEXT
    assert result.start_ms == START_MS
    assert result.end_ms == END_MS
    assert result.source_artifact_sha256 == ARTIFACT_HASH


def test_human_review_must_confirm_active_teacher_not_nested_speaker():
    # The shared rule alone accepts this: its first teacher candidate is speaker_id.
    # The adapter must also compare that identity with the active canonical teacher.
    span = _span(speaker_id="krishnaji", review_choice="sri_krishnaji")
    record = _record(
        provenance={
            "source_artifact_sha256": ARTIFACT_HASH,
            "first_person_span": span.model_dump(mode="json"),
        }
    )
    with pytest.raises(CanonicalFirstPersonMappingError, match="speaker identity contradicts"):
        _map(record=record)


def test_review_choice_must_confirm_active_teacher_for_generic_diarization_id():
    span = _span(speaker_id="speaker_17", review_choice="sri_krishnaji")
    record = _record(
        provenance={
            "source_artifact_sha256": ARTIFACT_HASH,
            "first_person_span": span.model_dump(mode="json"),
        }
    )
    with pytest.raises(CanonicalFirstPersonMappingError, match="review choice does not confirm"):
        _map(record=record)


def test_generic_diarization_id_is_allowed_when_review_confirms_active_teacher():
    span = _span(speaker_id="speaker_17")
    record = _record(
        provenance={
            "source_artifact_sha256": ARTIFACT_HASH,
            "first_person_span": span.model_dump(mode="json"),
        }
    )
    assert _map(record=record).speaker_id == "speaker_17"


def test_opaque_ecapa_with_matching_choice_is_still_refused_without_human_listen():
    span = _span(
        speaker_id="speaker_17",
        voice_verification_method="ecapa_voxceleb_span_slice_v2",
        voice_model_revision="pinned-model-revision",
        voice_calibration_id="fixture-calibration",
        voice_score=0.91,
        voice_margin=0.12,
        voice_threshold_applied={"cosine_floor": 0.75, "margin_threshold": 0.08},
        reviewer_id=None,
        reviewed_at=None,
        reviewed_audio_sha256=None,
        review_choice="sri_preethaji",
    )
    record = _record(
        provenance={
            "source_artifact_sha256": ARTIFACT_HASH,
            "first_person_span": span.model_dump(mode="json"),
        }
    )
    with pytest.raises(CanonicalFirstPersonMappingError, match="generic diarization identity"):
        _map(record=record)


def test_teacher_id_from_registry_provenance_is_used_when_column_is_null():
    record = _record().model_dump(mode="python")
    record["teacher_id"] = None
    record["provenance"]["teacher_id"] = "Sri Preethaji"

    assert _map(record=record).guru_id == "preethaji"


def test_record_without_teacher_identity_is_refused():
    record = _record().model_dump(mode="python")
    record["teacher_id"] = None
    record["provenance"].pop("teacher_id", None)

    with pytest.raises(CanonicalFirstPersonMappingError, match="teacher identity is missing"):
        _map(record=record)


def test_record_teacher_column_and_provenance_must_not_contradict():
    record = _record().model_dump(mode="python")
    record["provenance"]["teacher_id"] = "krishnaji"

    with pytest.raises(CanonicalFirstPersonMappingError, match="teacher identities do not agree"):
        _map(record=record)


def test_active_release_identity_must_match_persisted_canonical_row():
    release_id = "fixture-release-id"
    release_checksum = "fixture-release-checksum"
    active = _active(
        provenance={
            "tenant_id": TENANT,
            "corpus_id": CORPUS,
            "rights_basis_ref": "fixture-rights-decision",
            "speaker_evidence_ref": "fixture-speaker-review",
            "release_id": release_id,
            "release_checksum": release_checksum,
        }
    )
    record = _record().model_dump(mode="python")
    record["release_id"] = release_id
    record["release_checksum"] = release_checksum
    assert (
        source_span_from_active_record(
            record, active, tenant_id=TENANT, corpus_id=CORPUS
        ).evidence_id
        == EVIDENCE_ID
    )

    record["release_id"] = "different-release"
    with pytest.raises(CanonicalFirstPersonMappingError, match="release identity differs"):
        source_span_from_active_record(record, active, tenant_id=TENANT, corpus_id=CORPUS)

    record["release_id"] = release_id
    record.pop("release_checksum")
    with pytest.raises(CanonicalFirstPersonMappingError, match="release identity differs"):
        source_span_from_active_record(record, active, tenant_id=TENANT, corpus_id=CORPUS)


@pytest.mark.parametrize(
    "record_change,active_change",
    [
        ({"source_version": "2"}, {}),
        ({"canonical_uri": "https://www.youtube.com/watch?v=zzzzz123456"}, {}),
        ({"original_text": "Changed source wording."}, {}),
        ({"content_hash": "0" * 64}, {}),
        ({"start_time_ms": START_MS + 1}, {}),
        ({"end_time_ms": END_MS - 1}, {}),
        ({"corrected_text": "An edited sentence."}, {}),
        ({}, {"source_version": "2"}),
        ({}, {"text": "Changed active wording."}),
        ({}, {"start_time": (START_MS + 1) / 1000}),
        ({}, {"end_time": (END_MS - 1) / 1000}),
        ({}, {"source_id": "other-source"}),
        ({}, {"teacher_id": "krishnaji"}),
        ({}, {"speaker_verified": False}),
        ({}, {"verification_status": "unverified"}),
        ({}, {"rights_status": "unverified"}),
        ({}, {"provenance": {"tenant_id": "other", "corpus_id": CORPUS}}),
        ({}, {"provenance": {"tenant_id": TENANT, "corpus_id": "other"}}),
        (
            {},
            {
                "provenance": {
                    "tenant_id": TENANT,
                    "corpus_id": CORPUS,
                    "speaker_evidence_ref": "fixture-speaker-review",
                }
            },
        ),
    ],
)
def test_refuses_mismatched_or_unapproved_canonical_row(record_change, active_change):
    record = _record(**record_change)
    active = _active(**active_change)
    with pytest.raises(CanonicalFirstPersonMappingError):
        _map(record=record, active=active)


@pytest.mark.parametrize(
    "span_change",
    [
        {"evidence_id": None},
        {"source_version": None},
        {"source_asset_id": ""},
        {"word_end": 0},
        {"source_artifact_sha256": None},
        {"caption_status": ""},
        {"completeness_status": CompletenessStatus.FRAGMENT},
        {"boundary_status": BoundaryStatus.UNCERTAIN},
        {"domain_rights_status": "unverified"},
        {"speaker_verified": False},
        {"voice_verification_method": None},
        {"reviewed_audio_sha256": None},
        {"source_url": "https://www.youtube.com/watch?v=zzzzz123456"},
    ],
)
def test_refuses_incomplete_or_inconsistent_first_person_provenance(span_change):
    span = _span().model_dump(mode="json")
    span.update(span_change)
    record = _record(
        provenance={
            "source_artifact_sha256": ARTIFACT_HASH,
            "first_person_span": span,
        }
    )
    with pytest.raises(CanonicalFirstPersonMappingError):
        _map(record=record)


def test_refuses_withdrawn_or_wrongly_scoped_record():
    with pytest.raises(CanonicalFirstPersonMappingError, match="not active"):
        _map(active=None)
    with pytest.raises(CanonicalFirstPersonMappingError, match="scope"):
        source_span_from_active_record(
            _record(), _active(), tenant_id="other-tenant", corpus_id=CORPUS
        )


def test_refuses_missing_persisted_first_person_provenance():
    record = _record(provenance={"source_artifact_sha256": ARTIFACT_HASH})
    with pytest.raises(CanonicalFirstPersonMappingError, match="coordinates are missing"):
        _map(record=record)


def test_batch_adapter_requires_complete_active_registry_join():
    record = _record()
    active = _active()
    assert source_spans_from_active_records(
        [record], {EVIDENCE_ID: active}, tenant_id=TENANT, corpus_id=CORPUS
    ) == [
        # The adapter stamps the registry identity + verified scope (ADR G8) and
        # nothing else: duration_ms stays None because the record states none.
        _span(source_id=SOURCE_ID, tenant_id=TENANT, corpus_id=CORPUS)
    ]
    with pytest.raises(CanonicalFirstPersonMappingError, match="not active"):
        source_spans_from_active_records([record], {}, tenant_id=TENANT, corpus_id=CORPUS)
    with pytest.raises(CanonicalFirstPersonMappingError, match="record set"):
        source_spans_from_active_records(
            [record], {EVIDENCE_ID: active, "extra": active}, tenant_id=TENANT, corpus_id=CORPUS
        )


def test_duration_ms_is_copied_only_when_the_record_states_it():
    # Row 26.4.7: recording length, never synthesised from end_ms.
    assert _map().duration_ms is None
    provenance = {
        "source_artifact_sha256": ARTIFACT_HASH,
        "first_person_span": _span().model_dump(mode="json"),
        "duration_ms": 600_000,
    }
    assert _map(record=_record(provenance=provenance)).duration_ms == 600_000
    # A duration shorter than the span's own end cannot be a recording length.
    provenance["duration_ms"] = END_MS - 1
    assert _map(record=_record(provenance=provenance)).duration_ms is None


def test_span_naming_a_different_source_id_is_refused():
    span = _span(source_id="some-other-source").model_dump(mode="json")
    record = _record(
        provenance={"source_artifact_sha256": ARTIFACT_HASH, "first_person_span": span}
    )
    with pytest.raises(CanonicalFirstPersonMappingError, match="source_id contradicts"):
        _map(record=record)
