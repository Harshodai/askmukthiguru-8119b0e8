"""Project current canonical passages into a dedicated Qdrant collection."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from qdrant_client.models import (
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    Range,
    WriteOrdering,
)

GOVERNED_QDRANT_PREFIX = "governed_evidence_"


class GovernedQdrantProjection:
    """Maintain a per-passage update fence, including after a withdrawal."""

    def __init__(
        self,
        canonical_client: Any,
        qdrant: Any,
        collection: str,
        embed: Callable[[str], list[float]],
    ) -> None:
        if not collection.startswith(GOVERNED_QDRANT_PREFIX):
            raise ValueError("Select a dedicated governed evidence collection")
        if any(alias.alias_name == collection for alias in qdrant.get_aliases().aliases):
            raise ValueError("The governed evidence write target must be a physical collection")
        self._canonical_client = canonical_client
        self._qdrant = qdrant
        self._collection = collection
        self._embed = embed

    def apply(self, delivery: dict[str, Any]) -> None:
        snapshot = self._read(delivery)
        if snapshot["candidate"]:
            embedded_text = snapshot["candidate"]["text"]
            vector = self._embed(embedded_text)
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
        payload = {**scope, "projection_delivery_id": delivery["id"]}
        candidate = snapshot["candidate"]
        named_vectors = {}
        if candidate:
            if not vector:
                raise ValueError("Missing governed evidence embedding")
            named_vectors = {"passage_dense": vector}
            payload.update(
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
