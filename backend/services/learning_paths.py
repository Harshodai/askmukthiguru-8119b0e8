"""Validate reviewed learning-path definitions against current governed evidence.

This compiler is not a publication or review mechanism. Callers must load path
and edge review records from an authenticated review store before invoking it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from domain.evidence_contract import EvidenceCandidate


class EvidenceResolver(Protocol):
    def resolve(
        self, evidence_ids: list[str], *, corpus_id: str, tenant_id: str
    ) -> dict[str, EvidenceCandidate]: ...


@dataclass(frozen=True)
class ReviewedPrerequisite:
    before: str
    after: str
    explanation: str
    review_ref: str
    reviewer_id: str


@dataclass(frozen=True)
class ReviewedPath:
    path_id: str
    title: str
    evidence_ids: tuple[str, ...]
    prerequisites: tuple[ReviewedPrerequisite, ...]
    review_ref: str
    reviewer_id: str
    status: str
    # Reviewer-authored ONLY (never LLM-generated): teaching claims about what a learner
    # gains and how fast must come from a human reviewer. Defaults keep rows approved
    # before this field existed readable; require_objectives_and_pacing gates new approvals.
    objectives: tuple[str, ...] = ()
    session_minutes: int | None = None
    sessions_per_week: int | None = None


MAX_OBJECTIVES = 10
MAX_SESSION_MINUTES = 240
MAX_SESSIONS_PER_WEEK = 14


def require_objectives_and_pacing(
    objectives: list[str] | tuple[str, ...],
    session_minutes: int | None,
    sessions_per_week: int | None,
) -> None:
    """Approval gate: refuse a path without reviewer objectives and bounded pacing."""
    if not objectives or len(objectives) > MAX_OBJECTIVES or any(not o.strip() for o in objectives):
        raise ValueError("Learning objectives are required")
    if (
        session_minutes is None
        or sessions_per_week is None
        or not 1 <= session_minutes <= MAX_SESSION_MINUTES
        or not 1 <= sessions_per_week <= MAX_SESSIONS_PER_WEEK
    ):
        raise ValueError("Pacing must be positive and bounded")


def compile_reviewed_path(
    path: ReviewedPath, resolver: EvidenceResolver, *, tenant_id: str, corpus_id: str
) -> dict:
    """Resolve every step at read time; never publish draft or partial paths."""
    if path.status != "approved" or not all(
        (
            path.path_id.strip(),
            path.title.strip(),
            path.review_ref.strip(),
            path.reviewer_id.strip(),
            tenant_id.strip(),
            corpus_id.strip(),
        )
    ):
        raise ValueError("A scoped, reviewed path is required")
    ids = list(path.evidence_ids)
    if not ids or any(not value.strip() for value in ids) or len(ids) != len(set(ids)):
        raise ValueError("Path steps must be unique and nonempty")
    positions = {value: index for index, value in enumerate(ids)}
    for edge in path.prerequisites:
        if (
            not edge.review_ref.strip()
            or not edge.reviewer_id.strip()
            or not edge.explanation.strip()
            or edge.before not in positions
            or edge.after not in positions
            or positions[edge.before] >= positions[edge.after]
        ):
            raise ValueError("A reviewed prerequisite must precede its dependent step")
    evidence = resolver.resolve(ids, corpus_id=corpus_id, tenant_id=tenant_id)
    if set(evidence) != set(ids):
        raise ValueError("Path evidence is unavailable or withdrawn")
    steps = []
    for evidence_id in ids:
        candidate = evidence[evidence_id]
        parsed = urlsplit(candidate.source_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("A path step has no safe source URL")
        steps.append(
            {
                "evidence_id": evidence_id,
                # Identity, version and speaker state ride with every step so a
                # reader can tell which exact source revision was resolved now.
                "source_id": candidate.source_id,
                "source_version": candidate.source_version,
                "teacher_id": candidate.teacher_id,
                "speaker_verified": candidate.speaker_verified,
                "content_hash": candidate.content_hash,
                "source_title": candidate.source_title,
                "source_url": candidate.source_url,
                "prerequisites": [
                    {
                        "evidence_id": edge.before,
                        "explanation": edge.explanation,
                        "review_ref": edge.review_ref,
                    }
                    for edge in path.prerequisites
                    if edge.after == evidence_id
                ],
            }
        )
    return {
        "path_id": path.path_id,
        "title": path.title,
        "review_ref": path.review_ref,
        "objectives": list(path.objectives),
        "pacing": {
            "session_minutes": path.session_minutes,
            "sessions_per_week": path.sessions_per_week,
        },
        "steps": steps,
    }
