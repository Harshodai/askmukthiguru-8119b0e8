"""Postgres-backed canonical evidence reads and transactional source registration."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import parse_qs, urlsplit

from domain.evidence_contract import CanonicalEvidenceRecord, EvidenceCandidate
from domain.first_person_context import SourceSpan, clip_text_hash
from domain.speaker_provenance import (
    speaker_write_violations,
    teacher_code,
)
from services.tenant_context import TenantScopeError, resolve_corpus_scope


class EvidenceGovernanceUnavailable(RuntimeError):
    """A current canonical decision could not be read."""


_MAX_CANONICAL_DOCUMENT_CHARS = 2_000_000  # Matches register_evidence_document's source limit.


class EvidenceGovernanceStore:
    def __init__(self, client: Any) -> None:
        self.client = client

    def register_source(
        self,
        *,
        corpus_id: str,
        source_identity: str,
        tenant_id: str,
        source_checksum: str,
        spans: list[CanonicalEvidenceRecord],
        assign_timed_release_version: bool = False,
        pdf_source: dict[str, Any] | None = None,
    ) -> str:
        """Create or replay an immutable pending release. Rights and review are separate decisions."""
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise TenantScopeError("Source registration requires an explicit tenant_id")
        if not isinstance(corpus_id, str) or not corpus_id.strip():
            raise TenantScopeError("Source registration requires an explicit corpus_id")
        if not spans:
            raise ValueError("A source registration requires at least one span")
        first = spans[0]
        rows = []
        for span in spans:
            row = span.model_dump(
                mode="json",
                include={
                    "evidence_id",
                    "source_id",
                    "source_type",
                    "source_title",
                    "canonical_uri",
                    # Why: register_evidence_spans (M4) writes canonical_evidence.teacher_id from
                    # span->>'teacher_id'. Dropping it here left plain (non-first-person) spans
                    # unattributed, which silently disabled the speaker-review teacher binding
                    # trigger (a review for the wrong guru inserted without error).
                    "teacher_id",
                    "original_text",
                    "start_time_ms",
                    "end_time_ms",
                    "page_number",
                    "pdf_page_locator",
                    "chapter",
                    "language",
                    "source_version",
                    "transcript_version",
                    "segment_version",
                    "chunker_version",
                },
            )
            if row.get("pdf_page_locator") is None:
                row.pop("pdf_page_locator", None)
            # Character positions have no dedicated canonical_evidence columns;
            # register_evidence_spans stores the serialized span as provenance.
            # Preserve only this explicitly supported source-coordinate pair,
            # and derive the locator from it rather than trusting caller text.
            char_start = span.provenance.get("start_char")
            char_end = span.provenance.get("end_char")
            if (char_start is None) != (char_end is None):
                raise ValueError("Character source coordinates must be provided as a pair")
            if char_start is not None:
                if type(char_start) is not int or type(char_end) is not int:
                    raise ValueError("Character source coordinates must be integers")
                if (
                    char_start < 0
                    or char_end <= char_start
                    or char_end > _MAX_CANONICAL_DOCUMENT_CHARS
                    or char_end - char_start != len(span.original_text)
                ):
                    raise ValueError("Character source coordinates are outside the span bounds")
                row["start_char"] = char_start
                row["end_char"] = char_end
                row["locator"] = f"chars:{char_start}-{char_end}"
            elif span.start_time_ms is not None or span.end_time_ms is not None:
                start_ms, end_ms = span.start_time_ms, span.end_time_ms
                if (
                    type(start_ms) is not int
                    or type(end_ms) is not int
                    or start_ms < 0
                    or end_ms <= start_ms
                ):
                    raise ValueError("Timed source coordinates must be a valid pair")
                row["locator"] = f"t:{start_ms}-{end_ms}"
            elif span.page_number is not None:
                if type(span.page_number) is not int or span.page_number < 1:
                    raise ValueError("Page source coordinate must be a positive integer")
                row["locator"] = f"p:{span.page_number}"
            if span.pdf_page_locator is not None:
                locator = span.pdf_page_locator
                if (
                    span.source_type.value != "document"
                    or span.page_number is None
                    or locator.page_number != span.page_number
                    or locator.text_sha256
                    != hashlib.sha256(span.original_text.encode("utf-8")).hexdigest()
                    or locator.extraction.source_sha256 != source_checksum
                ):
                    raise ValueError(
                        "PDF page locator must match the registered document, page text, and source checksum"
                    )
                row["pdf_page_locator"] = locator.model_dump(mode="json")
            if "tags" in span.provenance:
                row["tags"] = span.provenance["tags"]
            if "caption_cues" in span.provenance:
                row["caption_cues"] = span.provenance["caption_cues"]
            if "first_person_span" in span.provenance:
                fp_span = span.provenance["first_person_span"]
                if not isinstance(fp_span, dict):
                    raise ValueError("first_person_span provenance must be an object")
                try:
                    fp = SourceSpan.model_validate(fp_span)
                except Exception as exc:
                    raise ValueError("first_person_span provenance is invalid") from exc

                parsed = urlsplit(span.canonical_uri)
                video_ids = parse_qs(parsed.query).get("v", [])
                if (
                    span.source_type.value != "video"
                    or not span.teacher_id
                    or span.start_time_ms is None
                    or span.end_time_ms is None
                    or not span.content_hash
                    or span.content_hash
                    != hashlib.sha256(span.original_text.encode("utf-8")).hexdigest()
                    or len(video_ids) != 1
                    or parsed.scheme != "https"
                    or parsed.hostname not in {"youtube.com", "www.youtube.com"}
                    or parsed.path != "/watch"
                    or fp.evidence_id != span.evidence_id
                    or fp.source_version != span.source_version
                    or fp.video_id != video_ids[0]
                    or fp.source_url != span.canonical_uri
                    or fp.verbatim_text != span.original_text
                    or fp.source_text_hash != clip_text_hash(span.original_text)
                    or fp.start_ms != span.start_time_ms
                    or fp.end_ms != span.end_time_ms
                    or fp.guru_id != span.teacher_id
                    or fp.language != span.language
                    or fp.chunker_version != span.chunker_version
                    or span.chunker_version == "unknown_legacy"
                    or not re.fullmatch(
                        r"(?:boundary_v1:.+|recursive_v1:.+|adaptive_v1|semantic_v1)",
                        span.chunker_version,
                    )
                    or not isinstance(fp.source_artifact_sha256, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", fp.source_artifact_sha256)
                    or fp.source_artifact_sha256 != span.provenance.get("source_artifact_sha256")
                ):
                    raise ValueError(
                        "first_person_span provenance does not match canonical evidence fields"
                    )
                self._validate_first_person_speaker_provenance(span.teacher_id, fp)
                # Preserve only after the typed span agrees with every canonical
                # identity/source field. Approval still comes from active resolution.
                row["first_person_span"] = fp.model_dump(mode="json")
                # register_evidence_spans stores the full serialized row as provenance;
                # keep the canonical teacher available to the shared INSERT guard.
                row["teacher_id"] = span.teacher_id
                row["source_artifact_sha256"] = fp.source_artifact_sha256
            row["content_hash"] = hashlib.sha256(span.original_text.encode("utf-8")).hexdigest()
            rows.append(row)
        if pdf_source is not None:
            # Uploaded-PDF path: one RPC registers the byte location, release, spans and outbox
            # events in a single transaction and is idempotent on (tenant, source sha256).
            return (
                self.client.rpc(
                    "register_pdf_source",
                    {
                        "p_corpus_id": corpus_id,
                        "p_tenant_id": tenant_id,
                        "p_source_sha256": source_checksum,
                        "p_byte_size": pdf_source["byte_size"],
                        "p_storage_key": pdf_source["storage_key"],
                        "p_spans": rows,
                        # why: the uploader-side generation fence (see 20261207120000 migration);
                        # omitted only by legacy callers, which a fence row then refuses.
                        **(
                            {"p_upload_lease": pdf_source["upload_lease"]}
                            if "upload_lease" in pdf_source
                            else {}
                        ),
                    },
                )
                .execute()
                .data
            )
        return (
            self.client.rpc(
                "register_evidence_timed_source"
                if assign_timed_release_version
                else "register_evidence_source",
                {
                    "p_corpus_id": corpus_id,
                    "p_tenant_id": tenant_id,
                    "p_source_url": first.canonical_uri,
                    "p_source_identity": source_identity,
                    "p_checksum": source_checksum,
                    "p_spans": rows,
                },
            )
            .execute()
            .data
        )

    @staticmethod
    def _validate_first_person_speaker_provenance(teacher_id: str | None, span: SourceSpan) -> None:
        canonical_teacher = teacher_code(teacher_id)
        nested_teacher = teacher_code(span.guru_id)
        if canonical_teacher is None or nested_teacher != canonical_teacher:
            raise ValueError(
                "first_person_span provenance teacher does not match canonical teacher"
            )

        nested_speaker = teacher_code(span.speaker_id)
        if nested_speaker is not None and nested_speaker != canonical_teacher:
            raise ValueError("first_person_span provenance speaker contradicts canonical teacher")

        if span.speaker_verified:
            violations = speaker_write_violations(span.model_dump(mode="python"))
            if violations:
                raise ValueError(
                    "first_person_span speaker verification provenance is incomplete: "
                    + ", ".join(violations)
                )

    def resolve(
        self, evidence_ids: list[str], *, corpus_id: str, tenant_id: str
    ) -> dict[str, EvidenceCandidate]:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise TenantScopeError("Canonical evidence resolution requires an explicit tenant_id")
        if not isinstance(corpus_id, str) or not corpus_id.strip():
            raise TenantScopeError("Canonical evidence resolution requires an explicit corpus_id")
        response = self.client.rpc(
            "resolve_active_evidence",
            {"p_ids": evidence_ids, "p_corpus_id": corpus_id, "p_tenant_id": tenant_id},
        ).execute()
        if not isinstance(response.data, list):
            raise EvidenceGovernanceUnavailable("Malformed canonical evidence response")
        result = {}
        for row in response.data:
            if not isinstance(row, dict) or type(row.get("speaker_verified")) is not bool:
                raise EvidenceGovernanceUnavailable("Missing canonical speaker decision")
            candidate = EvidenceCandidate.model_validate(row)
            digest = hashlib.sha256(candidate.text.encode("utf-8")).hexdigest()
            if (
                candidate.evidence_id not in evidence_ids
                or candidate.evidence_id in result
                or candidate.rights_status != "licensed"
                or candidate.provenance.get("tenant_id") != tenant_id
                or candidate.provenance.get("corpus_id") != corpus_id
                or candidate.content_hash != digest
            ):
                raise EvidenceGovernanceUnavailable("Invalid canonical evidence response")
            result[candidate.evidence_id] = candidate
        return result

    def dispatch_one(
        self, target: str, handler: Callable[[dict], None], *, lease_seconds: int = 60
    ) -> bool:
        """Apply one delivery. The handler must idempotently apply its stable event ID."""
        rows = (
            self.client.rpc(
                "claim_evidence_delivery", {"p_store": target, "p_lease_seconds": lease_seconds}
            )
            .execute()
            .data
        )
        if not rows:
            return False
        delivery = rows[0]
        receipt = {"p_id": delivery["id"], "p_token": delivery["delivery_token"]}
        try:
            handler(delivery)
        except Exception as exc:
            self.client.rpc(
                "fail_evidence_delivery", {**receipt, "p_error": type(exc).__name__}
            ).execute()
            raise
        if self.client.rpc("complete_evidence_delivery", receipt).execute().data is not True:
            raise EvidenceGovernanceUnavailable("Delivery lease expired before acknowledgment")
        return True

    def requeue(self, delivery_id: int) -> bool:
        return (
            self.client.rpc("requeue_evidence_delivery", {"p_id": delivery_id}).execute().data
            is True
        )

    def supersede(self, dead_id: int, successor_id: int, *, actor: str, reason: str) -> bool:
        """Retire a dead-lettered delivery in favour of a NEWER pending one (audited).

        Why a separate path from requeue(): requeue reuses the same ID, which the graph target's
        strict delivery-ID fence refuses after a withheld projection. The database function
        raises on equal/lower IDs, non-dead-letter rows and mismatched store/source/evidence, so
        errors propagate rather than being swallowed.
        """
        return (
            self.client.rpc(
                "supersede_evidence_delivery",
                {
                    "p_dead_id": dead_id,
                    "p_successor_id": successor_id,
                    "p_actor": actor,
                    "p_reason": reason,
                },
            )
            .execute()
            .data
            is True
        )

    def enqueue_successor(self, dead_id: int) -> list[dict]:
        """Enqueue a fresh upsert for a dead-lettered delivery's evidence; return the new rows.

        Reuses evidence_enqueue (the same SQL the triggers use) so the successor carries the
        current release/evidence identity. It enqueues every store; the caller picks the row
        for the dead letter's store and passes it to supersede().
        """
        dead = (
            self.client.table("corpus_sync_outbox")
            .select("id,status,release_id,evidence_id,target_store")
            .eq("id", dead_id)
            .limit(1)
            .execute()
            .data
        )
        if not dead or dead[0]["status"] != "dead_letter" or not dead[0]["release_id"]:
            raise ValueError("only a dead-lettered governed delivery can have a successor enqueued")
        row = dead[0]
        self.client.rpc(
            "evidence_enqueue",
            {
                "p_release": row["release_id"],
                "p_evidence": row["evidence_id"],
                "p_event": "upsert_evidence",
            },
        ).execute()
        return (
            self.client.table("corpus_sync_outbox")
            .select("id,target_store,status")
            .eq("evidence_id", row["evidence_id"])
            .eq("release_id", row["release_id"])
            .eq("status", "pending")
            .gt("id", dead_id)
            .order("id")
            .execute()
            .data
        )

    def withdraw(self, release_id: str, reason: str) -> None:
        self.client.rpc(
            "withdraw_evidence_release", {"p_release_id": release_id, "p_reason": reason}
        ).execute()

    def get_original(self, evidence_id: str) -> dict | None:
        rows = (
            self.client.table("canonical_evidence")
            .select("*")
            .eq("evidence_id", evidence_id)
            .limit(1)
            .execute()
            .data
        )
        return rows[0] if rows else None

    def get_release(self, release_id: str) -> dict | None:
        rows = (
            self.client.table("source_releases")
            .select("*")
            .eq("id", release_id)
            .limit(1)
            .execute()
            .data
        )
        return rows[0] if rows else None


async def resolve_active_candidates(
    evidence_ids: Iterable[str],
    *,
    corpus_id: str | None = None,
    tenant_id: str | None = None,
    require_explicit_scope: bool = False,
) -> dict[str, EvidenceCandidate]:
    ids: list[str] = []
    for evidence_id in evidence_ids:
        if not isinstance(evidence_id, str) or not 0 < len(evidence_id) <= 256:
            raise EvidenceGovernanceUnavailable("Invalid evidence ID")
        if evidence_id not in ids:
            ids.append(evidence_id)
        if len(ids) > 256:
            raise EvidenceGovernanceUnavailable("Canonical lookup exceeds batch limit")
    if not ids:
        return {}

    eff_tenant, eff_corpus = resolve_corpus_scope(
        tenant_id=tenant_id,
        corpus_id=corpus_id,
        require_explicit=require_explicit_scope,
    )

    def read() -> dict[str, EvidenceCandidate]:
        from app.telemetry_db import _get_client

        client = _get_client()
        if client is None:
            raise EvidenceGovernanceUnavailable("Canonical evidence store is unavailable")
        return EvidenceGovernanceStore(client).resolve(
            ids, corpus_id=eff_corpus, tenant_id=eff_tenant
        )

    try:
        return await asyncio.to_thread(read)
    except (EvidenceGovernanceUnavailable, TenantScopeError):
        raise
    except Exception as exc:
        raise EvidenceGovernanceUnavailable("Canonical evidence lookup failed") from exc
