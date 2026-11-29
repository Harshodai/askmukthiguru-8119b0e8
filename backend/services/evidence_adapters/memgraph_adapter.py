"""Expose reviewed graph relationships and canonical discovery pointers."""

from __future__ import annotations

import logging
from typing import Any

from domain.evidence_contract import EvidenceCandidate
from services.guru_registry import neutral_voice_id

logger = logging.getLogger(__name__)

# Legacy projections with missing governance properties are excluded.
_PATH_GOVERNANCE = """
ALL(n IN nodes(path) WHERE
    n.tenant_id = $tenant_id
    AND n.rights_status = 'licensed'
    AND n.review_status = 'approved'
    AND n.release_status = 'active'
    AND trim(n.source_id) <> ''
    AND trim(n.source_version) <> ''
    AND trim(n.source_hash) <> '')
AND ALL(r IN relationships(path) WHERE
    r.tenant_id = $tenant_id
    AND r.rights_status = 'licensed'
    AND r.review_status = 'approved'
    AND r.release_status = 'active'
    AND trim(r.source_id) <> ''
    AND trim(r.source_version) <> ''
    AND trim(r.source_hash) <> ''
    AND trim(r.provenance_kind) <> '')
"""

_RELATIONSHIP_LINEAGE = """
{type: type(r), source_id: r.source_id, source_version: r.source_version,
  source_hash: r.source_hash, provenance_kind: r.provenance_kind, review_ref: r.review_ref}
"""

_POINTER_PROJECTION = f"""
WITH u, seed, path
ORDER BY u.evidence_id, length(path), seed
WITH u, collect({{
    seed: seed,
    nodes: [n IN nodes(path) | {{labels: labels(n), evidence_id: n.evidence_id, name: n.name,
                       source_id: n.source_id, source_version: n.source_version,
                       source_hash: n.source_hash}}],
    relationships: [r IN relationships(path) | {_RELATIONSHIP_LINEAGE}]
}})[..8] AS paths
RETURN u.evidence_id AS evidence_id,
       u.source_id AS source_id,
       u.source_version AS source_version,
       u.source_hash AS source_hash,
       u.guru_id AS guru_id,
       paths
ORDER BY evidence_id, source_id, source_version, source_hash
LIMIT $limit
"""

_POINTER_SCOPE = """
AND trim(u.evidence_id) <> ''
AND ($teacher_id IS NULL OR toLower(u.guru_id) IN [$teacher_id, $neutral_teacher_id])
"""

_CONCEPT_TRAVERSAL_CYPHER = f"""
UNWIND $seeds AS name
MATCH path = (c:Concept)-[:TU_HAS_TOPIC|TU_HAS_CONCEPT|TU_CONTINUES|TU_PRECEDES*1..2]-(u:TUTeachingUnit)
WHERE toLower(c.name) CONTAINS toLower(name)
  AND type(relationships(path)[0]) IN ['TU_HAS_TOPIC', 'TU_HAS_CONCEPT']
  AND (length(path) = 1 OR
       ('TUTeachingUnit' IN labels(nodes(path)[1]) AND
        type(relationships(path)[1]) IN ['TU_CONTINUES', 'TU_PRECEDES']))
  AND {_PATH_GOVERNANCE}
  {_POINTER_SCOPE}
WITH DISTINCT u, c.name AS seed, path
{_POINTER_PROJECTION}
"""

_ADJACENCY_BY_SPAN_CYPHER = f"""
UNWIND $seeds AS evidence_id
MATCH path = (s:TUTeachingUnit {{evidence_id: evidence_id}})
             -[:TU_CONTINUES|TU_PRECEDES|TU_HAS_TOPIC|TU_HAS_CONCEPT*1..2]-(u:TUTeachingUnit)
WHERE u.evidence_id <> evidence_id
  AND {_PATH_GOVERNANCE}
  {_POINTER_SCOPE}
  AND NOT (s)-[:TU_DUPLICATE_OF {{tenant_id: $tenant_id}}]-(u)
WITH DISTINCT u, evidence_id AS seed, path
{_POINTER_PROJECTION}
"""

_CONCEPT_NEIGHBORHOOD_CYPHER = f"""
UNWIND $seeds AS name
MATCH path = (c:Concept)-[r]-(nbr)
WHERE toLower(c.name) CONTAINS toLower(name)
  AND (nbr:Concept OR nbr:Practice OR nbr:Teacher)
  AND {_PATH_GOVERNANCE}
RETURN DISTINCT c.name AS source_concept,
       type(r) AS relationship,
       coalesce(nbr.name, nbr.entity_id) AS target_concept,
       labels(nbr) AS target_labels,
       r.provenance_kind AS provenance_kind,
       r.confidence AS confidence,
       r.source_id AS source_id,
       r.source_version AS source_version,
       r.source_hash AS source_hash
ORDER BY source_concept, target_concept, relationship, source_id, source_version, source_hash
LIMIT $limit
"""


class MemgraphEvidenceAdapter:
    """Find discovery pointers whose paths are governed in the caller's tenant."""

    def __init__(self, driver: Any, *, tenant_id: str) -> None:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("Memgraph discovery requires an explicit tenant ID")
        self._driver = driver
        self._tenant_id = tenant_id.strip()

    def discover_by_concepts(
        self,
        concepts: list[str],
        *,
        limit: int = 12,
        teacher_id: str | None = None,
        raise_on_error: bool = False,
    ) -> list[EvidenceCandidate]:
        return self._discover(
            _CONCEPT_TRAVERSAL_CYPHER,
            concepts,
            seed_limit=8,
            limit=limit,
            teacher_id=teacher_id,
            raise_on_error=raise_on_error,
        )

    def expand_from_evidence_ids(
        self,
        evidence_ids: list[str],
        *,
        limit: int = 12,
        teacher_id: str | None = None,
        raise_on_error: bool = False,
    ) -> list[EvidenceCandidate]:
        return self._discover(
            _ADJACENCY_BY_SPAN_CYPHER,
            evidence_ids,
            seed_limit=12,
            limit=limit,
            teacher_id=teacher_id,
            raise_on_error=raise_on_error,
        )

    def get_concept_neighborhood(
        self, concept_names: list[str], *, limit: int = 25, raise_on_error: bool = False
    ) -> list[dict[str, Any]]:
        """Return reviewed relationships with their recorded source lineage."""
        return self._read(
            _CONCEPT_NEIGHBORHOOD_CYPHER,
            concept_names,
            seed_limit=8,
            limit=limit,
            raise_on_error=raise_on_error,
        )

    def _discover(
        self,
        query: str,
        seeds: list[str],
        *,
        seed_limit: int,
        limit: int,
        teacher_id: str | None,
        raise_on_error: bool = False,
    ) -> list[EvidenceCandidate]:
        teacher = teacher_id.strip().lower() if teacher_id else None
        rows = self._read(
            query,
            seeds,
            seed_limit=seed_limit,
            limit=limit,
            raise_on_error=raise_on_error,
            teacher_id=None if teacher in {"", "both", "all"} else teacher,
            neutral_teacher_id=neutral_voice_id(),
        )
        return [
            EvidenceCandidate(
                evidence_id=row["evidence_id"],
                source_id=row["source_id"],
                source_type="",
                source_version=row["source_version"],
                teacher_id=row["guru_id"],
                text="",
                retrieval_source="memgraph",
                rights_status="licensed",
                provenance={
                    "discovery_only": True,
                    "source_hash": row["source_hash"],
                    "paths": row["paths"],
                },
            )
            for row in rows
        ]

    def _read(
        self,
        query: str,
        seeds: list[str],
        *,
        seed_limit: int,
        limit: int,
        raise_on_error: bool = False,
        **params: Any,
    ) -> list[dict[str, Any]]:
        clean_seeds = list(
            dict.fromkeys(seed.strip() for seed in seeds if isinstance(seed, str) and seed.strip())
        )[:seed_limit]
        if self._driver is None or not clean_seeds or limit <= 0:
            return []
        try:
            with self._driver.session() as session:
                return [
                    dict(row)
                    for row in session.run(
                        query, seeds=clean_seeds, tenant_id=self._tenant_id, limit=limit, **params
                    )
                ]
        except Exception as exc:
            if raise_on_error:
                raise
            logger.debug("[MemgraphEvidenceAdapter] discovery query failed: %s", exc)
            return []
