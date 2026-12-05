"""Postgres-backed canonical evidence reads and transactional source registration."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Iterable
from typing import Any

from domain.evidence_contract import CanonicalEvidenceRecord, EvidenceCandidate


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
    ) -> str:
        """Create or replay an immutable pending release. Rights and review are separate decisions."""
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
                    "original_text",
                    "start_time_ms",
                    "end_time_ms",
                    "page_number",
                    "chapter",
                    "language",
                    "source_version",
                    "transcript_version",
                    "segment_version",
                    "chunker_version",
                },
            )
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
            if "tags" in span.provenance:
                row["tags"] = span.provenance["tags"]
            if "caption_cues" in span.provenance:
                row["caption_cues"] = span.provenance["caption_cues"]
            row["content_hash"] = hashlib.sha256(span.original_text.encode("utf-8")).hexdigest()
            rows.append(row)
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

    def resolve(
        self, evidence_ids: list[str], *, corpus_id: str, tenant_id: str
    ) -> dict[str, EvidenceCandidate]:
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
    evidence_ids: Iterable[str], *, corpus_id: str | None = None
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

    def read() -> dict[str, EvidenceCandidate]:
        from app.config import settings
        from app.telemetry_db import _get_client
        from services.tenant_context import TenantContext

        client = _get_client()
        if client is None:
            raise EvidenceGovernanceUnavailable("Canonical evidence store is unavailable")
        return EvidenceGovernanceStore(client).resolve(
            ids, corpus_id=corpus_id or settings.default_corpus_id, tenant_id=TenantContext.get()
        )

    try:
        return await asyncio.to_thread(read)
    except EvidenceGovernanceUnavailable:
        raise
    except Exception as exc:
        raise EvidenceGovernanceUnavailable("Canonical evidence lookup failed") from exc
