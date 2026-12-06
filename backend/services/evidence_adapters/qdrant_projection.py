"""Project current canonical passages into a dedicated Qdrant collection."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    KeywordIndexParams,
    KeywordIndexType,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    Range,
    SparseIndexParams,
    SparseVector,
    SparseVectorParams,
    VectorParams,
    WriteOrdering,
)

GOVERNED_QDRANT_PREFIX = "governed_evidence_"

# Why: a missing/unreachable collection is the only expected failure when probing
# its config; naming the Qdrant client's error families (not ``except Exception``)
# keeps the exception ratchet honest and lets real bugs surface.
_QDRANT_PROBE_ERRORS: tuple[type[BaseException], ...] = (
    UnexpectedResponse,
    ResponseHandlingException,
    OSError,
    ValueError,
)


def governed_collection_name() -> str:
    """Single source of truth for the governed Qdrant reader/writer collection (OPEN-ENG-19)."""
    from app.config import settings

    return (getattr(settings, "canonical_evidence_collection", None) or "").strip()


def has_sparse_vector_config(qdrant: Any, collection: str) -> bool:
    """Return True when Qdrant reports a ``passage_sparse`` vector config on ``collection``."""
    try:
        info = qdrant.get_collection(collection)
    except _QDRANT_PROBE_ERRORS:
        return False
    # Why not "config": scripts/guards/config_lint.py treats a variable named
    # config as the settings object, so this Qdrant info attribute is named differently.
    collection_cfg = getattr(info, "config", None)
    params = getattr(collection_cfg, "params", None)
    sparse_cfg = getattr(params, "sparse_vectors", None)
    return isinstance(sparse_cfg, dict) and "passage_sparse" in sparse_cfg


GOVERNED_PAYLOAD_INDEXES: tuple[tuple[str, Any], ...] = (
    ("tenant_id", KeywordIndexParams(type=KeywordIndexType.KEYWORD, is_tenant=True)),
    ("corpus_id", KeywordIndexParams(type=KeywordIndexType.KEYWORD)),
    ("guru_id", KeywordIndexParams(type=KeywordIndexType.KEYWORD)),
    ("source_type", KeywordIndexParams(type=KeywordIndexType.KEYWORD)),
    ("domain_rights_status", KeywordIndexParams(type=KeywordIndexType.KEYWORD)),
    ("speaker_verified", PayloadSchemaType.BOOL),
    ("evidence_id", KeywordIndexParams(type=KeywordIndexType.KEYWORD)),
    ("embedding_model", KeywordIndexParams(type=KeywordIndexType.KEYWORD)),
    ("projection_delivery_id", PayloadSchemaType.INTEGER),
)


def _collection_dense_dimension(qdrant: Any, collection: str) -> int | None:
    """Return configured dense vector size when Qdrant reports an explicit integer dimension."""
    try:
        info = qdrant.get_collection(collection)
    except _QDRANT_PROBE_ERRORS:
        return None
    collection_cfg = getattr(info, "config", None)
    params = getattr(collection_cfg, "params", None)
    vectors = getattr(params, "vectors", None)
    if isinstance(vectors, dict):
        vp = vectors.get("passage_dense") or vectors.get("dense")
        size = getattr(vp, "size", None)
        return size if isinstance(size, int) and not isinstance(size, bool) else None
    size = getattr(vectors, "size", None)
    return size if isinstance(size, int) and not isinstance(size, bool) else None


def ensure_governed_indexes(qdrant: Any, collection: str) -> None:
    """Ensure is_tenant=True on tenant_id and all mandatory governed filter indexes exist."""
    create_index = getattr(qdrant, "create_payload_index", None)
    if not callable(create_index):
        return
    for field_name, schema in GOVERNED_PAYLOAD_INDEXES:
        create_index(
            collection_name=collection,
            field_name=field_name,
            field_schema=schema,
            wait=True,
        )


def create_governed_collection(
    qdrant: Any,
    collection: str,
    *,
    dimension: int,
    distance: Distance = Distance.COSINE,
    enable_sparse: bool = False,
) -> None:
    """Provision a governed Qdrant collection with one embedding profile and mandatory indexes."""
    if not collection.startswith(GOVERNED_QDRANT_PREFIX):
        raise ValueError("Select a dedicated governed evidence collection")
    kwargs: dict[str, Any] = {
        "collection_name": collection,
        "vectors_config": {
            "passage_dense": VectorParams(size=dimension, distance=distance),
        },
    }
    if enable_sparse:
        kwargs["sparse_vectors_config"] = {
            "passage_sparse": SparseVectorParams(index=SparseIndexParams(on_disk=False)),
        }
    qdrant.create_collection(**kwargs)
    ensure_governed_indexes(qdrant, collection)


class GovernedQdrantProjection:
    """Maintain a per-passage update fence, including after a withdrawal."""

    def __init__(
        self,
        canonical_client: Any,
        qdrant: Any,
        collection: str,
        embed: Callable[[str], list[float]],
        *,
        embedding_model: str | None = None,
        embedding_dimension: int | None = None,
        embed_sparse: Callable[[str], dict[str, Any] | None] | None = None,
        ensure_indexes: bool = True,
    ) -> None:
        if not collection.startswith(GOVERNED_QDRANT_PREFIX):
            raise ValueError("Select a dedicated governed evidence collection")
        if any(alias.alias_name == collection for alias in qdrant.get_aliases().aliases):
            raise ValueError("The governed evidence write target must be a physical collection")
        collection_dim = _collection_dense_dimension(qdrant, collection)
        if (
            embedding_dimension is not None
            and collection_dim is not None
            and collection_dim != embedding_dimension
        ):
            raise ValueError(
                f"Collection {collection} vector dimension {collection_dim} does not match "
                f"declared embedding_dimension {embedding_dimension}"
            )
        self._canonical_client = canonical_client
        self._qdrant = qdrant
        self._collection = collection
        self._embed = embed
        self._embed_sparse = embed_sparse
        if embedding_model and embedding_model.strip():
            self._embedding_model = embedding_model.strip()
        else:
            from app.config import settings

            self._embedding_model = (settings.embedding_model or "").strip() or "unknown"
        self._expected_dimension = (
            embedding_dimension if embedding_dimension is not None else collection_dim
        )
        self._has_sparse = self._embed_sparse is not None
        if ensure_indexes:
            ensure_governed_indexes(qdrant, collection)

    @property
    def projection_mode(self) -> str:
        """Report whether this projection writes hybrid (dense+sparse) or dense-only vectors."""
        return "hybrid" if self._has_sparse else "dense_only"

    def apply(self, delivery: dict[str, Any]) -> None:
        snapshot = self._read(delivery)
        sparse_data: dict[str, Any] | None = None
        if snapshot["candidate"]:
            embedded_text = snapshot["candidate"]["text"]
            vector = self._embed(embedded_text)
            if self._embed_sparse is not None:
                sparse_data = self._embed_sparse(embedded_text)
            # A slow embedder can consume the lease or race a new review.
            # Check authority again before spending the result.
            snapshot = self._read(delivery)
            if snapshot["candidate"] and snapshot["candidate"]["text"] != embedded_text:
                raise ValueError("Canonical evidence text changed during embedding")
        else:
            vector = []

        evidence_id = snapshot["evidence_id"]
        scope = {
            "tenant_id": snapshot["tenant_id"],
            "corpus_id": snapshot["corpus_id"],
            "evidence_id": evidence_id,
            "release_id": snapshot["release_id"],
        }
        point_id = str(
            uuid5(NAMESPACE_URL, "governed-evidence:" + json.dumps(scope, sort_keys=True))
        )
        payload: dict[str, Any] = {
            **scope,
            "projection_delivery_id": delivery["id"],
            "embedding_model": self._embedding_model,
        }
        candidate = snapshot["candidate"]
        named_vectors: dict[str, Any] = {}
        if candidate:
            if not vector:
                raise ValueError("Missing governed evidence embedding")
            if self._expected_dimension is not None and len(vector) != self._expected_dimension:
                raise ValueError(
                    f"Embedding dimension {len(vector)} does not match collection profile "
                    f"dimension {self._expected_dimension}"
                )
            named_vectors = {"passage_dense": vector}
            if sparse_data and sparse_data.get("indices") and sparse_data.get("values"):
                named_vectors["passage_sparse"] = SparseVector(
                    indices=[int(i) for i in sparse_data["indices"]],
                    values=[float(v) for v in sparse_data["values"]],
                )
            payload.update(
                embedding_dimension=len(vector),
                retrieval_mode="hybrid" if "passage_sparse" in named_vectors else "dense_only",
                source_id=candidate["source_id"],
                source_type=candidate["source_type"],
                source_title=candidate["source_title"],
                source_url=candidate["source_url"],
                source_release_version=candidate["source_version"],
                source_release_checksum=candidate["provenance"]["release_checksum"],
                source_text_hash=candidate["content_hash"],
                domain_rights_status=candidate["rights_status"],
                speaker_verified=candidate["speaker_verified"],
                guru_id=candidate["teacher_id"],
                verbatim_text=candidate["text"],
                start_ms=round(candidate["start_time"] * 1000)
                if candidate["start_time"] is not None
                else None,
                end_ms=round(candidate["end_time"] * 1000)
                if candidate["end_time"] is not None
                else None,
                page_number=candidate["page_number"],
                chapter=candidate["chapter"],
                language=candidate["language"],
            )
        else:
            payload["domain_rights_status"] = "unverified"

        self._qdrant.upsert(
            collection_name=self._collection,
            points=[PointStruct(id=point_id, vector=named_vectors, payload=payload)],
            wait=True,
            ordering=WriteOrdering.STRONG,
            update_filter=Filter(
                must=[
                    *(
                        FieldCondition(key=key, match=MatchValue(value=value))
                        for key, value in scope.items()
                    ),
                    FieldCondition(key="projection_delivery_id", range=Range(lt=delivery["id"])),
                ]
            ),
        )

    def _read(self, delivery: dict[str, Any]) -> dict[str, Any]:
        snapshot = (
            self._canonical_client.rpc(
                "read_evidence_qdrant_projection",
                {"p_id": delivery["id"], "p_token": delivery["delivery_token"]},
            )
            .execute()
            .data
        )
        if (
            not isinstance(snapshot, dict)
            or snapshot["evidence_id"] != delivery["evidence_id"]
            or snapshot["release_id"] != delivery["release_id"]
        ):
            raise ValueError("Qdrant delivery has no current authorized projection snapshot")
        return snapshot
