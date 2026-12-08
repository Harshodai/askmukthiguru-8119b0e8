"""Materialize searchable, reviewed OKF notes independently of the legacy bundle."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from domain.evidence_contract import EvidenceCandidate

_OFFSET_FIELDS = ("start_ms", "end_ms", "word_start", "word_end", "char_start", "char_end")


def _optional_offset(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    ival = int(value)
    return ival if ival >= 0 else None


class GovernedOKFProjection:
    def __init__(
        self,
        client: Any,
        embed: Callable[[str], list[float]],
        *,
        embedding_model: str | None = None,
    ) -> None:
        self._client = client
        self._embed = embed
        if embedding_model and embedding_model.strip():
            self._embedding_model = embedding_model.strip()
        else:
            from app.config import settings

            self._embedding_model = (settings.embedding_model or "").strip() or "unknown"

    def apply(self, delivery: dict[str, Any]) -> None:
        lease = {"p_id": delivery["id"], "p_token": delivery["delivery_token"]}
        snapshot = self._client.rpc("read_evidence_okf_projection", lease).execute().data
        if (
            not isinstance(snapshot, dict)
            or snapshot["evidence_id"] != delivery["evidence_id"]
            or snapshot["release_id"] != delivery["release_id"]
        ):
            raise ValueError("OKF delivery has no current authorized projection snapshot")

        notes = []
        for note in snapshot["notes"]:
            embedding = self._embed(f"{note['title']}\n\n{note['body']}")
            if not embedding or not any(embedding) or not all(map(math.isfinite, embedding)):
                raise ValueError("Invalid embedding for reviewed OKF note")
            note_row: dict[str, Any] = {
                "review_id": note["review_id"],
                "revision_id": note["revision_id"],
                "embedding": embedding,
                "embedding_model": self._embedding_model,
            }
            for key in _OFFSET_FIELDS:
                offset_val = _optional_offset(note.get(key))
                if offset_val is not None:
                    note_row[key] = offset_val
            notes.append(note_row)
        written = (
            self._client.rpc("write_evidence_okf_projection", {**lease, "p_notes": notes})
            .execute()
            .data
        )
        if written is not True:
            raise RuntimeError("OKF review changed or delivery lease expired during projection")


class GovernedOKFEvidenceAdapter:
    """Discover canonical evidence through curated notes without returning note text as evidence."""

    def __init__(
        self,
        client: Any,
        *,
        tenant_id: str,
        corpus_id: str,
        embedding_model: str | None = None,
    ) -> None:
        if not tenant_id or not corpus_id:
            raise ValueError("OKF discovery requires an explicit tenant and corpus")
        self._client = client
        self._tenant_id = tenant_id
        self._corpus_id = corpus_id
        if embedding_model and embedding_model.strip():
            self._embedding_model: str | None = embedding_model.strip()
        else:
            from app.config import settings

            self._embedding_model = (settings.embedding_model or "").strip() or None

    def search(
        self,
        *,
        query_dense: list[float],
        teacher_id: str | None = None,
        limit: int = 5,
        min_similarity: float = 0.40,
        include_unverified: bool = False,
        raise_on_error: bool = False,
    ) -> list[EvidenceCandidate]:
        if not query_dense or limit <= 0:
            return []
        teacher = (teacher_id or "").strip().lower()
        if teacher in {"both", "all"}:
            raise ValueError(
                "Wildcard teacher_id ('both'/'all') is forbidden in governed OKF search"
            )
        try:
            rpc_params: dict[str, Any] = {
                "p_tenant_id": self._tenant_id,
                "p_corpus_id": self._corpus_id,
                "p_vector": query_dense,
                "p_limit": limit,
                "p_floor": min_similarity,
                "p_teacher_id": teacher or None,
                "p_embedding_model": self._embedding_model,
            }
            rows = self._client.rpc("search_evidence_okf_projection", rpc_params).execute().data
            candidates: list[EvidenceCandidate] = []
            for row in rows:
                provenance: dict[str, Any] = {
                    "discovery_only": True,
                    "source_hash": row["source_hash"],
                    "okf_title": row["title"],
                    "review_ref": row["review_ref"],
                    "embedding_model": row.get("embedding_model"),
                }
                for key in _OFFSET_FIELDS:
                    offset_val = _optional_offset(row.get(key))
                    if offset_val is not None:
                        provenance[key] = offset_val
                start_ms = provenance.get("start_ms")
                end_ms = provenance.get("end_ms")
                candidates.append(
                    EvidenceCandidate(
                        evidence_id=row["evidence_id"],
                        source_id=row["source_id"],
                        source_type=row["source_type"],
                        source_version=row["source_version"],
                        teacher_id=row["teacher_id"],
                        text="",
                        start_time=start_ms / 1000.0 if start_ms is not None else None,
                        end_time=end_ms / 1000.0 if end_ms is not None else None,
                        retrieval_source="okf",
                        rights_status="licensed",
                        retrieval_score=row["retrieval_score"],
                        concepts=row["concepts"],
                        provenance=provenance,
                    )
                )
            return candidates
        except Exception:
            if raise_on_error:
                raise
            return []
