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
REMOVE p.start_char, p.end_char
REMOVE p:TUTeachingUnit
"""

_READ_PROJECTION_STATE = """
MATCH (p:GovernedEvidenceProjection {projection_key: $projection_key})
RETURN p.delivery_id AS delivery_id, p.release_status AS release_status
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
            invalid_coordinates = session.execute_write(
                self._reconcile, projection_key, delivery["id"], snapshot
            )
        if invalid_coordinates:
            # The graph transaction has committed the withholding before the outbox is
            # told to retry. Raising inside the transaction would restore stale edges.
            raise ValueError("Invalid canonical character coordinates or withheld projection")

    @staticmethod
    def _reconcile(
        tx: Any, projection_key: str, delivery_id: int, snapshot: dict[str, Any]
    ) -> bool:
        candidate = snapshot["candidate"]
        concepts = snapshot["concepts"]
        provenance = candidate.get("provenance") if isinstance(candidate, dict) else None
        start = provenance.get("start_char") if isinstance(provenance, dict) else None
        end = provenance.get("end_char") if isinstance(provenance, dict) else None
        invalid_coordinates = (
            candidate is not None
            and bool(concepts)
            and (
                (start is None) != (end is None)
                or (
                    start is not None
                    and (
                        type(start) is not int
                        or type(end) is not int
                        or start < 0
                        or end <= start
                        or not isinstance(candidate.get("text"), str)
                        or end - start != len(candidate["text"])
                    )
                )
            )
        )
        changed = tx.run(
            _CLAIM_PROJECTION, projection_key=projection_key, delivery_id=delivery_id
        ).single()
        if not changed:
            # Known sharp edge: if the worker crashes after this transaction committed a
            # withheld projection (malformed coordinates) but before the outbox recorded the
            # failure, the retry carries the SAME ID and a now-valid snapshot. It is refused
            # here on purpose, so it retries to dead letter. Recovery is the audited supersede
            # path with a newer delivery (docs/runbooks/evidence-delivery-supersede.md).
            # A failed delivery can be retried with a fresh snapshot and the same ID.
            # Do not acknowledge a withheld projection or reopen it using an ID that
            # cannot distinguish an old lease from its replacement.
            if candidate is not None and concepts and not invalid_coordinates:
                current = tx.run(_READ_PROJECTION_STATE, projection_key=projection_key).single()
                if (
                    current
                    and current["delivery_id"] == delivery_id
                    and current["release_status"] is None
                ):
                    return True
            return invalid_coordinates

        tx.run(_DROP_REVIEWED_ASSOCIATIONS, projection_key=projection_key).consume()
        if candidate is None or not concepts or invalid_coordinates:
            tx.run(_WITHHOLD_PROJECTION, projection_key=projection_key).consume()
            return invalid_coordinates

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
        # Null properties remove coordinates left by an older delivery.
        source.update(start_char=start, end_char=end)
        tx.run(
            _PROJECT_REVIEWED_ASSOCIATIONS,
            projection_key=projection_key,
            source=source,
            evidence_id=snapshot["evidence_id"],
            teacher_id=candidate["teacher_id"],
            concepts=concepts,
        ).consume()
        return False
