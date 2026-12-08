"""Strict adapter from active canonical records to first-person source spans.

This is intentionally an opt-in adapter. A canonical record is not sufficient by
itself: callers must also supply the matching active result from the scoped
canonical resolver. All first-person coordinates and speaker evidence are read
from the registered record's ``provenance['first_person_span']`` payload. Missing
metadata is a refusal, never an invitation to infer coordinates or labels.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from domain.evidence_contract import CanonicalEvidenceRecord, EvidenceCandidate
from domain.first_person_context import SourceSpan
from domain.speaker_provenance import (
    CONFIRMING_CHOICE,
    METHOD_HUMAN_LISTEN_V1,
    speaker_write_violations,
    teacher_code,
)


class CanonicalFirstPersonMappingError(ValueError):
    """The registered evidence is not complete and current enough to map."""


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _record_value(record: CanonicalEvidenceRecord | Mapping[str, Any], key: str) -> Any:
    if isinstance(record, CanonicalEvidenceRecord):
        return getattr(record, key, None)
    return record.get(key)


def _is_exact_millisecond(value: int | None, seconds: float | int | None) -> bool:
    if type(value) is not int or type(seconds) not in (int, float):
        return False
    return abs(float(seconds) * 1000 - value) <= 1e-6


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _verified_teacher(*values: Any) -> str:
    """Resolve canonical teacher aliases and refuse conflicting identities."""
    resolved = [teacher_code(value) for value in values if value is not None and str(value).strip()]
    known = {value for value in resolved if value is not None}
    if len(known) != 1 or any(value is None for value in resolved):
        raise CanonicalFirstPersonMappingError(
            "active, canonical, and first-person teacher identities do not agree"
        )
    return next(iter(known))


def _video_id_from_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname
        not in {
            "youtube.com",
            "www.youtube.com",
        }
        or parsed.path != "/watch"
    ):
        raise CanonicalFirstPersonMappingError("canonical source must be a YouTube watch URL")
    ids = parse_qs(parsed.query).get("v", [])
    if len(ids) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{11}", ids[0]):
        raise CanonicalFirstPersonMappingError("canonical source has no unambiguous video ID")
    return ids[0]


def source_span_from_active_record(
    record: CanonicalEvidenceRecord | Mapping[str, Any],
    active: EvidenceCandidate | None,
    *,
    tenant_id: str,
    corpus_id: str,
) -> SourceSpan:
    """Map one persisted canonical video record only after an exact active join.

    ``active`` must be the row returned by ``EvidenceGovernanceStore.resolve``
    for the requested tenant and corpus. ``record`` must be its persisted
    ``canonical_evidence`` row, including the registered ``first_person_span``
    provenance payload. This function performs no ID, coordinate, transcript,
    rights, or speaker inference.
    """
    if active is None:
        raise CanonicalFirstPersonMappingError("evidence is not active in the requested scope")
    if not tenant_id.strip() or not corpus_id.strip():
        raise CanonicalFirstPersonMappingError("tenant and corpus scope are required")

    provenance = active.provenance
    if provenance.get("tenant_id") != tenant_id or provenance.get("corpus_id") != corpus_id:
        raise CanonicalFirstPersonMappingError("active evidence scope does not match request")
    if (
        active.rights_status != "licensed"
        or not str(provenance.get("rights_basis_ref") or "").strip()
    ):
        raise CanonicalFirstPersonMappingError("active evidence has no licensed rights basis")
    if active.verification_status != "human_verified" or active.speaker_verified is not True:
        raise CanonicalFirstPersonMappingError("active evidence has no current verified speaker")
    if not str(provenance.get("speaker_evidence_ref") or "").strip():
        raise CanonicalFirstPersonMappingError("active evidence has no speaker review reference")

    evidence_id = _record_value(record, "evidence_id")
    source_id = _record_value(record, "source_id")
    source_version = _record_value(record, "source_version")
    source_type = _record_value(record, "source_type")
    source_type = getattr(source_type, "value", source_type)
    source_url = _record_value(record, "canonical_uri")
    original_text = _record_value(record, "original_text")
    corrected_text = _record_value(record, "corrected_text")
    content_hash = _record_value(record, "content_hash")
    start_ms = _record_value(record, "start_time_ms")
    end_ms = _record_value(record, "end_time_ms")
    record_provenance = _record_value(record, "provenance")

    if corrected_text is not None:
        raise CanonicalFirstPersonMappingError("corrected text cannot replace verbatim evidence")
    if source_type != "video":
        raise CanonicalFirstPersonMappingError("first-person spans require a video source")
    if not isinstance(original_text, str) or not original_text:
        raise CanonicalFirstPersonMappingError("canonical original text is missing")
    if not isinstance(record_provenance, Mapping):
        raise CanonicalFirstPersonMappingError("registered first-person provenance is missing")
    raw_span = record_provenance.get("first_person_span")
    if not isinstance(raw_span, Mapping):
        raise CanonicalFirstPersonMappingError(
            "registered first-person span coordinates are missing"
        )
    active_release_id = provenance.get("release_id")
    active_release_checksum = provenance.get("release_checksum")
    if active_release_id is not None or active_release_checksum is not None:
        if (
            not isinstance(active_release_id, str)
            or not active_release_id.strip()
            or not isinstance(active_release_checksum, str)
            or not active_release_checksum.strip()
        ):
            raise CanonicalFirstPersonMappingError("active release identity is incomplete")
        record_release_id = _record_value(record, "release_id")
        record_release_checksum = _record_value(record, "release_checksum")
        if (
            not isinstance(record_release_id, str)
            or record_release_id != active_release_id
            or not isinstance(record_release_checksum, str)
            or record_release_checksum != active_release_checksum
        ):
            raise CanonicalFirstPersonMappingError(
                "canonical release identity differs from active release"
            )
    required_strings = (
        "evidence_id",
        "source_version",
        "video_id",
        "source_asset_id",
        "source_span_id",
        "parent_unit_id",
        "turn_id",
        "source_transcript_text",
        "verbatim_text",
        "transcript_hash",
        "source_text_hash",
        "source_url",
        "boundary_status",
        "completeness_status",
        "domain_rights_status",
        "caption_status",
        "voice_verification_method",
        "speaker_verification_status",
        "source_artifact_sha256",
        "chunker_version",
        "language",
    )
    if any(
        not isinstance(raw_span.get(key), str) or not raw_span[key].strip()
        for key in required_strings
    ):
        raise CanonicalFirstPersonMappingError(
            "registered first-person provenance fields are missing"
        )
    required_ints = (
        "turn_index",
        "source_span_index",
        "start_ms",
        "end_ms",
        "word_start",
        "word_end",
    )
    if any(type(raw_span.get(key)) is not int for key in required_ints):
        raise CanonicalFirstPersonMappingError(
            "registered first-person coordinates are not integers"
        )
    if raw_span.get("speaker_verified") is not True or raw_span.get("rights_cleared") is not True:
        raise CanonicalFirstPersonMappingError("registered span lacks verified speaker or rights")

    try:
        span = SourceSpan.model_validate(raw_span)
    except ValidationError as exc:  # Pydantic reports exact required-field and contract failures.
        raise CanonicalFirstPersonMappingError("registered first-person span is invalid") from exc

    exact_hash = _hash_text(original_text)
    if not isinstance(evidence_id, str) or not evidence_id or evidence_id != active.evidence_id:
        raise CanonicalFirstPersonMappingError("canonical evidence ID mismatch")
    if span.evidence_id != evidence_id:
        raise CanonicalFirstPersonMappingError("first-person evidence ID mismatch")
    if not isinstance(source_id, str) or not source_id or source_id != active.source_id:
        raise CanonicalFirstPersonMappingError("canonical source ID mismatch")
    if not isinstance(source_version, str) or not source_version:
        raise CanonicalFirstPersonMappingError("canonical source version is missing")
    if source_version != active.source_version or span.source_version != source_version:
        raise CanonicalFirstPersonMappingError("canonical source version mismatch")
    if (
        not isinstance(source_url, str)
        or source_url != active.source_url
        or span.source_url != source_url
    ):
        raise CanonicalFirstPersonMappingError("canonical source URL mismatch")
    if span.video_id != _video_id_from_url(source_url):
        raise CanonicalFirstPersonMappingError("first-person video ID differs from source URL")
    if active.source_type != "video" or active.text != original_text:
        raise CanonicalFirstPersonMappingError("active text or source type differs from original")
    if content_hash != exact_hash or active.content_hash != exact_hash:
        raise CanonicalFirstPersonMappingError("canonical content hash does not match exact text")
    if span.verbatim_text != original_text or span.source_text_hash != exact_hash:
        raise CanonicalFirstPersonMappingError("first-person quote differs from canonical original")
    if span.source_transcript_text == "" or span.start_ms != start_ms or span.end_ms != end_ms:
        raise CanonicalFirstPersonMappingError(
            "first-person source time or transcript is incomplete"
        )
    if type(start_ms) is not int or type(end_ms) is not int or end_ms <= start_ms:
        raise CanonicalFirstPersonMappingError("canonical source time is invalid")
    if not _is_exact_millisecond(start_ms, active.start_time) or not _is_exact_millisecond(
        end_ms, active.end_time
    ):
        raise CanonicalFirstPersonMappingError("active source time differs from registered span")
    record_teacher = _record_value(record, "teacher_id")
    provenance_teacher = record_provenance.get("teacher_id")
    record_teacher_claims = [
        value
        for value in (record_teacher, provenance_teacher)
        if value is not None and str(value).strip()
    ]
    if not record_teacher_claims:
        raise CanonicalFirstPersonMappingError("canonical teacher identity is missing")
    teacher = _verified_teacher(active.teacher_id, *record_teacher_claims, span.guru_id)
    nested_speaker = teacher_code(span.speaker_id)
    if nested_speaker is not None and nested_speaker != teacher:
        raise CanonicalFirstPersonMappingError(
            "nested speaker identity contradicts the active canonical teacher"
        )
    if span.voice_verification_method == METHOD_HUMAN_LISTEN_V1:
        if span.review_choice != CONFIRMING_CHOICE[teacher]:
            raise CanonicalFirstPersonMappingError(
                "speaker review choice does not confirm the active canonical teacher"
            )
    elif nested_speaker is None:
        raise CanonicalFirstPersonMappingError(
            "generic diarization identity requires a human review confirming the active teacher"
        )
    if span.speaker_verified is not True or span.speaker_verification_status != "verified":
        raise CanonicalFirstPersonMappingError("span has no verified speaker decision")
    if span.boundary_status.value not in ("verified", "repaired"):
        raise CanonicalFirstPersonMappingError("span boundary is not accepted")
    if span.completeness_status.value != "complete":
        raise CanonicalFirstPersonMappingError("span is not complete")
    if span.rights_cleared is not True or span.domain_rights_status != "licensed":
        raise CanonicalFirstPersonMappingError("span rights do not match the active release")
    record_language = _record_value(record, "language")
    if not isinstance(record_language, str) or not record_language:
        raise CanonicalFirstPersonMappingError("canonical source language is missing")
    if span.language != record_language:
        raise CanonicalFirstPersonMappingError("first-person source language differs from record")
    record_chunker = _record_value(record, "chunker_version")
    if (
        not isinstance(record_chunker, str)
        or not record_chunker
        or record_chunker == "unknown_legacy"
    ):
        raise CanonicalFirstPersonMappingError("canonical chunker version is not verified")
    if span.chunker_version != record_chunker:
        raise CanonicalFirstPersonMappingError("first-person chunker differs from canonical record")
    artifact_hash = span.source_artifact_sha256
    if not isinstance(artifact_hash, str) or not _SHA256_RE.fullmatch(artifact_hash):
        raise CanonicalFirstPersonMappingError("source media artifact hash is missing")
    if record_provenance.get("source_artifact_sha256") != artifact_hash:
        raise CanonicalFirstPersonMappingError("source media artifact hash is not registry-backed")

    speaker_payload = span.model_dump(mode="python")
    speaker_violations = speaker_write_violations(speaker_payload)
    if speaker_violations:
        raise CanonicalFirstPersonMappingError(
            "speaker verification provenance is incomplete: " + ", ".join(speaker_violations)
        )
    # ADR G8: the served span must carry the registry's source_id and the verified
    # scope. A payload that already names a different identity is corrupt: refuse,
    # never overwrite.
    for key, expected in (
        ("source_id", source_id),
        ("tenant_id", tenant_id),
        ("corpus_id", corpus_id),
    ):
        existing = getattr(span, key, None)
        if existing is not None and existing != expected:
            raise CanonicalFirstPersonMappingError(f"registered span {key} contradicts the record")
    update: dict[str, Any] = {
        "source_id": source_id,
        "tenant_id": tenant_id,
        "corpus_id": corpus_id,
    }
    # Row 26.4.7: recording length is copied only when the source record states
    # it (record-level provenance); a value inside the span payload is already
    # on ``span``. Never derived from end_ms; an invalid value is ignored, not
    # coerced, because duration only caps the playback pad.
    record_duration = record_provenance.get("duration_ms")
    if span.duration_ms is None and type(record_duration) is int and record_duration >= end_ms:
        update["duration_ms"] = record_duration
    return span.model_copy(update=update)


def source_spans_from_active_records(
    records: list[CanonicalEvidenceRecord | Mapping[str, Any]],
    active_by_id: Mapping[str, EvidenceCandidate],
    *,
    tenant_id: str,
    corpus_id: str,
) -> list[SourceSpan]:
    """Adapt a whole batch; any missing/stale row refuses the complete batch.

    Batch callers should pass records fetched from the canonical evidence store
    and the corresponding scoped ``EvidenceGovernanceStore.resolve`` result.
    Legacy ASR segments without a persisted registry record do not qualify.
    """
    spans: list[SourceSpan] = []
    seen: set[str] = set()
    for record in records:
        evidence_id = _record_value(record, "evidence_id")
        if not isinstance(evidence_id, str) or not evidence_id or evidence_id in seen:
            raise CanonicalFirstPersonMappingError("batch has missing or duplicate evidence IDs")
        seen.add(evidence_id)
        spans.append(
            source_span_from_active_record(
                record,
                active_by_id.get(evidence_id),
                tenant_id=tenant_id,
                corpus_id=corpus_id,
            )
        )
    if set(active_by_id) != seen:
        raise CanonicalFirstPersonMappingError("active batch does not match registered record set")
    return spans
