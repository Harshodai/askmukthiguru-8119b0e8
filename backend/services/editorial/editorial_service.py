"""Editorial Intelligence Service — Research Dossiers, Content Gap Discovery, Claim-Mapped Scripts & Approvals.

Treats Editorial Intelligence as a first-class governed workflow:
  Idea -> Research -> Evidence Collection -> Brief -> Outline -> Script -> Review -> Approved -> Published

Invariants:
  - Every attributed quote or paraphrase is verified against canonical evidence via ClaimVerificationService.
  - Strictly separates exact_quote, faithful_paraphrase, editorial_narration, ai_explanation, proposed_connection.
  - Content gap discovery explicitly accounts for corpus ingestion completeness (never mistakes uningested
    books/videos for "teachers never spoke about this").
  - Human editorial approval is mandatory before transition to ``approved`` or ``published``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from domain.evidence_contract import (
    ClaimEvidenceMapping,
    ClaimVerificationReport,
    EpistemicCategory,
    EvidenceCandidate,
)
from services.editorial.editorial_store import (
    EditorialStore,
    EditorialStoreConflict,
    InMemoryEditorialStore,
)
from services.evidence_adapters.claim_verifier import ClaimVerificationService
from services.evidence_governance import EvidenceGovernanceUnavailable
from services.guru_registry import default_founders_label
from services.tenant_context import TenantContext

EditorialStage = Literal[
    "idea",
    "research",
    "evidence_collection",
    "coverage_analysis",
    "editorial_frame",
    "brief",
    "teaching_sequence",
    "outline",
    "script",
    "fact_check",
    "review",
    "approved",
    "production",
    "published",
    "feedback",
    "archived",
]

_PLANNING_STAGES: tuple[EditorialStage, ...] = (
    "idea",
    "research",
    "evidence_collection",
    "coverage_analysis",
    "editorial_frame",
    "brief",
    "teaching_sequence",
    "outline",
    "script",
    "fact_check",
)
_PLANNING_RANK: dict[str, int] = {stage: idx for idx, stage in enumerate(_PLANNING_STAGES)}

ScriptBlockType = Literal[
    "exact_quote",
    "faithful_paraphrase",
    "editorial_narration",
    "ai_explanation",
    "proposed_connection",
]

_BLOCK_TO_EPISTEMIC: dict[ScriptBlockType, EpistemicCategory] = {
    "exact_quote": EpistemicCategory.VERBATIM_EVIDENCE,
    "faithful_paraphrase": EpistemicCategory.PARAPHRASE,
    "editorial_narration": EpistemicCategory.EDITORIAL_NARRATION,
    "ai_explanation": EpistemicCategory.INTERPRETATION,
    "proposed_connection": EpistemicCategory.SYNTHESIS,
}


class ClipRecommendation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    source_title: str
    source_url: str
    source_type: str
    teacher_id: str | None = None
    start_time: float | None = None
    end_time: float | None = None
    page_number: int | None = None
    excerpt: str
    retrieval_lanes: list[str] = Field(default_factory=list)
    corroborating_sources: list[str] = Field(default_factory=list)
    chapter: str | None = None
    # Spec 9.2: every included source needs an explainable reason. Default "" keeps snapshots
    # saved before this field existed valid under extra="forbid".
    inclusion_reason: str = ""
    speaker_verified: bool | None = None
    retrieval_score: float | None = None
    rerank_score: float | None = None


class LaneResults(list):  # type: ignore[type-arg]
    """Search result list that also carries per-lane failure messages."""

    lane_errors: list[str]

    def __init__(
        self,
        items: Any = (),
        lane_errors: list[str] | None = None,
        *,
        concept_relationships: list[dict[str, Any]] | None = None,
        potential_conflicts: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(items)
        self.lane_errors = list(lane_errors or [])
        self.concept_relationships = concept_relationships or []
        self.potential_conflicts = potential_conflicts or []


class EditorialDossier(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dossier_id: str
    topic: str
    objective: str = ""
    evidence_items: list[EvidenceCandidate]
    clip_recommendations: list[ClipRecommendation]
    concept_connections: list[dict[str, Any]] = Field(default_factory=list)
    repeated_concepts: list[dict[str, Any]] = Field(default_factory=list)
    potential_conflicts: list[dict[str, str]] = Field(default_factory=list)
    existing_coverage_count: int = 0
    teacher_coverage: dict[str, int] = Field(default_factory=dict)
    source_type_coverage: dict[str, int] = Field(default_factory=dict)
    underexplored_angles: list[str] = Field(default_factory=list)
    provenance_versions: dict[str, str] = Field(default_factory=dict)
    lane_errors: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ContentOpportunity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str
    opportunity_type: Literal[
        "high_demand_low_coverage",
        "cross_source_synthesis",
        "missing_source_ingestion",
        "coverage_unknown",
        "single_source_depth",
    ]
    seeker_query_count: int = 0
    # None = telemetry has no per-topic abstain signal; never a fabricated 0.0.
    abstain_rate: float | None = None
    indexed_evidence_count: int = 0
    ingestion_completeness_note: str
    rationale: str
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    proposed_angle: str


class ScriptBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    block_type: ScriptBlockType
    text: str
    teacher_attributed: str | None = None
    evidence_ids: list[str] = Field(default_factory=list, max_length=8)
    timestamp_ref: str | None = None


class EditorialScript(BaseModel):
    model_config = ConfigDict(extra="forbid")

    script_id: str
    title: str
    topic: str
    blocks: list[ScriptBlock]
    verification: ClaimVerificationReport
    evidence_digest: str | None = None
    evidence_revision: dict[str, dict[str, Any]] = Field(default_factory=dict)


class EditorialBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brief_id: str
    topic: str
    target_format: str = "youtube_video"
    core_thesis: str
    audience_need: str
    primary_evidence_ids: list[str] = Field(default_factory=list)
    differentiating_angle: str
    guardrails: list[str] = Field(
        default_factory=lambda: [
            f"Keep exact quotations verbatim and properly attributed to {default_founders_label(' or ')}.",
            "Label editorial narration and proposed synthesis distinctly from original teacher statements.",
        ]
    )
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class OutlineSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order: int
    heading: str
    epistemic_role: ScriptBlockType
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    notes: str = ""


class EditorialOutline(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outline_id: str
    title: str
    topic: str
    sections: list[OutlineSection]
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ProgramSession(BaseModel):
    """One session of a program: an ordered list of teachings, each bound to an evidence ID.

    Only IDs are stored (never teaching text) so withdrawn evidence drops out on the next read.
    """

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()), max_length=80)
    title: str = Field(min_length=1, max_length=200)
    notes: str = Field(default="", max_length=1000)
    evidence_ids: list[str] = Field(min_length=1, max_length=8)


class ProgramPlan(BaseModel):
    """Ordered sessions for a retreat/program; list order is the session order."""

    model_config = ConfigDict(extra="forbid")

    sessions: list[ProgramSession] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def _unique(self) -> ProgramPlan:
        # A teaching used twice would make "complementary" meaningless, and duplicate session IDs
        # would make per-session edits ambiguous, so both are rejected at the model boundary.
        sessions = [s.session_id for s in self.sessions]
        evidence = [e for s in self.sessions for e in s.evidence_ids]
        if len(sessions) != len(set(sessions)) or len(evidence) != len(set(evidence)):
            raise ValueError("Program sessions and teachings must be unique")
        return self


class ProgramEvidenceError(ValueError):
    """A program referenced evidence that is not currently available to this tenant."""


class TeachingSequenceStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    role: str
    why: str
    excerpt: str = ""
    source_url: str = ""
    teacher_id: str | None = None


class EditorialProject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    tenant_id: str = Field(default_factory=TenantContext.get)
    title: str
    topic: str
    objective: str = ""
    target_format: str = "youtube_video"
    status: EditorialStage = "idea"
    dossier: EditorialDossier | None = None
    brief: EditorialBrief | None = None
    outline: EditorialOutline | None = None
    teaching_sequence: list[TeachingSequenceStep] = Field(default_factory=list)
    script: EditorialScript | None = None
    # Every attached revision, oldest first (spec 9.4 "persist every revision"). Stored in the
    # snapshot; default [] keeps older snapshots valid.
    script_revisions: list[EditorialScript] = Field(default_factory=list)
    # Default None keeps every snapshot written before programs existed valid under extra="forbid".
    program: ProgramPlan | None = None
    author_id: str | None = None
    approved_by: str | None = None
    approved_at: datetime | None = None
    approval_notes: str = ""
    approved_script_id: str | None = None
    published_at: datetime | None = None
    audit_log: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def _norm(user_id: str | None) -> str:
    return (user_id or "").strip().casefold()


class EditorialApprovalError(ValueError):
    """Raised when an approval violates human-review or claim-verification invariants."""


class EditorialIntelligenceService:
    """Orchestrates editorial research, content discovery, script verification, and approvals."""

    def __init__(
        self,
        *,
        search_fn: Callable[[str, str | None, int], list[EvidenceCandidate]],
        concept_graph_fn: Callable[[list[str]], list[dict[str, Any]]] | None = None,
        seeker_demand_fn: Callable[[], list[dict[str, Any]]] | None = None,
        ingestion_status_fn: Callable[[], dict[str, Any]] | None = None,
        verifier: ClaimVerificationService | None = None,
        evidence_resolver: Callable[[list[str]], dict[str, EvidenceCandidate]] | None = None,
        provenance_versions: dict[str, str] | None = None,
        store: EditorialStore | None = None,
    ) -> None:
        self._search_fn = search_fn
        self._concept_graph_fn = concept_graph_fn
        self._seeker_demand_fn = seeker_demand_fn
        self._ingestion_status_fn = ingestion_status_fn
        self._verifier = verifier or ClaimVerificationService()
        self._evidence_resolver = evidence_resolver
        self._provenance = provenance_versions or {}
        self._store: EditorialStore = store or InMemoryEditorialStore()

    def generate_dossier(
        self,
        *,
        topic: str,
        objective: str = "",
        teacher_scope: str | None = None,
        max_evidence: int = 20,
    ) -> EditorialDossier:
        evidence = self._search_fn(topic, teacher_scope, max_evidence)
        lane_errors = list(getattr(evidence, "lane_errors", []))
        clips: list[ClipRecommendation] = []
        teacher_counts: dict[str, int] = {}
        type_counts: dict[str, int] = {}
        concepts: list[str] = []
        concept_counts: dict[str, int] = {}

        for ev in evidence:
            tid = ev.teacher_id or "unattributed"
            teacher_counts[tid] = teacher_counts.get(tid, 0) + 1
            type_counts[ev.source_type] = type_counts.get(ev.source_type, 0) + 1
            for c in ev.concepts:
                concept_counts[c] = concept_counts.get(c, 0) + 1
                if c not in concepts:
                    concepts.append(c)
            clips.append(
                ClipRecommendation(
                    evidence_id=ev.evidence_id,
                    source_title=ev.source_title or ev.source_url,
                    source_url=ev.source_url,
                    source_type=ev.source_type,
                    teacher_id=ev.teacher_id,
                    start_time=ev.start_time,
                    end_time=ev.end_time,
                    page_number=ev.page_number,
                    excerpt=ev.text[:400],
                    retrieval_lanes=ev.retrieval_lanes,
                    corroborating_sources=ev.corroborating_sources,
                    chapter=ev.chapter,
                    inclusion_reason=(
                        f"Matched '{topic}' via {', '.join(ev.retrieval_lanes) or 'retrieval'} "
                        f"in {ev.source_type} source; teacher: {tid}; "
                        f"{len(ev.corroborating_sources)} corroborating source(s)."
                    ),
                    speaker_verified=ev.speaker_verified,
                    retrieval_score=ev.retrieval_score,
                    rerank_score=ev.rerank_score,
                )
            )

        graph_edges = (
            self._concept_graph_fn(concepts[:6] or [topic])
            if self._concept_graph_fn
            else getattr(evidence, "concept_relationships", [])
        )
        angles: list[str] = []
        if "book" not in type_counts:
            angles.append(
                "No book passages appeared in this result; check available licensed sources before drawing a coverage conclusion."
            )
        if len(teacher_counts) > 1:
            angles.append(
                f"Highlight complementary perspectives across {default_founders_label(' and ')} with explicit source citations."
            )
        if graph_edges:
            angles.append(
                f"Explore {len(graph_edges)} connected ontology relationships across related concepts."
            )

        repeated = [
            {"concept": name, "count": count}
            for name, count in sorted(concept_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            if count >= 2
        ]

        return EditorialDossier(
            dossier_id=str(uuid.uuid4()),
            topic=topic,
            objective=objective,
            evidence_items=evidence,
            clip_recommendations=clips,
            concept_connections=graph_edges,
            repeated_concepts=repeated,
            potential_conflicts=list(getattr(evidence, "potential_conflicts", [])),
            existing_coverage_count=len({ev.source_id for ev in evidence}),
            teacher_coverage=teacher_counts,
            source_type_coverage=type_counts,
            underexplored_angles=angles,
            provenance_versions=dict(self._provenance),
            lane_errors=lane_errors,
        )

    def discover_opportunities_report(self, *, limit: int = 10) -> dict[str, Any]:
        """Discover content opportunities and surface why demand data may be empty."""
        if self._seeker_demand_fn is None:
            return {"opportunities": [], "demand_status": "not_configured"}
        demand_rows = self._seeker_demand_fn()
        unavailable_fn = getattr(self._seeker_demand_fn, "is_unavailable", None)
        if not demand_rows and callable(unavailable_fn) and unavailable_fn():
            return {"opportunities": [], "demand_status": "unavailable"}
        return {
            "opportunities": self._build_opportunities(demand_rows, limit=limit),
            "demand_status": "ok",
        }

    def discover_opportunities(self, *, limit: int = 10) -> list[ContentOpportunity]:
        demand_rows = self._seeker_demand_fn() if self._seeker_demand_fn else []
        return self._build_opportunities(demand_rows, limit=limit)

    def _governed_candidates(
        self, topic: str, teacher_scope: str | None, limit: int
    ) -> tuple[list[EvidenceCandidate], list[dict[str, str]]]:
        """Search, then re-resolve every hit through the governance resolver.

        Why: the resolver is the licensed-rights gate. Whatever it will not return is excluded and
        reported; the text served is the resolver's stored text, never the search snippet.
        An unavailable resolver raises (route -> 503) instead of serving ungoverned evidence.
        """
        if self._evidence_resolver is None:
            raise EvidenceGovernanceUnavailable("Evidence verification unavailable")
        hits = list(self._search_fn(topic, teacher_scope, limit))
        resolved = self._evidence_resolver([h.evidence_id for h in hits])
        kept: list[EvidenceCandidate] = []
        excluded: list[dict[str, str]] = []
        for hit in hits:
            stored = resolved.get(hit.evidence_id)
            if stored is None or stored.rights_status != "licensed":
                excluded.append(
                    {"evidence_id": hit.evidence_id, "reason": "not_resolvable_or_not_licensed"}
                )
                continue
            # Keep search-lane scores/lanes (the resolver row has none); text/rights come from store.
            kept.append(
                stored.model_copy(
                    update={
                        "retrieval_score": hit.retrieval_score,
                        "rerank_score": hit.rerank_score,
                        "retrieval_lanes": hit.retrieval_lanes,
                        "concepts": stored.concepts or hit.concepts,
                    }
                )
            )
        return kept, excluded

    def discover_clips(
        self, *, question: str, teacher_scope: str | None = None, limit: int = 10
    ) -> dict[str, Any]:
        """V1: question -> governed candidate clips (read-only; feeds sequence-plan by id)."""
        from services.first_person_pipeline import CITATION_PLAYBACK_PAD_S

        pad_ms = int(round(CITATION_PLAYBACK_PAD_S * 1000))
        kept, excluded = self._governed_candidates(question, teacher_scope, limit)
        clips: list[dict[str, Any]] = []
        for ev in kept:
            start_ms = round(ev.start_time * 1000) if ev.start_time is not None else None
            end_ms = round(ev.end_time * 1000) if ev.end_time is not None else None
            clips.append(
                {
                    "evidence_id": ev.evidence_id,
                    "source_id": ev.source_id,
                    "source_type": ev.source_type,
                    "source_title": ev.source_title,
                    "source_url": ev.source_url,
                    "verbatim_text": ev.text,
                    "teacher_id": ev.teacher_id,
                    "speaker_label": ev.speaker_label,
                    "speaker_verified": ev.speaker_verified,
                    "speaker_evidence_ref": ev.provenance.get("speaker_evidence_ref"),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    # +/-0.25 s only; the end is not capped because duration is not stored here.
                    "playback_start_ms": max(0, start_ms - pad_ms)
                    if start_ms is not None
                    else None,
                    "playback_end_ms": end_ms + pad_ms if end_ms is not None else None,
                    "rights_status": ev.rights_status,
                    "retrieval_score": ev.retrieval_score,
                    "rerank_score": ev.rerank_score,
                    "retrieval_lanes": ev.retrieval_lanes,
                    "concepts": ev.concepts,
                    "page_number": ev.page_number,
                    # sequence-plan drops unverified speakers; flag so the editor sees why.
                    "eligible_for_sequence": ev.speaker_verified is True
                    and ev.rights_status == "licensed",
                }
            )
        return {
            "question": question,
            "clips": clips,
            "excluded": excluded,
            "evidence_ids": [c["evidence_id"] for c in clips if c["eligible_for_sequence"]],
            "null_reasons": {
                "speaker_evidence_ref": "Not carried on search/resolver candidates unless stored in provenance.",
                "relevance_explanation": "Only numeric retrieval/rerank scores exist; no authored explanation (no LLM prose).",
                "playback_end_cap": "Source duration is not stored on the clip, so the end pad is not capped.",
            },
        }

    def compare_book_and_video(self, topic: str, *, limit: int = 40) -> dict[str, Any]:
        """ED-12a: side-by-side verbatim evidence per concept tag. No generated comparison text."""
        kept, excluded = self._governed_candidates(topic, None, limit)

        def _item(ev: EvidenceCandidate) -> dict[str, Any]:
            return {
                "evidence_id": ev.evidence_id,
                "verbatim_text": ev.text,
                "teacher_id": ev.teacher_id,
                "source_title": ev.source_title,
                "source_url": ev.source_url,
                "source_type": ev.source_type,
                "page_number": ev.page_number,
                "start_time": ev.start_time,
            }

        by_concept: dict[str, dict[str, list[dict[str, Any]]]] = {}
        untagged: list[str] = []
        for ev in kept:
            if not ev.concepts:
                untagged.append(ev.evidence_id)
            side = "book" if ev.source_type == "book" else "video"
            for c in ev.concepts:
                by_concept.setdefault(c, {"book": [], "video": []})[side].append(_item(ev))
        rows = [{"concept": c, **v} for c, v in sorted(by_concept.items())]
        return {
            "topic": topic,
            "concepts": rows,
            "agreement": [r["concept"] for r in rows if r["book"] and r["video"]],
            "only_in_book": [r["concept"] for r in rows if r["book"] and not r["video"]],
            "only_in_video": [r["concept"] for r in rows if r["video"] and not r["book"]],
            # Co-tagging is not semantic agreement; the editor reads the verbatim pairs.
            "agreement_basis": "shared_concept_tag_only",
            "untagged_evidence_ids": untagged,
            "excluded": excluded,
        }

    _DATE_FIELDS = ("published_at", "upload_date", "recorded_at")

    @staticmethod
    def _parse_date(raw: Any) -> datetime | None:
        s = str(raw or "").strip()
        for fmt in ("%Y%m%d", "%Y-%m-%d"):
            try:
                return datetime.strptime(s[:10] if "-" in s else s, fmt).replace(tzinfo=UTC)
            except ValueError:
                continue
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=UTC)

    def teaching_evolution(self, topic: str, *, limit: int = 40) -> dict[str, Any]:
        """ED-12b: evidence ordered by a real stored date; undated items are listed, never guessed."""
        kept, excluded = self._governed_candidates(topic, None, limit)
        dated: list[tuple[datetime, dict[str, Any]]] = []
        undated: list[dict[str, Any]] = []
        for ev in kept:
            row = {
                "evidence_id": ev.evidence_id,
                "verbatim_text": ev.text,
                "teacher_id": ev.teacher_id,
                "source_title": ev.source_title,
                "source_type": ev.source_type,
            }
            for field in self._DATE_FIELDS:
                parsed = self._parse_date(ev.provenance.get(field))
                if parsed is not None:
                    dated.append(
                        (parsed, {**row, "date": parsed.date().isoformat(), "date_field": field})
                    )
                    break
            else:
                undated.append(row)
        dated.sort(key=lambda p: (p[0], p[1]["evidence_id"]))
        return {
            "topic": topic,
            "dated": [r for _, r in dated],
            "undated": undated,
            "field_unavailable": None
            if dated
            else {
                "fields": list(self._DATE_FIELDS),
                "reason": "No returned evidence carries a publication/recording date in its stored "
                "provenance. source_release_version is a corpus release, not a teaching date, "
                "so it is not used.",
            },
            "excluded": excluded,
        }

    def _build_opportunities(
        self, demand_rows: list[dict[str, Any]], *, limit: int = 10
    ) -> list[ContentOpportunity]:
        ingest_meta = self._ingestion_status_fn() if self._ingestion_status_fn else {}
        registration = ingest_meta.get("book_registration", "unknown")
        projection = ingest_meta.get("book_projection", "unknown")
        if registration == "none":
            completeness_note = (
                "No active licensed book evidence was found in the scanned tenant and corpus."
            )
        elif registration != "present":
            completeness_note = (
                "Current book registration could not be established; coverage is unknown."
            )
        elif projection == "present":
            completeness_note = "Some active licensed book evidence is projected; overall source coverage is unknown."
        elif projection == "none":
            completeness_note = "Active licensed book evidence exists, but none was found in the governed projection."
        else:
            completeness_note = (
                "Active licensed book evidence exists; governed projection availability is unknown."
            )

        opportunities: list[ContentOpportunity] = []
        for row in demand_rows[:limit]:
            topic = str(row.get("topic") or "").strip()
            if not topic:
                continue
            evidence = self._search_fn(topic, None, 8)
            q_cnt = int(row.get("query_count", 0))
            raw_abstain = row.get("abstain_rate")
            abstain_rate = float(raw_abstain) if raw_abstain is not None else None
            ev_cnt = len(evidence)

            source_count = len({item.source_id for item in evidence if item.source_id})

            if ev_cnt == 0 and getattr(evidence, "lane_errors", []):
                opp_type = "coverage_unknown"
                rationale = f"{q_cnt} seeker queries; retrieval was degraded, so evidence coverage is unknown."
            elif ev_cnt == 0 and registration == "none":
                opp_type = "missing_source_ingestion"
                rationale = f"{q_cnt} seeker queries with 0 indexed first-person hits; verify uningested books/talks before concluding a teaching gap."
            elif (abstain_rate or 0.0) >= 0.4 or ev_cnt <= 2:
                opp_type = "high_demand_low_coverage"
                abstain_note = (
                    f" (abstain rate {abstain_rate:.0%})" if abstain_rate is not None else ""
                )
                rationale = f"{q_cnt} seeker queries{abstain_note} backed by only {ev_cnt} indexed evidence passages."
            elif source_count >= 2:
                opp_type = "cross_source_synthesis"
                rationale = f"{q_cnt} seeker queries with {ev_cnt} verified passages across {source_count} sources."
            else:
                opp_type = "single_source_depth"
                rationale = f"{q_cnt} seeker queries with {ev_cnt} passages; no independent second source was established."

            opportunities.append(
                ContentOpportunity(
                    topic=topic,
                    opportunity_type=opp_type,
                    seeker_query_count=q_cnt,
                    abstain_rate=abstain_rate,
                    indexed_evidence_count=ev_cnt,
                    ingestion_completeness_note=completeness_note,
                    rationale=rationale,
                    supporting_evidence_ids=[e.evidence_id for e in evidence[:5]],
                    proposed_angle=f"Grounded teaching deep-dive on '{topic}' bridging verified talks and seeker questions.",
                )
            )
        return opportunities

    def _check_blocks(
        self,
        blocks: list[ScriptBlock],
        *,
        expected_source_versions: dict[str, str] | None = None,
        resolved_records: dict[str, EvidenceCandidate] | None = None,
    ) -> tuple[ClaimVerificationReport, str, dict[str, dict[str, Any]]]:
        wanted = sorted({evidence_id for block in blocks for evidence_id in block.evidence_ids})
        records = resolved_records
        if records is None:
            records = self._evidence_resolver(wanted) if wanted and self._evidence_resolver else {}
        by_id = {
            key: records[key]
            for key in wanted
            if key in records and records[key].evidence_id == key
        }
        pool = list(by_id.values())
        claims = [
            ClaimEvidenceMapping(
                claim_id=b.block_id,
                claim_text=b.text,
                epistemic_category=_BLOCK_TO_EPISTEMIC[b.block_type],
                teacher_attributed=b.teacher_attributed,
                evidence_ids=b.evidence_ids,
            )
            for b in blocks
        ]
        report = self._verifier.verify_claims(
            claims,
            pool,
            expected_source_versions=expected_source_versions,
        )
        for mapping in report.mappings:
            missing = set(mapping.evidence_ids) - by_id.keys()
            if missing:
                if mapping.verification_status != "unverifiable":
                    report.unsupported_count += 1
                mapping.verification_status = "unverifiable"
                mapping.supporting_source_ids = []
                mapping.notes = "Referenced evidence is unavailable or inactive."
                report.passed = False
                report.summary = "One or more claims reference unavailable or inactive evidence."
        if not blocks or len({block.block_id for block in blocks}) != len(blocks):
            report.passed = False
            report.summary = "A script requires at least one block and unique block IDs."
        digest = hashlib.sha256()
        for record in pool:
            digest.update(
                json.dumps(record.model_dump(mode="json"), sort_keys=True).encode("utf-8")
            )
        revision = {
            record.evidence_id: {
                "teacher_id": record.teacher_id,
                "speaker_evidence_ref": record.provenance.get("speaker_evidence_ref"),
                "rights_basis_ref": record.provenance.get("rights_basis_ref"),
            }
            for record in pool
        }
        return report, digest.hexdigest(), revision

    def fact_check_blocks(
        self,
        blocks: list[ScriptBlock],
        *,
        expected_source_versions: dict[str, str] | None = None,
    ) -> ClaimVerificationReport:
        report, _, _ = self._check_blocks(blocks, expected_source_versions=expected_source_versions)
        return report

    def build_verified_script(
        self,
        *,
        title: str,
        topic: str,
        blocks: list[ScriptBlock],
    ) -> EditorialScript:
        report, digest, revision = self._check_blocks(blocks)
        return EditorialScript(
            script_id=str(uuid.uuid4()),
            title=title,
            topic=topic,
            blocks=blocks,
            verification=report,
            evidence_digest=digest,
            evidence_revision=revision,
        )

    # --- Project Workflow State Machine ---

    def create_project(
        self,
        *,
        title: str,
        topic: str,
        objective: str = "",
        target_format: str = "youtube_video",
        author_id: str | None = None,
        project_id: str | None = None,
    ) -> EditorialProject:
        author = author_id.strip() if author_id and author_id.strip() else None
        if project_id is not None:
            # A client-chosen ID makes a retried create idempotent: if the first attempt did
            # land, return it instead of failing on the duplicate insert. The lookup is
            # tenant-scoped by the store, so another tenant's project is never returned.
            existing = self._store.get(project_id)
            if existing is not None:
                if (existing.title, existing.topic, existing.objective, existing.author_id) != (
                    title,
                    topic,
                    objective,
                    author,
                ) or existing.target_format != target_format:
                    raise EditorialStoreConflict("Editorial project ID already used")
                return existing
        proj = EditorialProject(
            project_id=project_id or str(uuid.uuid4()),
            title=title,
            topic=topic,
            objective=objective,
            target_format=target_format,
            status="idea",
            author_id=author,
        )
        entry = self._audit_entry("project_created", author, None, "idea", proj.created_at)
        proj = proj.model_copy(update={"audit_log": [entry]})
        self._store.commit(proj, entry, previous=None)
        return proj

    def get_project(self, project_id: str) -> EditorialProject | None:
        return self._store.get(project_id)

    def list_projects(self) -> list[EditorialProject]:
        return self._store.list()

    def project_read_views(self, projects: list[EditorialProject]) -> list[dict[str, Any]]:
        """Project stored history alongside a fresh canonical check of each saved script."""
        scripts = [
            project.script
            for project in projects
            if project.script
            and project.script.verification.passed
            and project.script.evidence_digest
        ]
        ids = sorted(
            {
                evidence_id
                for script in scripts
                for block in script.blocks
                for evidence_id in block.evidence_ids
            }
        )
        records: dict[str, EvidenceCandidate] | None = {}
        if ids:
            if self._evidence_resolver is None:
                records = None
            else:
                try:
                    for offset in range(0, len(ids), 256):
                        records.update(self._evidence_resolver(ids[offset : offset + 256]))
                except EvidenceGovernanceUnavailable:
                    records = None
        return [
            {
                **project.model_dump(mode="json"),
                "script_evidence_status": self._script_evidence_status(project.script, records),
                "dossier_evidence_status": "saved_snapshot" if project.dossier else None,
            }
            for project in projects
        ]

    def _script_evidence_status(
        self, script: EditorialScript | None, records: dict[str, EvidenceCandidate] | None
    ) -> Literal["no_script", "eligible", "ineligible", "unavailable"]:
        if script is None:
            return "no_script"
        if not script.verification.passed:
            return "ineligible"
        if not script.evidence_digest or records is None:
            return "unavailable"
        report, digest, _ = self._check_blocks(script.blocks, resolved_records=records)
        return "eligible" if report.passed and digest == script.evidence_digest else "ineligible"

    @staticmethod
    def _audit_entry(
        event: str,
        actor_id: str | None,
        from_state: str | None,
        to_state: str,
        at: datetime,
        **detail: Any,
    ) -> dict[str, Any]:
        return {
            "event": event,
            "at": at.isoformat(),
            "actor_id": actor_id,
            "from_state": from_state,
            "to_state": to_state,
            **detail,
        }

    def _commit(
        self,
        proj: EditorialProject,
        event: str,
        actor_id: str | None,
        updates: dict[str, Any],
        **detail: Any,
    ) -> EditorialProject:
        """Apply a state transition, append an audit entry, persist. Store errors propagate."""
        if proj.status == "archived":
            raise EditorialApprovalError("Archived projects cannot be modified.")
        if event.endswith("_attached"):
            updates = {
                **updates,
                "approved_by": None,
                "approved_at": None,
                "approval_notes": "",
                "approved_script_id": None,
                "published_at": None,
            }
        now = datetime.now(UTC)
        to_state = updates.get("status", proj.status)
        entry = self._audit_entry(event, actor_id, proj.status, to_state, now, **detail)
        updated = proj.model_copy(
            update={**updates, "audit_log": [*proj.audit_log, entry], "updated_at": now}
        )
        self._store.commit(updated, entry, previous=proj)
        return updated

    def generate_brief(
        self,
        *,
        dossier: EditorialDossier,
        target_format: str = "youtube_video",
        audience_need: str = "",
    ) -> EditorialBrief:
        """Synthesize a sourced editorial brief grounded strictly in dossier evidence."""
        angle = (
            dossier.underexplored_angles[0]
            if dossier.underexplored_angles
            else f"Examine '{dossier.topic}' through verbatim source citations."
        )
        return EditorialBrief(
            brief_id=str(uuid.uuid4()),
            topic=dossier.topic,
            target_format=target_format,
            core_thesis=dossier.objective
            or f"Explore '{dossier.topic}' grounded in verified Ekam teachings.",
            audience_need=audience_need
            or "Seekers asking practical and existential questions on this theme.",
            primary_evidence_ids=[ev.evidence_id for ev in dossier.evidence_items[:6]],
            differentiating_angle=angle,
        )

    def generate_outline(
        self,
        *,
        title: str,
        dossier: EditorialDossier,
        brief: EditorialBrief | None = None,
    ) -> EditorialOutline:
        """Generate a structured, evidence-linked editorial outline before script drafting."""
        ev_ids = [ev.evidence_id for ev in dossier.evidence_items]
        sections = [
            OutlineSection(
                order=1,
                heading="Opening Framing (Editorial Narration)",
                epistemic_role="editorial_narration",
                supporting_evidence_ids=[],
                notes=brief.audience_need
                if brief
                else f"Frame why '{dossier.topic}' matters to seekers.",
            ),
            OutlineSection(
                order=2,
                heading="Primary Teacher Quotations",
                epistemic_role="exact_quote",
                supporting_evidence_ids=ev_ids[:3],
                notes="Present exact teacher words with timestamp/page citations.",
            ),
            OutlineSection(
                order=3,
                heading="Cross-Source Synthesis & Context",
                epistemic_role="proposed_connection",
                supporting_evidence_ids=ev_ids[3:6] or ev_ids[:2],
                notes="Clearly label cross-talk or book-to-video synthesis as editorial interpretation.",
            ),
        ]
        return EditorialOutline(
            outline_id=str(uuid.uuid4()),
            title=title,
            topic=dossier.topic,
            sections=sections,
        )

    def attach_dossier(
        self, project_id: str, dossier: EditorialDossier, *, actor_id: str | None = None
    ) -> EditorialProject:
        return self._commit(
            self._require_project(project_id),
            "dossier_attached",
            actor_id,
            {"dossier": dossier, "status": "research"},
            evidence_count=len(dossier.evidence_items),
        )

    def attach_brief(
        self, project_id: str, brief: EditorialBrief, *, actor_id: str | None = None
    ) -> EditorialProject:
        return self._commit(
            self._require_project(project_id),
            "brief_attached",
            actor_id,
            {"brief": brief, "status": "brief"},
            brief_id=brief.brief_id,
        )

    def attach_outline(
        self, project_id: str, outline: EditorialOutline, *, actor_id: str | None = None
    ) -> EditorialProject:
        return self._commit(
            self._require_project(project_id),
            "outline_attached",
            actor_id,
            {"outline": outline, "status": "outline"},
            outline_id=outline.outline_id,
        )

    def attach_teaching_sequence(
        self, project_id: str, *, actor_id: str | None = None
    ) -> EditorialProject:
        """Order dossier evidence into a Challenge->Insight->Practice->Reflection sequence."""
        from services.video_composition import plan_sequence

        proj = self._require_project(project_id)
        if proj.status == "archived":
            raise EditorialApprovalError("Archived projects cannot be modified.")
        dossier = proj.dossier or self.generate_dossier(topic=proj.topic, objective=proj.objective)
        candidates = [
            {
                "evidence_id": ev.evidence_id,
                "verbatim_text": ev.text,
                "source_url": ev.source_url,
                "teacher_id": ev.teacher_id,
            }
            for ev in dossier.evidence_items
        ]
        planned = plan_sequence(candidates, query=proj.topic)
        steps = [
            TeachingSequenceStep(
                evidence_id=item["evidence_id"],
                role=item["role"],
                why=item["why"],
                excerpt=item.get("verbatim_text", ""),
                source_url=item.get("source_url", ""),
                teacher_id=item.get("teacher_id"),
            )
            for item in planned
        ]
        return self._commit(
            proj,
            "teaching_sequence_attached",
            actor_id,
            {"teaching_sequence": steps, "status": "teaching_sequence"},
            step_count=len(steps),
        )

    def advance_stage(
        self,
        project_id: str,
        target_stage: EditorialStage,
        *,
        actor_id: str | None = None,
        notes: str = "",
    ) -> EditorialProject:
        """Enforce legal lifecycle stage transitions across all 16 spec 9.1 stages."""
        proj = self._require_project(project_id)
        if proj.status == "archived":
            raise EditorialApprovalError("Archived projects cannot transition further.")
        if target_stage == proj.status:
            return proj
        if target_stage == "archived":
            return self._commit(
                proj,
                "stage_changed",
                actor_id,
                {"status": "archived"},
                notes=notes,
            )
        if target_stage in ("review", "approved", "published"):
            raise EditorialApprovalError(
                f"Stage '{target_stage}' requires its dedicated governance action."
            )
        if target_stage == "production":
            if (
                proj.status != "approved"
                or not proj.approved_by
                or proj.script is None
                or proj.approved_script_id != proj.script.script_id
            ):
                raise EditorialApprovalError("Production requires an approved script.")
            report, digest, _ = self._check_blocks(proj.script.blocks)
            if not report.passed or digest != proj.script.evidence_digest:
                raise EditorialApprovalError("Production blocked: evidence changed after approval.")
            return self._commit(
                proj,
                "stage_changed",
                actor_id,
                {"status": "production"},
                notes=notes,
            )
        if target_stage == "feedback":
            if proj.status != "published":
                raise EditorialApprovalError("Feedback requires a published project.")
            return self._commit(
                proj,
                "stage_changed",
                actor_id,
                {"status": "feedback"},
                notes=notes,
            )
        cur_rank = _PLANNING_RANK.get(proj.status)
        tgt_rank = _PLANNING_RANK.get(target_stage)
        if cur_rank is None or tgt_rank is None or tgt_rank <= cur_rank:
            raise EditorialApprovalError(
                f"Illegal stage transition from '{proj.status}' to '{target_stage}'."
            )
        return self._commit(
            proj,
            "stage_changed",
            actor_id,
            {"status": target_stage},
            notes=notes,
        )

    def set_program(
        self, project_id: str, sessions: list[ProgramSession], *, actor_id: str | None = None
    ) -> EditorialProject:
        """Replace the program plan after proving every bound teaching is currently available."""
        plan = ProgramPlan(sessions=sessions)
        if self._evidence_resolver is None:
            raise EvidenceGovernanceUnavailable("Evidence verification unavailable")
        ids = [e for s in plan.sessions for e in s.evidence_ids]
        current = self._evidence_resolver(ids)
        if set(current) != set(ids):
            raise ProgramEvidenceError("Program references evidence that is not available")
        # "program_updated" deliberately does not end in "_attached": a program edit must not
        # clear a script approval, which _commit does for every *_attached event.
        return self._commit(
            self._require_project(project_id),
            "program_updated",
            actor_id,
            {"program": plan},
            session_count=len(plan.sessions),
        )

    def resume_retreat(self, project_id: str, *, actor_id: str | None = None) -> EditorialProject:
        """Run only the missing preparation stages so a retry after failure never redoes work.

        The project snapshot is the durable draft: its topic/objective hold the request and the
        presence of dossier/brief/outline holds the progress.
        """
        proj = self._require_project(project_id)
        if proj.target_format != "retreat_session":
            raise ValueError("Only retreat session projects can be resumed")
        if proj.dossier is None:
            proj = self.attach_dossier(
                project_id,
                self.generate_dossier(topic=proj.topic, objective=proj.objective, max_evidence=15),
                actor_id=actor_id,
            )
        if proj.brief is None:
            proj = self.attach_brief(
                project_id,
                self.generate_brief(dossier=proj.dossier, target_format=proj.target_format),
                actor_id=actor_id,
            )
        if proj.outline is None:
            proj = self.attach_outline(
                project_id,
                self.generate_outline(title=proj.title, dossier=proj.dossier, brief=proj.brief),
                actor_id=actor_id,
            )
        return proj

    def attach_script_revision(
        self,
        project_id: str,
        *,
        title: str,
        topic: str,
        blocks: list[ScriptBlock],
        actor_id: str,
        expected_script_id: str | None = None,
    ) -> EditorialProject:
        proj = self._require_project(project_id)
        if expected_script_id is not None and (
            proj.script is None or proj.script.script_id != expected_script_id
        ):
            raise EditorialStoreConflict("The script has changed. Load the project again.")
        script = self.build_verified_script(title=title, topic=topic, blocks=blocks)
        return self._commit_script(proj, script, actor_id)

    def attach_script(
        self, project_id: str, script: EditorialScript, *, actor_id: str | None = None
    ) -> EditorialProject:
        proj = self._require_project(project_id)
        report, digest, revision = self._check_blocks(script.blocks)
        if not script.verification.passed:
            report = script.verification
        script = script.model_copy(
            update={
                "verification": report,
                "evidence_digest": digest,
                "evidence_revision": revision,
            }
        )
        return self._commit_script(proj, script, actor_id)

    def _commit_script(
        self, proj: EditorialProject, script: EditorialScript, actor_id: str | None
    ) -> EditorialProject:
        return self._commit(
            proj,
            "script_attached",
            actor_id,
            {
                "script": script,
                "script_revisions": [*proj.script_revisions, script],
                "status": "review",
            },
            passed=script.verification.passed,
        )

    def approve_project(
        self,
        project_id: str,
        *,
        reviewer_id: str,
        notes: str = "",
        expected_script_id: str | None = None,
    ) -> EditorialProject:
        """Mandatory human approval gate — refuses if script or claim verification failed."""
        proj = self._require_project(project_id)
        if not reviewer_id or not reviewer_id.strip():
            raise EditorialApprovalError("Human reviewer_id is mandatory for approval.")
        if reviewer_id.strip().lower() in {"ai", "llm", "system", "auto"}:
            raise EditorialApprovalError(
                "Autonomous AI approval is forbidden; human reviewer required."
            )
        if proj.status != "review" or proj.script is None:
            raise EditorialApprovalError("Cannot approve project without a script in review.")
        if expected_script_id is not None and proj.script.script_id != expected_script_id:
            raise EditorialApprovalError(
                "Script revision changed. Reload the project before approving."
            )
        if not proj.script.verification.passed:
            raise EditorialApprovalError(
                f"Cannot approve project with failing claim verification: {proj.script.verification.summary}"
            )
        reviewer = reviewer_id.strip()
        author = _norm(proj.author_id)
        if not author:
            raise EditorialApprovalError(
                "Cannot approve a project with no recorded author; author/approver separation "
                "cannot be verified."
            )
        contributors = {author} | {
            _norm(e.get("actor_id"))
            for e in proj.audit_log
            if str(e.get("event", "")).endswith("_attached")
        }
        if _norm(reviewer) in contributors:
            raise EditorialApprovalError(
                "Approver must differ from the project's author and from anyone who attached "
                "content to it; ask another reviewer to approve."
            )
        report, digest, _ = self._check_blocks(proj.script.blocks)
        if not report.passed or digest != proj.script.evidence_digest:
            raise EditorialApprovalError(
                "Evidence changed since attachment. Reattach the script for review."
            )
        script = proj.script.model_copy(update={"verification": report, "evidence_digest": digest})
        now = datetime.now(UTC)
        return self._commit(
            proj,
            "human_approved",
            reviewer,
            {
                "status": "approved",
                "approved_by": reviewer,
                "approved_at": now,
                "approval_notes": notes,
                "script": script,
                "approved_script_id": script.script_id,
            },
            reviewer_id=reviewer,
        )

    def export_approved_script(self, project_id: str) -> dict[str, Any]:
        """Production hand-off: only an approved script, re-verified against live evidence."""
        proj = self._require_project(project_id)
        if (
            proj.status not in ("approved", "published")
            or not proj.approved_by
            or proj.script is None
            or proj.approved_script_id != proj.script.script_id
        ):
            raise EditorialApprovalError("Export blocked: an approved script is required.")
        wanted = sorted({e for b in proj.script.blocks for e in b.evidence_ids})
        records = self._evidence_resolver(wanted) if wanted and self._evidence_resolver else {}
        report, digest, _ = self._check_blocks(proj.script.blocks, resolved_records=records)
        if not report.passed or digest != proj.script.evidence_digest:
            raise EditorialApprovalError("Export blocked: evidence changed after approval.")
        fields = {
            "evidence_id",
            "source_id",
            "source_title",
            "source_url",
            "source_type",
            "teacher_id",
            "start_time",
            "end_time",
            "page_number",
            "chapter",
        }
        return {
            "format": "editorial-script-v1",
            "project_id": proj.project_id,
            "script_id": proj.script.script_id,
            "title": proj.script.title,
            "approved_by": proj.approved_by,
            "approved_at": proj.approved_at.isoformat() if proj.approved_at else None,
            "blocks": [b.model_dump(mode="json") for b in proj.script.blocks],
            "citations": [records[k].model_dump(mode="json", include=fields) for k in wanted],
        }

    def publish_project(self, project_id: str, *, publisher_id: str) -> EditorialProject:
        """Refuse publication unless a human has approved a passing claim-verified script."""
        proj = self._require_project(project_id)
        if (
            not _norm(publisher_id)
            or proj.status not in ("approved", "production")
            or not proj.approved_by
            or proj.script is None
            or proj.approved_script_id != proj.script.script_id
        ):
            raise EditorialApprovalError(
                "Publication blocked: human editorial approval is mandatory before publishing."
            )
        report, digest, _ = self._check_blocks(proj.script.blocks)
        if not report.passed or digest != proj.script.evidence_digest:
            raise EditorialApprovalError("Publication blocked: evidence changed after approval.")
        return self._commit(
            proj,
            "published",
            publisher_id,
            {"status": "published", "published_at": datetime.now(UTC)},
            publisher_id=publisher_id,
        )

    def _require_project(self, project_id: str) -> EditorialProject:
        proj = self._store.get(project_id)
        if proj is None:
            raise KeyError(f"Editorial project not found: {project_id}")
        return proj
