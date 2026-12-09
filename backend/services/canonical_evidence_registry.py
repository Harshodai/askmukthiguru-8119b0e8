"""Canonical Evidence Registry, Data Quality Gate, Outbox Sync, Takedowns & Replay.

Implements Parts 3, 4, and 11:
- Immutable original source records (never silently overwritten).
- Versioned corrections tracked in ``EvidenceCorrection`` preserving history.
- Ingestion quality gate (duplicate content hash, timestamp monotonicity,
  transcription confidence, speaker attribution, missing segment gaps, DLQ).
- Event-driven synchronization outbox with idempotent consumer checkpoints,
  retry/DLQ recovery, stale-index detection, and source withdrawal propagation.
- Deterministic replay snapshot construction from provenance coordinates.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from domain.evidence_contract import (
    CanonicalEvidenceRecord,
    EvidenceCandidate,
    SourceType,
    VerificationStatus,
    content_sha256,
    make_evidence_id,
    make_source_id,
)
from domain.speaker_provenance import speaker_write_violations
from services.guru_registry import founder_ids

logger = logging.getLogger(__name__)


class CanonicalEligibilityError(ValueError):
    """Raised when an evidence candidate fails authoritative canonical registry verification."""


class CanonicalSourceReleaseNotFound(KeyError):
    """Raised when a source has no registered release, so withdrawal must fail closed."""


class CorpusSourceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    source_type: SourceType
    canonical_uri: str
    title: str
    description: str = ""
    default_teacher_id: str | None = None
    rights_status: Literal["unverified", "licensed", "quarantined", "revoked"] = "unverified"
    rights_basis_ref: str = ""
    publication_date: str | None = None
    content_hash: str
    active_version: str = "1"
    processing_status: Literal[
        "pending", "processing", "completed", "partial", "failed", "withdrawn"
    ] = "pending"
    provenance: dict[str, Any] = Field(default_factory=dict)
    ingested_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class EvidenceCorrection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    correction_id: str
    evidence_id: str
    prior_text: str
    corrected_text: str
    reason: str
    corrected_by: str
    approved_by: str | None = None
    version_seq: int = 1
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class QualityRejection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rejection_id: str
    source_id: str
    reason_code: str
    detail: str
    severity: Literal["warning", "error"] = "error"
    segment_locator: str = ""
    payload_ref: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class OutboxEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    target_store: Literal["qdrant", "memgraph", "okf", "all"]
    event_type: Literal["upsert_evidence", "revoke_source", "update_rights", "resegment"]
    source_id: str
    evidence_id: str | None = None
    target_version: str = "1"
    payload: dict[str, Any] = Field(default_factory=dict)
    status: Literal["pending", "processing", "completed", "dead_letter"] = "pending"
    retry_count: int = 0
    max_retries: int = 3
    last_error: str = ""
    idempotency_key: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    processed_at: datetime | None = None


@dataclass(frozen=True)
class QualityReport:
    passed: bool
    accepted_records: list[CanonicalEvidenceRecord]
    rejections: list[QualityRejection] = field(default_factory=list)
    coverage_status: Literal["complete", "partial", "failed"] = "complete"
    detected_gaps: list[str] = field(default_factory=list)


class IngestionQualityValidator:
    """Validates multi-format source segments before insertion into canonical_evidence."""

    def __init__(
        self,
        *,
        min_text_chars: int = 12,
        min_transcription_confidence: float = 0.35,
        max_timestamp_gap_ms: int = 120_000,
    ) -> None:
        self._min_text_chars = min_text_chars
        self._min_conf = min_transcription_confidence
        self._max_gap_ms = max_timestamp_gap_ms

    def validate_batch(
        self,
        *,
        source: CorpusSourceRecord,
        segments: Iterable[dict[str, Any]],
        existing_hashes: set[str] | None = None,
    ) -> QualityReport:
        seen_hashes: set[str] = set(existing_hashes or set())
        accepted: list[CanonicalEvidenceRecord] = []
        rejections: list[QualityRejection] = []
        gaps: list[str] = []

        last_end_ms: int | None = None
        total = 0

        for idx, seg in enumerate(segments):
            total += 1
            raw_text = str(seg.get("original_text") or seg.get("text") or "").strip()
            start_ms = seg.get("start_time_ms")
            end_ms = seg.get("end_time_ms")
            page_num = seg.get("page_number")
            locator = (
                f"t:{start_ms}-{end_ms}"
                if start_ms is not None
                else (f"p:{page_num}:i:{idx}" if page_num is not None else f"i:{idx}")
            )

            if len(raw_text) < self._min_text_chars:
                rejections.append(
                    QualityRejection(
                        rejection_id=str(uuid.uuid4()),
                        source_id=source.source_id,
                        reason_code="empty_or_too_short",
                        detail=f"Segment text length {len(raw_text)} < {self._min_text_chars}",
                        segment_locator=locator,
                    )
                )
                continue

            if start_ms is not None and end_ms is not None and int(end_ms) < int(start_ms):
                rejections.append(
                    QualityRejection(
                        rejection_id=str(uuid.uuid4()),
                        source_id=source.source_id,
                        reason_code="timestamp_inversion",
                        detail=f"end_time_ms ({end_ms}) < start_time_ms ({start_ms})",
                        segment_locator=locator,
                    )
                )
                continue

            if start_ms is not None and last_end_ms is not None:
                gap = int(start_ms) - last_end_ms
                if gap > self._max_gap_ms:
                    gaps.append(
                        f"Missing/unindexed audio window {last_end_ms}..{start_ms}ms ({gap}ms)"
                    )
            if end_ms is not None:
                last_end_ms = max(last_end_ms or 0, int(end_ms))

            conf = seg.get("transcription_confidence")
            if conf is not None and float(conf) < self._min_conf:
                rejections.append(
                    QualityRejection(
                        rejection_id=str(uuid.uuid4()),
                        source_id=source.source_id,
                        reason_code="low_transcription_confidence",
                        detail=f"transcription_confidence {conf} < {self._min_conf}",
                        segment_locator=locator,
                    )
                )
                continue

            speaker_role = str(seg.get("speaker_role") or "").strip().lower()
            teacher_id = seg.get("teacher_id") or source.default_teacher_id
            # Strict type check (not bool()): a string like "false" is truthy and would
            # silently mark a clip as speaker-verified. Fail closed by rejecting the segment.
            raw_speaker_verified = seg.get("speaker_verified", False)
            if type(raw_speaker_verified) is not bool:
                rejections.append(
                    QualityRejection(
                        rejection_id=str(uuid.uuid4()),
                        source_id=source.source_id,
                        reason_code="invalid_speaker_verification_type",
                        detail="speaker_verified must be a JSON boolean",
                        segment_locator=locator,
                    )
                )
                continue
            speaker_verified = raw_speaker_verified
            founders = founder_ids()
            # Fail closed: if the registry is unavailable (no founders), a non-teacher
            # role must still be rejected rather than attributed to any teacher id.
            if speaker_role in {"audience", "host", "interviewer", "moderator"} and (
                not founders or teacher_id in founders
            ):
                rejections.append(
                    QualityRejection(
                        rejection_id=str(uuid.uuid4()),
                        source_id=source.source_id,
                        reason_code="speaker_role_attribution_conflict",
                        detail=f"Non-teacher role '{speaker_role}' cannot be attributed to '{teacher_id}'",
                        segment_locator=locator,
                    )
                )
                continue

            thash = content_sha256(raw_text)
            dedup_key = f"{source.source_id}:{source.active_version}:{thash}"
            if dedup_key in seen_hashes:
                rejections.append(
                    QualityRejection(
                        rejection_id=str(uuid.uuid4()),
                        source_id=source.source_id,
                        reason_code="duplicate_content_hash",
                        detail=f"Duplicate segment content hash {thash[:16]}",
                        segment_locator=locator,
                    )
                )
                continue

            # Per-segment input is untrusted content metadata. Rights are decided
            # once for the registered source and cannot be upgraded or downgraded
            # by a segment payload.
            rights_status = source.rights_status

            eid = make_evidence_id(
                source_id=source.source_id,
                source_version=source.active_version,
                segment_version=str(seg.get("segment_version") or "1"),
                locator=locator,
                text_hash=thash,
            )
            # A verified-speaker claim is only honoured when it carries a provenance artifact
            # bound to this exact span (evidence id, source version, content hash, locator).
            # A bare speaker_verified=True from the caller is rejected, so verification can
            # never be asserted, only proven.
            speaker_verification = None
            if speaker_verified:
                verification = seg.get("speaker_verification")
                expected_binding = {
                    "evidence_id": eid,
                    "source_id": source.source_id,
                    "source_version": source.active_version,
                    "content_hash": thash,
                    "locator": locator,
                }
                if not isinstance(verification, dict) or any(
                    verification.get(key) != value for key, value in expected_binding.items()
                ):
                    rejections.append(
                        QualityRejection(
                            rejection_id=str(uuid.uuid4()),
                            source_id=source.source_id,
                            reason_code="speaker_verification_provenance_missing",
                            detail="Verified speaker claim is not bound to this canonical source span",
                            segment_locator=locator,
                        )
                    )
                    continue
                # Second gate: the artifact itself must say verified, name the same teacher, have
                # timing, and pass the shared write-violation check (domain.speaker_provenance).
                artifact = verification.get("artifact")
                if (
                    not isinstance(artifact, dict)
                    or artifact.get("speaker_verified") is not True
                    or artifact.get("speaker_verification_status") != "verified"
                    or artifact.get("speaker_id") != str(teacher_id or "")
                    or start_ms is None
                    or end_ms is None
                    or speaker_write_violations(artifact)
                ):
                    rejections.append(
                        QualityRejection(
                            rejection_id=str(uuid.uuid4()),
                            source_id=source.source_id,
                            reason_code="speaker_verification_provenance_invalid",
                            detail="Speaker verification artifact is incomplete or inconsistent",
                            segment_locator=locator,
                        )
                    )
                    continue
                speaker_verification = {
                    **expected_binding,
                    "speaker_id": str(teacher_id),
                    "artifact": artifact,
                }
            accepted.append(
                CanonicalEvidenceRecord(
                    evidence_id=eid,
                    source_id=source.source_id,
                    teacher_id=str(teacher_id) if teacher_id else None,
                    source_type=source.source_type,
                    source_title=source.title,
                    canonical_uri=source.canonical_uri,
                    original_text=raw_text,
                    start_time_ms=int(start_ms) if start_ms is not None else None,
                    end_time_ms=int(end_ms) if end_ms is not None else None,
                    page_number=int(page_num) if page_num is not None else None,
                    chapter=str(seg.get("chapter")) if seg.get("chapter") else None,
                    language=str(seg.get("language") or "en"),
                    concepts=[str(c) for c in (seg.get("concepts") or []) if c],
                    relationships=list(seg.get("relationships") or []),
                    transcription_confidence=float(conf) if conf is not None else None,
                    verification_status=VerificationStatus(
                        str(seg.get("verification_status") or "automated_candidate")
                    )
                    if rights_status == "licensed"
                    else VerificationStatus.UNVERIFIED,
                    rights_status=rights_status,
                    speaker_verified=speaker_verified,
                    source_version=source.active_version,
                    transcript_version=str(seg.get("transcript_version") or "1"),
                    segment_version=str(seg.get("segment_version") or "1"),
                    chunker_version=str(seg.get("chunker_version") or "boundary_v1:semantic"),
                    content_hash=thash,
                    ingestion_model_version=str(seg.get("ingestion_model_version") or "unknown"),
                    provenance={
                        "locator": locator,
                        "source_uri": source.canonical_uri,
                        "rights_basis_ref": source.rights_basis_ref,
                        **(
                            {"speaker_verification": speaker_verification}
                            if speaker_verification is not None
                            else {}
                        ),
                    },
                )
            )
            # Recorded only after the segment is fully accepted, so a segment rejected above
            # (e.g. bad speaker provenance) does not poison dedup for a later valid copy.
            seen_hashes.add(dedup_key)

        if total == 0 or (accepted == [] and rejections):
            cov = "failed"
        elif rejections or gaps:
            cov = "partial"
        else:
            cov = "complete"
        return QualityReport(
            passed=bool(accepted)
            and not any(r.reason_code == "timestamp_inversion" for r in rejections),
            accepted_records=accepted,
            rejections=rejections,
            coverage_status=cov,
            detected_gaps=gaps,
        )


class CanonicalEvidenceRegistry:
    """Quarantined in-memory test shim / governance adapter; production uses EvidenceGovernanceStore."""

    def __init__(
        self,
        *,
        validator: IngestionQualityValidator | None = None,
        governance_store: Any | None = None,
        allow_in_memory: bool = False,
    ) -> None:
        if governance_store is None:
            from app.config import settings

            if getattr(settings, "is_production", False):
                raise RuntimeError(
                    "In-memory CanonicalEvidenceRegistry is forbidden in production; "
                    "use EvidenceGovernanceStore."
                )
            if not allow_in_memory:
                raise RuntimeError(
                    "CanonicalEvidenceRegistry requires governance_store=... in runtime code, "
                    "or explicit allow_in_memory=True for isolated unit tests."
                )
        self._governance_store = governance_store
        self._validator = validator or IngestionQualityValidator()
        self._sources: dict[str, CorpusSourceRecord] = {}
        self._records: dict[str, CanonicalEvidenceRecord] = {}
        self._corrections: dict[str, list[EvidenceCorrection]] = {}
        self._rejections: list[QualityRejection] = []
        self._outbox: list[OutboxEvent] = []
        self._applied_idempotency_keys: set[str] = set()
        self._content_hashes: set[str] = set()

    def register_and_ingest(
        self,
        *,
        canonical_uri: str,
        source_type: SourceType,
        title: str,
        teacher_id: str | None,
        rights_status: Literal["unverified", "licensed", "quarantined", "revoked"],
        segments: list[dict[str, Any]],
        source_version: str = "1",
        rights_basis_ref: str = "",
        description: str = "",
    ) -> tuple[CorpusSourceRecord, QualityReport]:
        """Idempotently register a multi-format source, validate quality, store records, and queue sync events."""
        sid = make_source_id(canonical_uri)
        combined_hash = content_sha256(
            "|".join(str(s.get("original_text") or s.get("text") or "") for s in segments)
        )
        # Rights fail closed: licensed without a rights_basis_ref is downgraded to
        # unverified so nothing becomes publicly eligible on a bare flag.
        effective_rights_status = rights_status
        if rights_status == "licensed" and not rights_basis_ref.strip():
            # A license bit without a reference to the controlling rights
            # decision is not sufficient authority for public eligibility.
            effective_rights_status = "unverified"
        source = CorpusSourceRecord(
            source_id=sid,
            source_type=source_type,
            canonical_uri=canonical_uri,
            title=title,
            description=description,
            default_teacher_id=teacher_id,
            rights_status=effective_rights_status,
            rights_basis_ref=rights_basis_ref,
            content_hash=combined_hash,
            active_version=source_version,
            processing_status="processing",
        )
        self._sources[sid] = source

        report = self._validator.validate_batch(
            source=source,
            segments=segments,
            existing_hashes=self._content_hashes,
        )
        self._rejections.extend(report.rejections)

        for rec in report.accepted_records:
            self._records[rec.evidence_id] = rec
            self._content_hashes.add(f"{sid}:{source_version}:{rec.content_hash}")
            for store in ("qdrant", "memgraph", "okf"):
                self._enqueue_outbox(
                    target_store=store,
                    event_type="upsert_evidence",
                    source_id=sid,
                    evidence_id=rec.evidence_id,
                    target_version=rec.source_version,
                    payload={"content_hash": rec.content_hash, "rights_status": rec.rights_status},
                )

        final_status = (
            "completed"
            if report.coverage_status == "complete"
            else ("partial" if report.accepted_records else "failed")
        )
        source = source.model_copy(update={"processing_status": final_status})
        self._sources[sid] = source
        return source, report

    def apply_correction(
        self,
        evidence_id: str,
        *,
        corrected_text: str,
        reason: str,
        corrected_by: str,
        approved_by: str | None = None,
    ) -> tuple[CanonicalEvidenceRecord, EvidenceCorrection]:
        """Append a versioned correction without altering ``original_text``."""
        rec = self._records.get(evidence_id)
        if rec is None:
            raise KeyError(f"Canonical evidence record not found: {evidence_id}")

        history = self._corrections.setdefault(evidence_id, [])
        seq = len(history) + 1
        prior = rec.corrected_text or rec.original_text
        corr = EvidenceCorrection(
            correction_id=str(uuid.uuid4()),
            evidence_id=evidence_id,
            prior_text=prior,
            corrected_text=corrected_text.strip(),
            reason=reason.strip(),
            corrected_by=corrected_by.strip(),
            approved_by=approved_by.strip() if approved_by else None,
            version_seq=seq,
        )
        history.append(corr)

        next_version = (
            str(int(rec.transcript_version) + 1)
            if rec.transcript_version.isdigit()
            else f"{rec.transcript_version}.{seq}"
        )
        updated = rec.model_copy(
            update={
                "corrected_text": corr.corrected_text,
                "transcript_version": next_version,
                "verification_status": (
                    VerificationStatus.HUMAN_VERIFIED if approved_by else rec.verification_status
                ),
            }
        )
        self._records[evidence_id] = updated
        for store in ("qdrant", "memgraph", "okf"):
            self._enqueue_outbox(
                target_store=store,
                event_type="upsert_evidence",
                source_id=rec.source_id,
                evidence_id=evidence_id,
                target_version=next_version,
                payload={"correction_id": corr.correction_id, "version_seq": seq},
            )
        return updated, corr

    def withdraw_source(self, source_id: str, *, reason: str) -> int:
        """Mark a source withdrawn/revoked and queue store revocations across all dependent indexes."""
        if self._governance_store is not None and source_id not in self._sources:
            # withdraw_evidence_release takes a release UUID, not a source_id. Pass a source_id
            # straight through and the RPC rejects the uuid cast, so the source is never
            # withdrawn. Resolve the durable release(s) first, and fail closed when none exist.
            release_ids = self._release_ids_for_source(source_id)
            for release_id in release_ids:
                self._governance_store.withdraw(release_id, reason=reason)
            return len(release_ids)
        src = self._sources.get(source_id)
        if src is None:
            raise KeyError(f"Source not found: {source_id}")
        self._sources[source_id] = src.model_copy(
            update={"rights_status": "revoked", "processing_status": "withdrawn"}
        )
        affected = 0
        for eid, rec in list(self._records.items()):
            if rec.source_id == source_id:
                self._records[eid] = rec.model_copy(
                    update={
                        "rights_status": "revoked",
                        "verification_status": VerificationStatus.REVOKED,
                        "provenance": {**rec.provenance, "withdrawal_reason": reason},
                    }
                )
                affected += 1
                for store in ("qdrant", "memgraph", "okf"):
                    self._enqueue_outbox(
                        target_store=store,
                        event_type="revoke_source",
                        source_id=source_id,
                        evidence_id=eid,
                        target_version=rec.source_version,
                        payload={"reason": reason},
                    )
        return affected

    def is_candidate_active(self, cand: EvidenceCandidate) -> tuple[bool, str]:
        """Verify an index candidate against the canonical ledger (detects revocations & stale versions)."""
        rec = self._records.get(cand.evidence_id)
        if rec is None:
            return False, "unregistered_evidence"
        src = self._sources.get(rec.source_id)
        if src is None:
            return False, "unregistered_source"
        if (
            src.rights_status == "revoked"
            or src.processing_status == "withdrawn"
            or rec.rights_status == "revoked"
            or rec.verification_status == VerificationStatus.REVOKED
        ):
            return False, "source_revoked"
        if rec.rights_status != "licensed" or src.rights_status != "licensed":
            return False, f"rights_{rec.rights_status}"
        if not src.rights_basis_ref.strip():
            return False, "missing_rights_basis_ref"
        if cand.source_id and cand.source_id != rec.source_id:
            return False, f"source_id_mismatch:{cand.source_id}!={rec.source_id}"
        if str(cand.source_version) != str(rec.source_version):
            return False, f"stale_source_version:{cand.source_version}!={rec.source_version}"
        return True, "ok"

    def verify_authoritative_eligibility(
        self,
        cand: EvidenceCandidate,
        *,
        expected_source_hash: str | None = None,
    ) -> tuple[bool, str]:
        """Strictly verify candidate eligibility against authoritative registry & source records.

        Refuses any unregistered or payload-only ``licensed`` claim, requires a non-empty
        ``rights_basis_ref`` on the controlling source record, validates ``content_hash`` /
        ``expected_source_hash`` parity when provided, and enforces ``rec.speaker_verified``
        when ``cand.speaker_verified`` is True.
        """
        ok, reason = self.is_candidate_active(cand)
        if not ok:
            return False, reason

        rec = self._records.get(cand.evidence_id)
        if rec is None:
            return False, "unregistered_evidence"
        src = self._sources.get(rec.source_id)
        if src is None:
            return False, "unregistered_source"
        if src.rights_status != "licensed":
            return False, f"source_rights_{src.rights_status}"
        if not src.rights_basis_ref.strip():
            return False, "missing_rights_basis_ref"
        if rec.verification_status in (
            VerificationStatus.UNVERIFIED,
            VerificationStatus.QUARANTINED,
            VerificationStatus.REVOKED,
        ):
            return False, f"verification_{rec.verification_status.value}"
        if cand.content_hash and rec.content_hash and cand.content_hash != rec.content_hash:
            return False, "content_hash_mismatch"
        if expected_source_hash is not None:
            clean_expected = expected_source_hash.strip()
            if not clean_expected or (
                clean_expected != rec.content_hash and clean_expected != src.content_hash
            ):
                return False, "source_hash_mismatch"
        if cand.speaker_verified and not rec.speaker_verified:
            return False, "speaker_verification_mismatch"
        if cand.teacher_id and rec.teacher_id and cand.teacher_id != rec.teacher_id:
            return False, "teacher_id_mismatch"
        return True, "ok"

    def assert_authoritative_eligibility(
        self,
        cand: EvidenceCandidate,
        *,
        expected_source_hash: str | None = None,
    ) -> CanonicalEvidenceRecord:
        """Raise ``CanonicalEligibilityError`` unless ``cand`` passes strict registry checks."""
        ok, reason = self.verify_authoritative_eligibility(
            cand,
            expected_source_hash=expected_source_hash,
        )
        if not ok:
            raise CanonicalEligibilityError(
                f"Candidate {cand.evidence_id!r} failed authoritative eligibility: {reason}"
            )
        rec = self._records.get(cand.evidence_id)
        if rec is None:
            raise CanonicalEligibilityError(
                f"Candidate {cand.evidence_id!r} missing canonical record"
            )
        return rec

    def dispatch_outbox(
        self,
        handlers: dict[str, Callable[[OutboxEvent], None]],
        *,
        include_failed: bool = True,
    ) -> dict[str, int]:
        """Synchronize pending outbox events idempotently with SQL-aligned statuses & DLQ."""
        stats = {"completed": 0, "skipped_idempotent": 0, "retried": 0, "dead_letter": 0}
        for idx, ev in enumerate(self._outbox):
            if ev.status in ("completed", "dead_letter"):
                continue
            if ev.retry_count > 0 and not include_failed:
                continue
            if ev.idempotency_key in self._applied_idempotency_keys:
                now = datetime.now(UTC)
                self._outbox[idx] = ev.model_copy(
                    update={"status": "completed", "processed_at": now, "updated_at": now}
                )
                stats["skipped_idempotent"] += 1
                continue

            handler = handlers.get(ev.target_store)
            if handler is None:
                continue
            try:
                handler(ev)
                self._applied_idempotency_keys.add(ev.idempotency_key)
                now = datetime.now(UTC)
                self._outbox[idx] = ev.model_copy(
                    update={"status": "completed", "processed_at": now, "updated_at": now}
                )
                stats["completed"] += 1
            except Exception as exc:
                retries = ev.retry_count + 1
                next_status: Literal["pending", "dead_letter"] = (
                    "dead_letter" if retries >= ev.max_retries else "pending"
                )
                self._outbox[idx] = ev.model_copy(
                    update={
                        "retry_count": retries,
                        "status": next_status,
                        "last_error": str(exc),
                        "updated_at": datetime.now(UTC),
                    }
                )
                if next_status == "dead_letter":
                    stats["dead_letter"] += 1
                else:
                    stats["retried"] += 1
        return stats

    def requeue_dead_letter(self) -> int:
        """Reset dead-lettered events back to pending for operational recovery."""
        count = 0
        for idx, ev in enumerate(self._outbox):
            if ev.status == "dead_letter":
                self._outbox[idx] = ev.model_copy(
                    update={"status": "pending", "retry_count": 0, "updated_at": datetime.now(UTC)}
                )
                count += 1
        return count

    def detect_stale_index_records(
        self, index_snapshots: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Compare external store index entries against canonical registry to detect drift."""
        drift: list[dict[str, Any]] = []
        for snap in index_snapshots:
            eid = str(snap.get("evidence_id") or "")
            rec = self._records.get(eid)
            if rec is None:
                drift.append({"evidence_id": eid, "issue": "orphan_index_record"})
                continue
            if rec.rights_status != "licensed":
                drift.append(
                    {
                        "evidence_id": eid,
                        "issue": f"should_be_revoked_or_hidden:{rec.rights_status}",
                    }
                )
            elif str(snap.get("source_version") or "") != str(rec.source_version):
                drift.append(
                    {
                        "evidence_id": eid,
                        "issue": f"stale_version:{snap.get('source_version')}!={rec.source_version}",
                    }
                )
        return drift

    def build_replay_snapshot(self, evidence_ids: list[str]) -> dict[str, Any]:
        """Produce deterministic replay coordinates preserving immutable originals & correction seqs."""
        items: list[dict[str, Any]] = []
        for eid in evidence_ids:
            rec = self._records.get(eid)
            if rec is None:
                continue
            corrs = self._corrections.get(eid, [])
            items.append(
                {
                    "evidence_id": eid,
                    "source_id": rec.source_id,
                    "source_version": rec.source_version,
                    "transcript_version": rec.transcript_version,
                    "content_hash": rec.content_hash,
                    "original_text": rec.original_text,
                    "effective_text": rec.corrected_text or rec.original_text,
                    "correction_count": len(corrs),
                }
            )
        return {"replay_timestamp": datetime.now(UTC).isoformat(), "items": items}

    def get_record(self, evidence_id: str) -> CanonicalEvidenceRecord | None:
        """Read one canonical record. A durable store wins when the local shim has no copy."""
        if self._governance_store is not None and evidence_id not in self._records:
            row = self._governance_store.get_original(evidence_id)
            if row is None:
                return None
            if not isinstance(row, dict):
                raise RuntimeError("Malformed canonical evidence lookup response")
            return self._record_from_original_row(row)
        return self._records.get(evidence_id)

    def resolve(
        self,
        evidence_ids: list[str],
        *,
        corpus_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, EvidenceCandidate]:
        """Resolve canonical candidates through the durable store when one is injected.

        The in-memory shim derives candidates from its own ledger and applies the same
        active/licensed test, so it cannot hand back revoked or unlicensed evidence.
        """
        if self._governance_store is not None:
            return self._governance_store.resolve(
                evidence_ids, corpus_id=corpus_id, tenant_id=tenant_id
            )
        resolved: dict[str, EvidenceCandidate] = {}
        for evidence_id in evidence_ids:
            rec = self._records.get(evidence_id)
            if rec is None:
                continue
            candidate = EvidenceCandidate(
                evidence_id=rec.evidence_id,
                source_id=rec.source_id,
                source_type=rec.source_type.value,
                source_title=rec.source_title,
                source_url=rec.canonical_uri,
                teacher_id=rec.teacher_id,
                speaker_verified=rec.speaker_verified,
                text=rec.corrected_text or rec.original_text,
                start_time=rec.start_time_ms / 1000 if rec.start_time_ms is not None else None,
                end_time=rec.end_time_ms / 1000 if rec.end_time_ms is not None else None,
                page_number=rec.page_number,
                chapter=rec.chapter,
                language=rec.language,
                retrieval_source="canonical_registry",
                source_version=rec.source_version,
                verification_status=rec.verification_status.value,
                rights_status=rec.rights_status,
                content_hash=rec.content_hash,
                concepts=list(rec.concepts),
            )
            ok, _reason = self.is_candidate_active(candidate)
            if ok:
                resolved[evidence_id] = candidate
        return resolved

    def get_corrections(self, evidence_id: str) -> list[EvidenceCorrection]:
        return list(self._corrections.get(evidence_id, []))

    def get_rejections(self, source_id: str | None = None) -> list[QualityRejection]:
        if source_id is None:
            return list(self._rejections)
        return [r for r in self._rejections if r.source_id == source_id]

    def get_outbox(self, *, status: str | None = None) -> list[OutboxEvent]:
        if status is None:
            return list(self._outbox)
        return [e for e in self._outbox if e.status == status]

    def _release_ids_for_source(self, source_id: str) -> list[str]:
        """Resolve a source_id to the durable release UUIDs it was registered under.

        ``source_releases`` is keyed by (corpus_id, source_identity), so a source_id cannot be
        handed to ``withdraw_evidence_release`` directly. ``canonical_evidence.release_id`` is
        the authoritative link; legacy rows registered before that column existed carry the
        deterministic source id itself as ``source_identity``.
        """
        client = getattr(self._governance_store, "client", None)
        if client is None:
            raise RuntimeError(
                "Cannot resolve a release UUID for a source without a governance store client"
            )
        release_ids = self._distinct_release_ids(
            client.table("canonical_evidence")
            .select("release_id")
            .eq("source_id", source_id)
            .execute()
            .data,
            "release_id",
        )
        if not release_ids:
            release_ids = self._distinct_release_ids(
                client.table("source_releases")
                .select("id")
                .eq("source_identity", source_id)
                .execute()
                .data,
                "id",
            )
        if not release_ids:
            raise CanonicalSourceReleaseNotFound(
                f"No registered release exists for source {source_id!r}; withdrawal refused"
            )
        return release_ids

    @staticmethod
    def _distinct_release_ids(rows: Any, column: str) -> list[str]:
        if not isinstance(rows, list):
            raise RuntimeError("Malformed source release lookup response")
        return sorted(
            {
                str(row[column])
                for row in rows
                if isinstance(row, dict) and isinstance(row.get(column), str) and row[column]
            }
        )

    @staticmethod
    def _record_from_original_row(row: dict[str, Any]) -> CanonicalEvidenceRecord:
        """Build a canonical record from a ``canonical_evidence`` row without inventing fields."""
        return CanonicalEvidenceRecord(
            evidence_id=str(row["evidence_id"]),
            source_id=str(row["source_id"]),
            teacher_id=row.get("teacher_id"),
            source_type=SourceType(str(row.get("source_type") or "video")),
            source_title=str(row.get("source_title") or ""),
            canonical_uri=str(row.get("canonical_uri") or ""),
            original_text=str(row["original_text"]),
            start_time_ms=row.get("start_time_ms"),
            end_time_ms=row.get("end_time_ms"),
            page_number=row.get("page_number"),
            pdf_page_locator=row.get("pdf_page_locator"),
            chapter=row.get("chapter"),
            language=str(row.get("language") or "en"),
            transcription_confidence=row.get("transcription_confidence"),
            verification_status=VerificationStatus(
                str(row.get("verification_status") or "unverified")
            ),
            rights_status=str(row.get("rights_status") or "unverified"),
            # Fail closed: only a JSON boolean proves voice verification.
            speaker_verified=row.get("speaker_verified") is True,
            source_version=str(row.get("source_version") or "1"),
            transcript_version=str(row.get("transcript_version") or "1"),
            segment_version=str(row.get("segment_version") or "1"),
            chunker_version=str(row.get("chunker_version") or "unknown_legacy"),
            content_hash=str(row.get("content_hash") or ""),
            ingestion_model_version=str(row.get("ingestion_model_version") or ""),
            provenance=dict(row.get("provenance") or {}),
        )

    def _enqueue_outbox(
        self,
        *,
        target_store: Literal["qdrant", "memgraph", "okf", "all"],
        event_type: Literal["upsert_evidence", "revoke_source", "update_rights", "resegment"],
        source_id: str,
        evidence_id: str | None,
        target_version: str,
        payload: dict[str, Any],
    ) -> None:
        ikey = content_sha256(
            f"{target_store}:{event_type}:{source_id}:{evidence_id}:{target_version}:{sorted(payload.items())}"
        )
        self._outbox.append(
            OutboxEvent(
                event_id=str(uuid.uuid4()),
                target_store=target_store,
                event_type=event_type,
                source_id=source_id,
                evidence_id=evidence_id,
                target_version=target_version,
                payload=payload,
                idempotency_key=ikey,
            )
        )
