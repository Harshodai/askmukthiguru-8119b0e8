"""Reconcile reviewed canonical concept associations into the discovery graph."""

from __future__ import annotations

import hashlib
import json
from typing import Any

# Run once on the intended projection target through the approved schema change process.
PROJECTION_CONSTRAINT = (
    "CREATE CONSTRAINT ON (p:GovernedEvidenceProjection) ASSERT p.projection_key IS UNIQUE"
)

_CLAIM_PROJECTION = """
MERGE (p:GovernedEvidenceProjection {projection_key: $projection_key})
WITH p
WHERE p.delivery_id IS NULL OR p.delivery_id < $delivery_id
SET p.delivery_id = $delivery_id
RETURN p.delivery_id
"""

_DROP_REVIEWED_ASSOCIATIONS = """
MATCH (c:GovernedEvidenceConcept {projection_key: $projection_key})
DETACH DELETE c
"""

_WITHHOLD_PROJECTION = """
MATCH (p:GovernedEvidenceProjection {projection_key: $projection_key})
SET p.release_status = null
REMOVE p:TUTeachingUnit
"""

_PROJECT_REVIEWED_ASSOCIATIONS = """
MATCH (p:GovernedEvidenceProjection {projection_key: $projection_key})
SET p:TUTeachingUnit, p += $source, p.evidence_id = $evidence_id, p.guru_id = $teacher_id
WITH p
UNWIND $concepts AS binding
CREATE (c:Concept:GovernedEvidenceConcept {projection_key: $projection_key})
SET c += $source, c.entity_id = binding.concept_id, c.name = binding.name
CREATE (c)-[r:TU_HAS_CONCEPT]->(p)
SET r += $source, r.provenance_kind = 'canonical_concept_review',
    r.review_ref = binding.review_ref, r.reviewed_by = binding.reviewer_id,
    r.reviewed_at = binding.reviewed_at
"""


class GovernedMemgraphProjection:
    """Process a leased Memgraph delivery using the current canonical review snapshot."""

    def __init__(self, client: Any, driver: Any) -> None:
        self._client = client
        self._driver = driver

    def verify_target(self) -> None:
        with self._driver.session() as session:
            constraints = [list(record.values()) for record in session.run("SHOW CONSTRAINT INFO")]
        if not any(
            len(row) >= 3
            and row[0] == "unique"
            and row[1] == "GovernedEvidenceProjection"
            and "projection_key" in row[2]
            for row in constraints
        ):
            raise RuntimeError("The governed Memgraph projection uniqueness constraint is required")

    def apply(self, delivery: dict[str, Any]) -> None:
        snapshot = (
            self._client.rpc(
                "read_evidence_graph_projection",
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
            raise ValueError("Memgraph delivery has no current authorized projection snapshot")

        projection_key = hashlib.sha256(
            json.dumps(
                [snapshot["tenant_id"], snapshot["evidence_id"], snapshot["release_id"]]
            ).encode("utf-8")
        ).hexdigest()
        with self._driver.session() as session:
            session.execute_write(self._reconcile, projection_key, delivery["id"], snapshot)

    @staticmethod
    def _reconcile(
        tx: Any, projection_key: str, delivery_id: int, snapshot: dict[str, Any]
    ) -> None:
        changed = tx.run(
            _CLAIM_PROJECTION, projection_key=projection_key, delivery_id=delivery_id
        ).single()
        if not changed:
            return

        tx.run(_DROP_REVIEWED_ASSOCIATIONS, projection_key=projection_key).consume()
        candidate = snapshot["candidate"]
        concepts = snapshot["concepts"]
        if candidate is None or not concepts:
            tx.run(_WITHHOLD_PROJECTION, projection_key=projection_key).consume()
            return

        provenance = candidate.get("provenance") if isinstance(candidate, dict) else None
        raw_corpus_id = snapshot.get("corpus_id") or (
            provenance.get("corpus_id") if isinstance(provenance, dict) else None
        )
        if not isinstance(raw_corpus_id, str) or not raw_corpus_id.strip():
            raise ValueError("Memgraph projection snapshot is missing corpus_id")

        source = {
            "tenant_id": snapshot["tenant_id"],
            "corpus_id": raw_corpus_id.strip(),
            "release_id": snapshot["release_id"],
            "source_id": candidate["source_id"],
            "source_version": candidate["source_version"],
            "source_hash": candidate["provenance"]["release_checksum"],
            "rights_status": candidate["rights_status"],
            "review_status": "approved",
            "release_status": "active",
        }
        tx.run(
            _PROJECT_REVIEWED_ASSOCIATIONS,
            projection_key=projection_key,
            source=source,
            evidence_id=snapshot["evidence_id"],
            teacher_id=candidate["teacher_id"],
            concepts=concepts,
        ).consume()
