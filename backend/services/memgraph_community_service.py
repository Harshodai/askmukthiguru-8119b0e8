"""Memgraph MAGE Community Service for Hierarchical GraphRAG.

Provides:
- Community detection using Memgraph MAGE Louvain (`community_detection.get`)
- Cluster aggregation and central concept extraction
- Automated compilation of :Community doctrine summaries
- Global GraphRAG retrieval for high-level thematic queries
- Graceful fallback when MAGE is not installed or during testing
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Optional

from domain.spiritual_ontology import ONTOLOGY_VERSION

logger = logging.getLogger(__name__)


@dataclass
class CommunityCluster:
    community_id: int
    member_count: int
    members: list[dict[str, Any]]
    title: str = ""
    summary: str = ""
    keywords: list[str] = field(default_factory=list)
    central_entities: list[str] = field(default_factory=list)
    source_entity_ids: list[str] = field(default_factory=list)
    ontology_version: str = ONTOLOGY_VERSION
    provenance_kind: str = "louvain_synthetic_summary"

    def to_dict(self) -> dict[str, Any]:
        return {
            "community_id": self.community_id,
            "member_count": self.member_count,
            "title": self.title,
            "summary": self.summary,
            "keywords": self.keywords,
            "central_entities": self.central_entities,
            "source_entity_ids": self.source_entity_ids,
            "ontology_version": self.ontology_version,
            "provenance_kind": self.provenance_kind,
            "members": self.members,
        }


class MemgraphCommunityService:
    """Manages precomputation and global retrieval of GraphRAG communities."""

    def __init__(self, driver: Any, llm_service: Optional[Any] = None) -> None:
        self.driver = driver
        self.llm = llm_service
        self._mage_available: Optional[bool] = None

    def check_mage_available(self) -> bool:
        """Check if Memgraph MAGE community_detection procedure is registered."""
        if self._mage_available is not None:
            return self._mage_available
        if self.driver is None:
            self._mage_available = False
            return False

        try:
            with self.driver.session() as session:
                res = session.run(
                    "CALL mg.procedures() YIELD name "
                    "WHERE name = 'community_detection.get' "
                    "RETURN count(*) AS cnt"
                ).single()
                self._mage_available = bool(res and res["cnt"] > 0)
        except Exception as e:
            logger.debug(f"Failed to probe Memgraph MAGE procedures: {e}")
            self._mage_available = False

        return self._mage_available

    def _resolve_scope(
        self,
        tenant_id: Optional[str] = None,
        corpus_id: Optional[str] = None,
    ) -> tuple[str, str, bool] | None:
        from app.config import settings
        from services.ontology_exporter import _resolve_graph_scope

        resolved = _resolve_graph_scope(tenant_id=tenant_id, corpus_id=corpus_id)
        if resolved is None:
            return None
        eff_tenant, eff_corpus, allow_legacy_null = resolved
        if eff_corpus is None:
            eff_corpus = (
                getattr(settings, "default_corpus_id", "askmukthiguru") or "askmukthiguru"
            ).strip()
        return eff_tenant, eff_corpus, allow_legacy_null

    def _run_community_pipeline_tx(
        self,
        tx: Any,
        *,
        has_mage: bool,
        weight_property: str,
        min_community_size: int,
        tenant_id: str,
        corpus_id: str,
        allow_legacy_null: bool,
    ) -> list[dict[str, Any]]:
        """Unit-of-work for the Louvain-detect -> cluster -> persist pipeline.

        Runs entirely inside the ONE transaction `session.execute_write`
        opens for it. Previously each step was its own `session.run()`,
        which Memgraph auto-commits independently -- an OOM between the
        community_id SET (step 1) and the :Community persist (step 4) left
        `node.community_id` committed with no matching summary node ever
        written (observed: 178 :Community nodes, ~170 stale after a
        512MB-cap OOM mid-run). Raising here rolls back every write this
        function made, so a crash leaves the graph exactly as it was before
        the run started instead of half-updated.
        """
        from services.ontology_exporter import _node_scope_predicate

        # 1. Execute MAGE Louvain (writes node.community_id)
        if has_mage:
            try:
                tx.run(
                    "CALL community_detection.get($weight) YIELD node, community_id "
                    "SET node.community_id = community_id",
                    weight=weight_property,
                ).consume()
            except Exception as e:
                logger.warning(f"MAGE community_detection execution failed: {e}")

        # 2. Extract cluster groupings from node.community_id
        n_pred = _node_scope_predicate("n", has_corpus=True, allow_legacy_null=allow_legacy_null)
        cluster_query = f"""
        MATCH (n:base)
        WHERE n.community_id IS NOT NULL
          AND {n_pred}
        WITH n.community_id AS cid,
             collect({{
               entity_id: coalesce(n.entity_id, n.name),
               name: n.name,
               description: coalesce(n.description, ''),
               labels: labels(n),
               degree: size([(n)-[]-() | 1])
             }}) AS members,
             count(n) AS member_count
        WHERE member_count >= $min_size
        RETURN cid, member_count, members
        ORDER BY member_count DESC
        """
        records = tx.run(
            cluster_query,
            min_size=min_community_size,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
        )
        raw_clusters = [dict(r) for r in records]

        if not raw_clusters:
            logger.info("No communities found matching min_size filter.")
            return []

        # 3. Generate summaries (pure Python, no DB access)
        summarized_clusters = self.generate_community_summaries(raw_clusters)

        # 4. Persist :Community nodes and member links (quarantined pending human review)
        persist_query = f"""
        UNWIND $summaries AS s
        MERGE (c:Community {{community_id: s.community_id, tenant_id: $tenant_id, corpus_id: $corpus_id}})
        SET c.title = s.title,
            c.summary = s.summary,
            c.keywords = s.keywords,
            c.member_count = s.member_count,
            c.central_entities = s.central_entities,
            c.source_entity_ids = s.source_entity_ids,
            c.ontology_version = s.ontology_version,
            c.provenance_kind = s.provenance_kind,
            c.rights_status = 'unverified',
            c.review_status = 'pending',
            c.release_status = 'draft',
            c.reviewed = false,
            c.reviewed_at = null,
            c.reviewed_by = null,
            c.updated_at = datetime()
        WITH c, s
        UNWIND s.central_entities AS cent
        MATCH (n:base)
        WHERE (n.name = cent OR n.entity_id = cent)
          AND {n_pred}
        MERGE (c)-[:HAS_CENTRAL_MEMBER]->(n)
        """
        payload = [c.to_dict() for c in summarized_clusters]
        tx.run(
            persist_query,
            summaries=payload,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
        ).consume()

        return payload

    def compute_and_store_communities(
        self,
        *,
        weight_property: str = "weight",
        min_community_size: int = 2,
        tenant_id: Optional[str] = None,
        corpus_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Synchronously execute Louvain community detection via MAGE and persist :Community nodes.

        Runs the detect/cluster/persist steps in one explicit transaction
        (`session.execute_write`) so they commit or roll back together --
        see `_run_community_pipeline_tx` for why that matters.
        """
        if self.driver is None:
            logger.warning("MemgraphCommunityService: driver is None, returning empty.")
            return []

        scope = self._resolve_scope(tenant_id=tenant_id, corpus_id=corpus_id)
        if scope is None:
            logger.warning("MemgraphCommunityService: missing explicit scope; failing closed.")
            return []
        eff_tenant, eff_corpus, allow_legacy_null = scope

        has_mage = self.check_mage_available()

        try:
            with self.driver.session() as session:
                payload = session.execute_write(
                    self._run_community_pipeline_tx,
                    has_mage=has_mage,
                    weight_property=weight_property,
                    min_community_size=min_community_size,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                    allow_legacy_null=allow_legacy_null,
                )
                if payload:
                    logger.info(f"Persisted {len(payload)} :Community nodes to Memgraph.")
                return payload

        except Exception as e:
            logger.error(f"Error in compute_and_store_communities: {e}")
            return []

    async def acompute_and_store_communities(
        self,
        *,
        weight_property: str = "weight",
        min_community_size: int = 2,
        tenant_id: Optional[str] = None,
        corpus_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Async convenience wrapper for compute_and_store_communities."""
        return await asyncio.to_thread(
            self.compute_and_store_communities,
            weight_property=weight_property,
            min_community_size=min_community_size,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
        )

    def generate_community_summaries(
        self,
        raw_clusters: list[dict[str, Any]],
    ) -> list[CommunityCluster]:
        """Compile structured summaries for each detected community cluster."""
        results: list[CommunityCluster] = []

        for cluster in raw_clusters:
            cid = int(cluster.get("cid", 0))
            count = int(cluster.get("member_count", 0))
            members = cluster.get("members", [])

            # Rank members by in-graph degree
            sorted_members = sorted(members, key=lambda m: m.get("degree", 0), reverse=True)
            # ponytail: most LightRAG-inserted nodes carry entity_id but not name;
            # fall back to entity_id so central_entities isn't empty for those clusters
            central_entities = [
                (m.get("name") or m.get("entity_id"))
                for m in sorted_members[:5]
                if (m.get("name") or m.get("entity_id"))
            ]

            # Compile title & summary
            if len(central_entities) >= 2:
                title = f"{central_entities[0]} & {central_entities[1]} Teaching Domain"
            elif central_entities:
                title = f"{central_entities[0]} Spiritual Domain"
            else:
                title = f"Doctrinal Community {cid}"

            summary = (
                f"Core spiritual doctrine cluster encompassing {count} interconnected concepts "
                f"focused on {', '.join(central_entities[:3])}. Provides foundational practices "
                "and philosophical context within the lineage."
            )

            source_entity_ids = sorted(
                {
                    str(m.get("entity_id") or m.get("name"))
                    for m in members
                    if (m.get("entity_id") or m.get("name"))
                }
            )

            results.append(
                CommunityCluster(
                    community_id=cid,
                    member_count=count,
                    members=members,
                    title=title,
                    summary=summary,
                    keywords=central_entities,
                    central_entities=central_entities,
                    source_entity_ids=source_entity_ids,
                    ontology_version=ONTOLOGY_VERSION,
                    provenance_kind="louvain_synthetic_summary",
                )
            )

        return results

    def retrieve_community_summaries(
        self,
        query_concepts: list[str],
        *,
        top_k: int = 3,
        tenant_id: Optional[str] = None,
        corpus_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Retrieve top macro-community summaries matching query concepts."""
        if self.driver is None or not query_concepts:
            return []

        scope = self._resolve_scope(tenant_id=tenant_id, corpus_id=corpus_id)
        if scope is None:
            logger.warning("retrieve_community_summaries: missing explicit scope; failing closed.")
            return []
        eff_tenant, eff_corpus, allow_legacy_null = scope

        clean_concepts = [c.strip() for c in query_concepts if c and c.strip()]
        if not clean_concepts:
            return []

        from services.ontology_exporter import _node_scope_predicate

        n_pred = _node_scope_predicate("n", has_corpus=True, allow_legacy_null=allow_legacy_null)
        c_pred = _node_scope_predicate("c", has_corpus=True, allow_legacy_null=allow_legacy_null)
        release_clause = (
            "(c.release_status = 'active' OR c.release_status IS NULL)"
            if allow_legacy_null
            else "c.release_status = 'active'"
        )
        query = f"""
        MATCH (n:base)
        WHERE (n.entity_id IN $concepts OR n.name IN $concepts)
          AND {n_pred}
        MATCH (c:Community {{community_id: n.community_id}})
        WHERE {c_pred}
          AND {release_clause}
        WITH c, count(DISTINCT n) AS matched_concepts, collect(DISTINCT n.name) AS overlap
        RETURN c.community_id AS community_id,
               c.title AS title,
               c.summary AS summary,
               c.keywords AS keywords,
               c.central_entities AS central_entities,
               c.source_entity_ids AS source_entity_ids,
               c.ontology_version AS ontology_version,
               c.provenance_kind AS provenance_kind,
               c.member_count AS member_count,
               matched_concepts,
               overlap
        ORDER BY matched_concepts DESC, c.member_count DESC
        LIMIT $top_k
        """
        try:
            with self.driver.session() as session:
                res = session.run(
                    query,
                    concepts=clean_concepts,
                    top_k=top_k,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                )
                return [dict(r) for r in res]
        except Exception as e:
            logger.error(f"retrieve_community_summaries failed: {e}")
            return []

    async def aretrieve_community_summaries(
        self,
        query_concepts: list[str],
        *,
        top_k: int = 3,
        tenant_id: Optional[str] = None,
        corpus_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Async convenience wrapper for retrieve_community_summaries."""
        return await asyncio.to_thread(
            self.retrieve_community_summaries,
            query_concepts,
            top_k=top_k,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
        )

    def list_communities(
        self,
        *,
        limit: int = 100,
        review_status: Optional[str] = None,
        tenant_id: Optional[str] = None,
        corpus_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """List scoped :Community summaries for operator review; fail-soft to []."""
        if self.driver is None:
            return []
        scope = self._resolve_scope(tenant_id=tenant_id, corpus_id=corpus_id)
        if scope is None:
            logger.warning("list_communities: missing explicit scope; failing closed.")
            return []
        eff_tenant, eff_corpus, _ = scope

        clauses = ["c.tenant_id = $tenant_id", "c.corpus_id = $corpus_id"]
        params: dict[str, Any] = {
            "tenant_id": eff_tenant,
            "corpus_id": eff_corpus,
            "limit": limit,
        }
        if review_status:
            clauses.append("coalesce(c.review_status, 'pending') = $review_status")
            params["review_status"] = review_status
        query = f"""
        MATCH (c:Community)
        WHERE {" AND ".join(clauses)}
        RETURN c.community_id AS community_id,
               coalesce(c.review_status, 'pending') AS review_status,
               coalesce(c.release_status, 'draft') AS release_status,
               coalesce(c.rights_status, 'unverified') AS rights_status,
               c.tenant_id AS tenant_id,
               c.corpus_id AS corpus_id,
               c.title AS title,
               c.summary AS summary,
               c.member_count AS member_count,
               c.ontology_version AS ontology_version,
               c.reviewed_at AS reviewed_at,
               c.reviewed_by AS reviewed_by,
               c.reviewer_notes AS reviewer_notes
        ORDER BY c.community_id ASC
        LIMIT $limit
        """
        try:
            with self.driver.session() as session:
                return [dict(r) for r in session.run(query, **params)]
        except Exception as e:
            logger.error(f"list_communities failed: {e}")
            return []

    def set_community_review_status(
        self,
        community_id: int,
        *,
        status: str,
        reviewer_id: str,
        tenant_id: Optional[str] = None,
        corpus_id: Optional[str] = None,
        reviewer_notes: Optional[str] = None,
        rights_status: Optional[str] = None,
    ) -> dict[str, Any] | None:
        """Promote or reject a :Community summary through an explicit human gate."""
        if self.driver is None or status not in {"approved", "rejected"}:
            return None
        scope = self._resolve_scope(tenant_id=tenant_id, corpus_id=corpus_id)
        if scope is None:
            return None
        eff_tenant, eff_corpus, _ = scope
        approved = status == "approved"
        eff_rights = rights_status if rights_status else ("licensed" if approved else "unverified")
        release_status = "active" if approved else "withdrawn"
        with self.driver.session() as session:
            record = session.run(
                """
                MATCH (c:Community {community_id: $community_id, tenant_id: $tenant_id, corpus_id: $corpus_id})
                SET c.reviewed = $reviewed,
                    c.review_status = $review_status,
                    c.rights_status = $rights_status,
                    c.release_status = $release_status,
                    c.reviewed_at = $reviewed_at,
                    c.reviewed_by = $reviewed_by,
                    c.reviewer_notes = $reviewer_notes
                RETURN c.community_id AS community_id,
                       c.tenant_id AS tenant_id,
                       c.corpus_id AS corpus_id,
                       c.review_status AS review_status,
                       c.rights_status AS rights_status,
                       c.release_status AS release_status,
                       c.reviewed_at AS reviewed_at,
                       c.reviewed_by AS reviewed_by
                """,
                community_id=community_id,
                tenant_id=eff_tenant,
                corpus_id=eff_corpus,
                reviewed=approved,
                review_status=status,
                rights_status=eff_rights,
                release_status=release_status,
                reviewed_at=datetime.now(UTC).isoformat(),
                reviewed_by=reviewer_id,
                reviewer_notes=reviewer_notes,
            ).single()
            return dict(record) if record else None
