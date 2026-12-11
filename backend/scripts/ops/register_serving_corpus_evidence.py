#!/usr/bin/env python3
"""Plan (dry-run) or perform registration of the first-person serving corpus as governed evidence.

Why: the governed chat evidence harness has no evidence (0 rows in canonical_evidence /
source_releases). ``EvidenceGovernanceStore.register_source`` creates an immutable PENDING
release per source video. Rights and review approval stay HUMAN decisions afterwards; this
script never decides them.

Default mode is --dry-run: it only READS the Qdrant collection (scroll) and never builds a
Supabase client, so nothing can be written. --apply exists but needs BOTH the flag and
REGISTER_EVIDENCE_CONFIRM=<collection>. Take a Qdrant + Supabase snapshot first
(backend/CLAUDE.md: dry-run -> snapshot -> ask -> apply).

Run from backend/ with the host venv:  .venv/bin/python3 scripts/ops/register_serving_corpus_evidence.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from pydantic import ValidationError  # noqa: E402

from domain.evidence_contract import (  # noqa: E402
    CanonicalEvidenceRecord,
    SourceType,
    content_sha256,
    make_evidence_id,
    make_source_id,
)
from domain.first_person_context import SourceSpan, clip_text_hash  # noqa: E402
from ingest.caption_timing_intake import (  # noqa: E402
    CaptionTimingIntakeError,
    attach_grounded_caption_cues,
)
from services.evidence_governance import (  # noqa: E402
    SPEAKER_PROVENANCE_PREFIX,
    EvidenceGovernanceStore,
    first_person_span_gate_reasons,
)
from services.first_person_context_store import FirstPersonContextStore  # noqa: E402
from services.first_person_scope import span_in_scope  # noqa: E402
from services.first_person_serving_contract import V13_SHADOW_COLLECTION  # noqa: E402

# Serving reads only the child unit (first_person_context_store RECORD_TYPE_CHILD filters on it;
# parent_unit rows are context containers, never quoted).
SERVING_RECORD_TYPE = "retrieval_child"
# Keys the serving reader strips before SourceSpan validation (first_person_context_store._strip_record_type).
_NON_SPAN_KEYS = ("record_type", "audio_start_ms", "audio_end_ms", "speaker", "caption_cues")
_SAMPLE_N = 5
# The single existing frozen collection this migration tool recognizes as unscoped.
_FROZEN_SCOPE = ("oneness", "askmukthiguru")
# Mirrors register_evidence_timed_source's batch limit.
_MAX_TIMED_SPANS = 4000


def _registration_scope(collection: str, tenant_id: str, corpus_id: str) -> tuple[str, str, str]:
    collection, tenant_id, corpus_id = (
        collection.strip(),
        tenant_id.strip().lower(),
        corpus_id.strip(),
    )
    if not collection or not tenant_id or not corpus_id:
        raise ValueError("Registration requires an explicit collection, tenant, and corpus")
    if collection == V13_SHADOW_COLLECTION and (tenant_id, corpus_id) != _FROZEN_SCOPE:
        raise ValueError("The frozen serving collection is restricted to oneness/askmukthiguru")
    return collection, tenant_id, corpus_id


# Human decisions that remain after --apply; surfaced verbatim in the report.
HUMAN_APPROVALS_REQUIRED = [
    "Per release: rights decision (licensed + rights_basis_ref) by the rights owner; never inferred from stored domain_rights_status.",
    "Per release: review approval (verification_status human_verified) by a human reviewer.",
    "Per span: speaker review reference (speaker_evidence_ref) so the canonical adapter accepts the span.",
    "Then activation (enqueues corpus_sync_outbox) and a drain into GovernedQdrantProjection; both are separate, snapshot-first steps.",
]


def scroll_payloads(qdrant_url: str, collection: str, page: int = 512) -> Iterator[dict[str, Any]]:
    """Read-only scroll of every point payload (POST .../points/scroll; no vectors)."""
    offset: Any = None
    while True:
        body: dict[str, Any] = {"limit": page, "with_payload": True, "with_vector": False}
        if offset is not None:
            body["offset"] = offset
        req = urllib.request.Request(
            f"{qdrant_url.rstrip('/')}/collections/{collection}/points/scroll",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - operator-supplied URL
            result = json.load(resp)["result"]
        for point in result["points"]:
            yield {"_point_id": str(point["id"]), **(point.get("payload") or {})}
        offset = result.get("next_page_offset")
        if offset is None:
            return


def map_payload(
    payload: dict[str, Any], *, assume_undeclared_language_english: bool = False
) -> tuple[CanonicalEvidenceRecord | None, str | None]:
    """Map one stored child payload to a CanonicalEvidenceRecord, or (None, refusal_reason).

    The dry run checks local intake prerequisites, not the current database state. Nothing is
    inferred: teacher_id is the stored guru_id, the quote is the stored verbatim_text untouched,
    and timed evidence requires explicit stored cues.
    """
    if payload.get("record_type") != SERVING_RECORD_TYPE:
        return None, "not_serving_child_record"
    if payload.get("speaker_verified") is not True:
        return None, "speaker_not_verified"
    # Same predicate the serving reader applies (first_person_context_store: quarantine_reason
    # set, or quality_status blocked/quarantined); not a stricter guessed allowlist.
    if FirstPersonContextStore._payload_is_quarantined(payload):
        return None, "quarantined"

    text = payload.get("verbatim_text")
    if not isinstance(text, str) or not text:
        return None, "missing_verbatim_text"
    # Integrity (invariants 2/13): v10+ discriminating field is source_text_hash, recomputed here.
    if payload.get("source_text_hash") != clip_text_hash(text):
        return None, "source_text_hash_mismatch"

    data = {k: v for k, v in payload.items() if k not in _NON_SPAN_KEYS and k != "_point_id"}
    try:
        stored = SourceSpan.model_validate(data)
    except ValidationError:
        return None, "span_schema_invalid"

    # SourceSpan.language is optional and documents None as "undeclared (English corpus)".
    # Writing "en" into governed provenance is a claim, so refuse unless the operator opts in.
    if not stored.language and not assume_undeclared_language_english:
        return None, "language_undeclared"

    teacher = stored.guru_id  # stored speaker/guru identity; never derived from the text
    url = stored.source_url
    source_id = make_source_id(url)
    source_version = stored.source_version or "1"
    locator = f"t:{stored.start_ms}-{stored.end_ms}"
    evidence_id = make_evidence_id(
        source_id=source_id,
        source_version=source_version,
        segment_version="1",
        locator=locator,
        text_hash=content_sha256(text),
    )
    # Fill the identity fields that registration itself assigns; every stored claim is kept.
    # Only reached for a declared language, or with the explicit operator opt-in above.
    fp = stored.model_copy(
        update={
            "evidence_id": evidence_id,
            "source_version": source_version,
            "language": stored.language or "en",
        }
    )
    try:
        record = CanonicalEvidenceRecord(
            evidence_id=evidence_id,
            source_id=source_id,
            teacher_id=teacher,
            source_type=SourceType.VIDEO,
            source_title=str(payload.get("video_title") or payload.get("title") or ""),
            canonical_uri=url,
            original_text=text,
            start_time_ms=fp.start_ms,
            end_time_ms=fp.end_ms,
            language=fp.language or "en",
            source_version=source_version,
            chunker_version=fp.chunker_version,
            # rights/review are human decisions: record stays unverified, the stored claims
            # live untouched inside first_person_span for the later adapter checks.
            rights_status="unverified",
            speaker_verified=False,
            content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            provenance={
                "first_person_span": fp.model_dump(mode="json"),
                "source_artifact_sha256": fp.source_artifact_sha256,
            },
        )
    except ValidationError:
        return None, "record_schema_invalid"
    reasons = register_refusal_reasons(record, fp)
    if reasons:
        # "+only" marks spans whose single blocker is the unstamped chunker_version, so the
        # report shows what a source-side chunker stamp (not an inference) would unlock.
        return None, reasons[0] + ("+only" if len(reasons) == 1 else "")
    return _with_timed_cues(record, payload.get("caption_cues"))


def _with_timed_cues(
    record: CanonicalEvidenceRecord, cues: Any
) -> tuple[CanonicalEvidenceRecord | None, str | None]:
    # Timed SQL requires a non-empty list. Never synthesize cue timings from span bounds
    # or use the full quote as a substitute for missing stored cues.
    if not isinstance(cues, list) or not cues:
        return None, "caption_cues_missing"
    try:
        [timed], _ = attach_grounded_caption_cues([record], {record.evidence_id: cues}, strict=True)
    except CaptionTimingIntakeError:
        return None, "caption_cues_invalid"
    if not timed.provenance.get("caption_cues"):
        return None, "caption_cues_invalid"
    return timed, None


def register_refusal_reasons(record: CanonicalEvidenceRecord, fp: SourceSpan) -> list[str]:
    """register_source's first_person_span gate: the shared validator, not a copy of it."""
    return [
        r if not r.startswith(SPEAKER_PROVENANCE_PREFIX) else r[:80]
        for r in first_person_span_gate_reasons(record, fp)
    ]


def source_checksum(spans: list[CanonicalEvidenceRecord]) -> str:
    """The source's own artifact hash, as the other register_source callers pass.

    canonical_pdf_intake passes the sha256 of the source file; caption_timing_intake the sha256
    of the source's canonical content; ingest/pipeline.py the sha256 of the source text. Here the
    source's stored artifact hash (one per video) is that value. Mixed hashes in one source are
    ambiguous, so they raise rather than being merged into an invented digest.
    """
    hashes = {str(s.provenance.get("source_artifact_sha256")) for s in spans}
    if len(hashes) != 1:
        raise ValueError(f"source has {len(hashes)} distinct source_artifact_sha256 values")
    return hashes.pop()


def plan(
    payloads: Iterable[dict[str, Any]],
    *,
    collection: str,
    tenant_id: str,
    corpus_id: str,
    assume_undeclared_language_english: bool = False,
) -> dict[str, Any]:
    collection, tenant_id, corpus_id = _registration_scope(collection, tenant_id, corpus_id)
    # The shared resolver derives missing scope from settings only on this known frozen
    # collection. A mismatching configured default still fails the exact scope comparison.
    frozen = collection == V13_SHADOW_COLLECTION
    reasons: Counter[str] = Counter()
    only_blocker: Counter[str] = Counter()
    samples: dict[str, list[str]] = defaultdict(list)
    per_source: dict[str, list[CanonicalEvidenceRecord]] = defaultdict(list)
    rights_by_source: dict[str, Counter[str]] = defaultdict(Counter)
    cue_blocked_sources: set[str] = set()
    total = 0
    for payload in payloads:
        total += 1
        if not span_in_scope(
            payload, tenant_id=tenant_id, corpus_id=corpus_id, frozen_legacy=frozen
        ):
            record, reason = None, "source_scope_missing_or_mismatch"
        else:
            record, reason = map_payload(
                payload, assume_undeclared_language_english=assume_undeclared_language_english
            )
        if reason:
            reason, _, only = reason.partition("+")
            reasons[reason] += 1
            if reason in {"caption_cues_missing", "caption_cues_invalid"}:
                # Do not lock an otherwise eligible source into a permanently incomplete
                # span set: SQL treats this artifact checksum's release as immutable.
                cue_blocked_sources.add(payload["source_url"])
            if only:
                only_blocker[reason] += 1
            if len(samples[reason]) < _SAMPLE_N:
                samples[reason].append(payload["_point_id"])
            continue
        assert record is not None
        per_source[record.canonical_uri].append(record)
        rights_by_source[record.canonical_uri][str(payload.get("domain_rights_status"))] += 1
    for uri in list(per_source):
        spans = per_source[uri]
        if uri in cue_blocked_sources:
            reasons["incomplete_timed_source"] += len(per_source.pop(uri))
            continue
        if len(spans) > _MAX_TIMED_SPANS:
            reasons["timed_source_span_limit"] += len(per_source.pop(uri))
            continue
        if len({span.evidence_id for span in spans}) != len(spans):
            reasons["duplicate_evidence_id"] += len(per_source.pop(uri))
            continue
        try:
            source_checksum(spans)
        except ValueError:
            reasons["mixed_source_artifact_sha256"] += len(per_source.pop(uri))
    per_teacher = Counter(str(r.teacher_id) for v in per_source.values() for r in v)
    rights: Counter[str] = Counter()
    for uri in per_source:
        rights.update(rights_by_source[uri])
    accepted = sum(len(v) for v in per_source.values())
    return {
        "_scope": (collection, tenant_id, corpus_id),
        "total_points": total,
        "accepted": accepted,
        "refused": sum(reasons.values()),
        "refusal_reasons": dict(reasons),
        "refused_only_by_this_reason": dict(only_blocker),
        "refused_sample_ids": dict(samples),
        "sources": len(per_source),
        "accepted_spans_per_teacher": dict(per_teacher),
        # Reported, never decided: rights stay a human gate per release.
        "accepted_by_stored_domain_rights_status": dict(rights),
        "human_approvals_required_after_apply": HUMAN_APPROVALS_REQUIRED,
        "_records_by_source": per_source,
    }


def apply_registration(
    report: dict[str, Any], collection: str, tenant_id: str, corpus_id: str, store: Any
) -> int:
    """Register one pending release per source. Only reachable with the confirm env var."""
    if os.environ.get("REGISTER_EVIDENCE_CONFIRM") != collection:
        raise SystemExit(
            f"refusing --apply: set REGISTER_EVIDENCE_CONFIRM={collection} "
            "(and take a Qdrant + Supabase snapshot first)"
        )
    if report.get("_scope") != _registration_scope(collection, tenant_id, corpus_id):
        raise SystemExit("refusing --apply: collection, tenant, or corpus differs from the plan")
    by_source: dict[str, list[CanonicalEvidenceRecord]] = report["_records_by_source"]
    if not by_source:
        raise SystemExit("refusing --apply: empty build (no accepted spans)")
    _, tenant_id, corpus_id = report["_scope"]
    pending = []
    for spans in by_source.values():
        if not spans or len(spans) > _MAX_TIMED_SPANS:
            raise SystemExit("refusing --apply: invalid timed-source span count")
        validated = []
        for span in spans:
            timed, reason = _with_timed_cues(span, span.provenance.get("caption_cues"))
            if reason or timed is None:
                raise SystemExit("refusing --apply: missing or invalid source-backed caption cues")
            validated.append(timed)
        pending.append((source_checksum(validated), validated))
    for checksum, spans in pending:
        store.register_source(
            corpus_id=corpus_id,
            source_identity=spans[0].source_id,
            tenant_id=tenant_id,
            source_checksum=checksum,
            spans=spans,
            assign_timed_release_version=True,
        )
    return len(by_source)


def main(argv: list[str] | None = None) -> int:
    from app.config import settings

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--collection", default=settings.first_person_context_collection)
    ap.add_argument("--qdrant-url", default="http://localhost:6333")
    ap.add_argument("--tenant-id", default=settings.default_tenant_id)
    ap.add_argument("--corpus-id", default=settings.default_corpus_id)
    ap.add_argument(
        "--apply", action="store_true", help="WRITES to Supabase; needs REGISTER_EVIDENCE_CONFIRM"
    )
    ap.add_argument(
        "--assume-undeclared-language-english",
        action="store_true",
        help="record language 'en' for spans whose language is None (SourceSpan: undeclared = English corpus)",
    )
    ap.add_argument("--dry-run", action="store_true", help="default; reads Qdrant only")
    args = ap.parse_args(argv)
    try:
        args.collection, args.tenant_id, args.corpus_id = _registration_scope(
            args.collection, args.tenant_id, args.corpus_id
        )
    except ValueError as exc:
        ap.error(str(exc))

    report = plan(
        scroll_payloads(args.qdrant_url, args.collection),
        collection=args.collection,
        tenant_id=args.tenant_id,
        corpus_id=args.corpus_id,
        assume_undeclared_language_english=args.assume_undeclared_language_english,
    )
    if args.apply:
        print("SNAPSHOT REQUIRED: take a Qdrant + Supabase snapshot before apply.", file=sys.stderr)
        from app import telemetry_db

        client = telemetry_db._get_client()
        if client is None:
            raise SystemExit("no Supabase client")
        n = apply_registration(
            report, args.collection, args.tenant_id, args.corpus_id, EvidenceGovernanceStore(client)
        )
        print(f"registered {n} pending releases")
        return 0

    out_dir = (
        Path.home()
        / "mukthiguru_attribution_data"
        / f"governed_registration_dryrun_{date.today().isoformat()}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    public = {k: v for k, v in report.items() if not k.startswith("_")}
    public.update(
        collection=args.collection,
        mode="dry-run",
        tenant_id=args.tenant_id,
        corpus_id=args.corpus_id,
    )
    (out_dir / "report.json").write_text(json.dumps(public, indent=2, sort_keys=True))
    print(json.dumps({k: v for k, v in public.items() if k != "refused_sample_ids"}, indent=2))
    print(f"report: {out_dir / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())  # no args = dry-run against the local Qdrant
