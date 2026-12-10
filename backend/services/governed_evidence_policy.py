"""Shared canonical evidence governance policy across chat, editorial, and first-person paths."""

from __future__ import annotations

from collections.abc import Iterable

from domain.evidence_contract import EvidenceCandidate


def verify_candidate_governance(
    hit: EvidenceCandidate,
    record: EvidenceCandidate | None,
    *,
    require_licensed: bool = True,
    require_speaker_verified: bool = False,
    allow_unattributed: bool = False,
    teacher: str | None = None,
    teacher_ids: Iterable[str] | None = None,
    source_types: Iterable[str] | None = None,
) -> tuple[bool, str | None]:
    """Validate a candidate against its authoritative canonical registry record.

    Returns ``(True, None)`` when eligible, else ``(False, reason)`` matching
    ``UnifiedEvidenceHarness`` rejection codes (``unregistered_or_stale`` or
    ``scope_or_rights``).
    """
    if (
        record is None
        or record.source_id != hit.source_id
        or record.source_version != hit.source_version
    ):
        return False, "unregistered_or_stale"

    allowed_teacher_set = {t.strip().lower() for t in teacher_ids if t} if teacher_ids else None
    item_teacher = (record.teacher_id or "").strip().lower()
    unattributed = not item_teacher or item_teacher in {"unattributed", "both", "all"}
    allowed_types = set(source_types) if source_types else None

    if (
        (require_licensed and record.rights_status != "licensed")
        or (not allow_unattributed and unattributed)
        or (teacher and item_teacher != teacher.strip().lower())
        or (allowed_teacher_set is not None and item_teacher not in allowed_teacher_set)
        or (require_speaker_verified and not record.speaker_verified)
        or (allowed_types is not None and record.source_type not in allowed_types)
    ):
        return False, "scope_or_rights"

    return True, None
