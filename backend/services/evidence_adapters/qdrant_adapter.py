"""Qdrant adapter normalizing vector/hybrid search results into EvidenceCandidate."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from qdrant_client.http.models import (
    Condition,
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    MatchAny,
    MatchValue,
    Prefetch,
    SparseVector,
)

from domain.evidence_contract import EvidenceCandidate, content_sha256, make_source_id
from services.evidence_adapters.qdrant_projection import (
    GOVERNED_QDRANT_PREFIX,
    _collection_dense_dimension,
)
from services.first_person_rights import source_is_authoritatively_licensed
from services.source_dates import date_provenance

logger = logging.getLogger(__name__)


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


class QdrantEvidenceAdapter:
    """Queries Qdrant collections and emits rights-gated EvidenceCandidate objects."""

    def __init__(
        self,
        client: Any,
        collection_name: str,
        *,
        tenant_id: str | None = None,
        corpus_id: str | None = None,
        expected_embedding_model: str | None = None,
        expected_embedding_dimension: int | None = None,
    ) -> None:
        self._client = client
        self._collection = collection_name
        self._governed = collection_name.startswith(GOVERNED_QDRANT_PREFIX)
        tenant = (tenant_id or "").strip()
        corpus = (corpus_id or "").strip()
        if self._governed and not (tenant and corpus):
            raise ValueError("Governed evidence discovery requires an explicit tenant and corpus")
        self._scope = {"tenant_id": tenant, "corpus_id": corpus} if self._governed else {}
        self._expected_embedding_model = (
            expected_embedding_model.strip()
            if expected_embedding_model and expected_embedding_model.strip()
            else None
        )
        collection_dim = (
            _collection_dense_dimension(client, collection_name)
            if self._governed and client is not None
            else None
        )
        if (
            expected_embedding_dimension is not None
            and collection_dim is not None
            and collection_dim != expected_embedding_dimension
        ):
            raise ValueError(
                f"Collection {collection_name} dimension {collection_dim} does not match "
                f"expected_embedding_dimension {expected_embedding_dimension}"
            )
        self._expected_embedding_dimension = (
            expected_embedding_dimension
            if expected_embedding_dimension is not None
            else collection_dim
        )
        self._last_retrieval_mode: str = "unqueried"

    @property
    def last_retrieval_mode(self) -> str:
        """Report whether last search executed hybrid RRF or dense-only retrieval."""
        return self._last_retrieval_mode

    def _scope_conditions(self) -> list[Condition]:
        return [
            FieldCondition(key=key, match=MatchValue(value=value))
            for key, value in self._scope.items()
        ]

    def search(
        self,
        *,
        query_dense: list[float],
        query_sparse: dict[str, Any] | None = None,
        teacher_id: str | None = None,
        teacher_ids: list[str] | None = None,
        source_types: list[str] | None = None,
        limit: int = 20,
        require_licensed: bool = True,
        require_speaker_verified: bool = False,
        raise_on_error: bool = False,
    ) -> list[EvidenceCandidate]:
        if self._client is None or not query_dense or limit <= 0:
            return []
        if (
            self._expected_embedding_dimension is not None
            and len(query_dense) != self._expected_embedding_dimension
        ):
            raise ValueError(
                f"Query vector dimension {len(query_dense)} does not match collection profile "
                f"dimension {self._expected_embedding_dimension}"
            )

        must_conditions = self._scope_conditions()
        if require_licensed or self._governed:
            must_conditions.append(
                FieldCondition(key="domain_rights_status", match=MatchValue(value="licensed"))
            )
        if self._governed and self._expected_embedding_model:
            must_conditions.append(
                FieldCondition(
                    key="embedding_model", match=MatchValue(value=self._expected_embedding_model)
                )
            )
        if require_speaker_verified:
            must_conditions.append(
                FieldCondition(key="speaker_verified", match=MatchValue(value=True))
            )
        if teacher_ids is not None:
            clean_teachers = [
                t.strip().lower()
                for t in teacher_ids
                if isinstance(t, str) and t.strip() and t.strip().lower() not in {"both", "all"}
            ]
            if not clean_teachers:
                raise ValueError("teacher_ids must contain at least one explicit teacher ID")
            must_conditions.append(
                FieldCondition(key="guru_id", match=MatchAny(any=clean_teachers))
            )
        elif teacher_id is not None:
            tid = teacher_id.strip().lower()
            if tid in {"both", "all"}:
                if self._governed:
                    raise ValueError(
                        "Wildcard teacher_id ('both'/'all') is forbidden on governed collections; "
                        "pass explicit teacher_id or teacher_ids"
                    )
            elif tid:
                must_conditions.append(FieldCondition(key="guru_id", match=MatchValue(value=tid)))
        if source_types:
            must_conditions.append(
                FieldCondition(key="source_type", match=MatchAny(any=source_types))
            )

        qfilter = Filter(must=must_conditions) if must_conditions else None
        hits = self._execute_query(
            query_dense=query_dense,
            query_sparse=query_sparse,
            qfilter=qfilter,
            limit=limit,
            raise_on_error=raise_on_error,
        )
        return self._normalize_hits(hits, require_licensed=require_licensed)

    def fetch_by_ids(
        self, ids: list[str], *, require_licensed: bool = True
    ) -> dict[str, EvidenceCandidate]:
        """Read-only lookup of stored spans; returns {requested-or-stored id: candidate}."""
        wanted = [i for i in dict.fromkeys(ids) if i]
        if self._client is None or not wanted:
            return {}
        hits: list[Any] = []
        for key in ("source_span_id", "evidence_id"):
            points, _ = self._client.scroll(
                collection_name=self._collection,
                scroll_filter=Filter(
                    must=[
                        *self._scope_conditions(),
                        FieldCondition(key=key, match=MatchAny(any=wanted)),
                    ]
                ),
                limit=len(wanted) * 2,
                with_payload=True,
            )
            hits.extend(points)
        uuid_ids = [i for i in wanted if _is_uuid(i)]
        if uuid_ids and not self._governed:
            hits.extend(
                self._client.retrieve(
                    collection_name=self._collection, ids=uuid_ids, with_payload=True
                )
            )
        by_id: dict[str, EvidenceCandidate] = {}
        for h in hits:
            for ev in self._normalize_hits([h], require_licensed=require_licensed):
                by_id.setdefault(ev.evidence_id, ev)
                by_id.setdefault(str(getattr(h, "id", "")), ev)
        return by_id

    def _execute_query(
        self,
        *,
        query_dense: list[float],
        query_sparse: dict[str, Any] | None,
        qfilter: Filter | None,
        limit: int,
        raise_on_error: bool = False,
    ) -> list[Any]:
        try:
            if query_sparse and query_sparse.get("indices") and query_sparse.get("values"):
                sv = SparseVector(
                    indices=[int(i) for i in query_sparse["indices"]],
                    values=[float(v) for v in query_sparse["values"]],
                )
                res = self._client.query_points(
                    collection_name=self._collection,
                    prefetch=[
                        Prefetch(
                            query=query_dense,
                            using="passage_dense",
                            filter=qfilter,
                            limit=limit * 2,
                        ),
                        Prefetch(query=sv, using="passage_sparse", filter=qfilter, limit=limit * 2),
                    ],
                    query=FusionQuery(fusion=Fusion.RRF),
                    limit=limit,
                    with_payload=True,
                )
                self._last_retrieval_mode = "hybrid_rrf"
                return list(getattr(res, "points", None) or [])
        except Exception as exc:
            logger.warning(
                "[QdrantEvidenceAdapter] hybrid RRF query failed, falling back to dense-only mode: %s",
                exc,
            )
        first_exc: Exception | None = None
        last_exc: Exception | None = None

        for vector_name in ("passage_dense", "dense", None):
            try:
                kwargs: dict[str, Any] = {
                    "collection_name": self._collection,
                    "query": query_dense,
                    "query_filter": qfilter,
                    "limit": limit,
                    "with_payload": True,
                }
                if vector_name is not None:
                    kwargs["using"] = vector_name
                res = self._client.query_points(**kwargs)
                self._last_retrieval_mode = "dense_only"
                return list(getattr(res, "points", None) or [])
            except Exception as exc:
                first_exc = first_exc or exc
                last_exc = exc
                continue
        if raise_on_error and last_exc is not None:
            logger.warning("[QdrantEvidenceAdapter] all query variants failed: %s", first_exc)
            raise first_exc if first_exc is last_exc else last_exc from first_exc
        return []

    def _normalize_hits(
        self, hits: list[Any], *, require_licensed: bool
    ) -> list[EvidenceCandidate]:
        out: list[EvidenceCandidate] = []
        for h in hits:
            pl = dict(getattr(h, "payload", None) or {})
            text = str(pl.get("verbatim_text") or pl.get("text") or "")
            if not self._governed:
                text = text.strip()
            if not text.strip() or any(pl.get(key) != value for key, value in self._scope.items()):
                continue
            source_url = str(pl.get("source_url") or "")
            video_id = str(pl.get("video_id") or "")
            source_type = str(pl.get("source_type") or ("video" if video_id else "document"))
            rights_status = str(pl.get("domain_rights_status") or "unverified")
            source_id = str(pl.get("source_id") or pl.get("source_asset_id") or "") or (
                make_source_id(source_url)
                if source_url
                else make_source_id(video_id or str(getattr(h, "id", "")))
            )

            if self._governed and rights_status != "licensed":
                continue
            if (
                require_licensed
                and not self._governed
                and not source_is_authoritatively_licensed(
                    source_url=source_url,
                    video_id=video_id,
                    domain_rights_status=rights_status,
                    source_type=source_type,
                    source_id=source_id,
                )
            ):
                continue

            evidence_id = str(
                pl.get("evidence_id") or pl.get("source_span_id") or getattr(h, "id", "")
            )
            start_ms = (
                pl.get("start_ms") if pl.get("start_ms") is not None else pl.get("audio_start_ms")
            )
            end_ms = pl.get("end_ms") if pl.get("end_ms") is not None else pl.get("audio_end_ms")
            teacher_id = pl.get("guru_id") or pl.get("teacher_id")
            speaker_verified = pl.get("speaker_verified") is True
            page_num = pl.get("page_number")
            if page_num is None and isinstance(pl.get("page_range"), str):
                head = pl["page_range"].split("-", 1)[0].strip()
                if head.isdigit():
                    page_num = int(head)

            out.append(
                EvidenceCandidate(
                    evidence_id=evidence_id,
                    source_id=source_id,
                    source_type=source_type,
                    source_title=str(pl.get("title") or pl.get("source_title") or ""),
                    source_url=source_url
                    or (f"https://www.youtube.com/watch?v={video_id}" if video_id else ""),
                    teacher_id=str(teacher_id) if teacher_id else None,
                    speaker_label=str(pl.get("speaker") or pl.get("speaker_id") or "") or None,
                    speaker_verified=speaker_verified,
                    text=text,
                    start_time=(float(start_ms) / 1000.0)
                    if isinstance(start_ms, (int, float))
                    else None,
                    end_time=(float(end_ms) / 1000.0) if isinstance(end_ms, (int, float)) else None,
                    page_number=int(page_num) if isinstance(page_num, int) else None,
                    chapter=str(pl.get("chapter") or pl.get("title") or "") or None,
                    language=str(pl.get("language") or "en"),
                    retrieval_source="qdrant",
                    retrieval_score=float(getattr(h, "score", 0.0) or 0.0),
                    source_version=str(
                        pl.get("source_release_version") or pl.get("source_version") or "1"
                    ),
                    verification_status="automated_candidate" if speaker_verified else "unverified",
                    rights_status=rights_status,
                    content_hash=str(
                        pl.get("source_text_hash")
                        or pl.get("content_checksum")
                        or content_sha256(text)
                    ),
                    surrounding_context=str(pl.get("parent_text") or "") or None,
                    concepts=[
                        str(x)
                        for x in (pl.get("topic_ids") or []) + (pl.get("entity_ids") or [])
                        if x
                    ],
                    provenance={
                        "collection": self._collection,
                        "release_checksum": pl.get("source_release_checksum"),
                        "point_id": str(getattr(h, "id", "")),
                        "parent_unit_id": pl.get("parent_unit_id") or pl.get("parent_id"),
                        "corpus_version": pl.get("corpus_version"),
                        "chunker_version": pl.get("chunker_version"),
                        # ED-12: source-provided date only; omitted when absent/unparseable.
                        **date_provenance(pl),
                    },
                )
            )
        return out
