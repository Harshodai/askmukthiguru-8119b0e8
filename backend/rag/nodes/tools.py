"""Agentic Graph RAG traversal tools for LLM-driven graph walking.

This module provides deterministic Neo4j query tools that an LLM can call
to traverse the ontology graph during COMPARAITIVE intent processing.
Tool return values include navigation hints so the LLM can decide
what to explore next.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any

from rag.states import GraphState

logger = logging.getLogger(__name__)


def _resolve_tools_scope(state: GraphState | dict[str, Any] | None) -> tuple[str, str, bool] | None:
    from app.config import settings
    from rag.kg_expansion import _resolve_graph_scope

    st = state if isinstance(state, dict) else {}
    resolved = _resolve_graph_scope(
        tenant_id=st.get("tenant_id"),
        corpus_id=st.get("corpus_id"),
    )
    if resolved is None:
        return None
    eff_tenant, eff_corpus, allow_legacy_null = resolved
    if eff_corpus is None:
        eff_corpus = (
            getattr(settings, "default_corpus_id", "askmukthiguru") or "askmukthiguru"
        ).strip()
    return eff_tenant, eff_corpus, allow_legacy_null


def _tx_accepts_scope_kwargs(tx: Any) -> bool:
    sig = inspect.signature(tx.run)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return {"tenant_id", "corpus_id"} <= params.keys()


async def get_concept_details(entity_id: str, state: GraphState) -> dict[str, Any]:
    """
    Deterministic Neo4j query to retrieve full details of a concept node.

    Returns node properties, relationships, and adjacent concepts with navigation hints.
    This allows the LLM to understand the entity and decide what to explore next.

    Args:
        entity_id: The entity_id of the concept to retrieve
        state: Current pipeline state for context

    Returns:
        Dict containing:
        - node_data: Full node properties and type
        - relationships: Direct parent/child relationships with descriptions
        - adjacent_concepts: List of {entity_id, relation_type, relation_description}
        - navigation_hints: Recommendations for next traversal steps
        - source: "neo4j_ontology"
    """
    from app.dependencies import get_container
    from rag.kg_expansion import (
        _edge_scope_predicate,
        _is_governed_or_enforced,
        _node_scope_predicate,
    )

    scope = _resolve_tools_scope(state)
    if scope is None:
        return {
            "node_data": None,
            "relationships": [],
            "adjacent_concepts": [],
            "navigation_hints": ["Graph traversal requires explicit tenant_id and corpus_id scope"],
            "source": "neo4j_ontology",
        }
    eff_tenant, eff_corpus, allow_legacy_null = scope
    n_pred = _node_scope_predicate("n", has_corpus=True, allow_legacy_null=allow_legacy_null)
    r_pred = _edge_scope_predicate("r", has_corpus=True, allow_legacy_null=allow_legacy_null)
    child_pred = _node_scope_predicate(
        "child", has_corpus=True, allow_legacy_null=allow_legacy_null
    )
    p_pred = _edge_scope_predicate("p", has_corpus=True, allow_legacy_null=allow_legacy_null)
    parent_pred = _node_scope_predicate(
        "parent", has_corpus=True, allow_legacy_null=allow_legacy_null
    )

    try:
        driver = get_container().neo4j_driver
        if driver is None:
            raise RuntimeError("Neo4j driver unavailable")

        def _query(tx):
            cypher = f"""
            MATCH (n {{entity_id: $entity_id}})
            WHERE {n_pred}
            OPTIONAL MATCH (n)-[r]->(child)
            WHERE {r_pred} AND {child_pred}
            OPTIONAL MATCH (parent)-[p]->(n)
            WHERE {p_pred} AND {parent_pred}
            RETURN n, collect(DISTINCT r) as rels, collect(DISTINCT p) as parents,
                   collect(DISTINCT child) as children
            """
            if not _is_governed_or_enforced() and not _tx_accepts_scope_kwargs(tx):
                result = tx.run(cypher, entity_id=entity_id)
            else:
                result = tx.run(
                    cypher,
                    entity_id=entity_id,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                )
            record = result.single()
            if not record:
                return None

            node = dict(record["n"])
            node["entity_id"] = node.get("entity_id")
            node["name"] = node.get("name")
            node["type"] = node.get("type")
            node["description"] = node.get("description")

            adjacent_concepts = []
            relationships = []

            # Over Bolt a collected relationship's end_node is a stub without properties, so the
            # child's entity_id/name come from the separately returned child nodes, by element id.
            try:
                child_nodes = record["children"] or []
            except (KeyError, IndexError):
                child_nodes = []  # older test doubles return only n/rels/parents
            child_props = {
                getattr(c, "element_id", None): dict(c) for c in child_nodes if c is not None
            }

            # Extract child relationships from the records
            for rel in record["rels"]:
                if rel:
                    child = rel.end_node
                    child_dict = child_props.get(getattr(child, "element_id", None)) or dict(child)
                    adjacent_concepts.append(
                        {
                            "entity_id": child_dict.get("entity_id"),
                            "relation_type": rel.type,
                            "relation_description": rel.get("description") or rel.type,
                            "child_name": child_dict.get("name"),
                            "child_type": child_dict.get("type"),
                        }
                    )
                    relationships.append(
                        {
                            "type": rel.type,
                            "description": rel.get("description") or rel.type,
                            "target": child_dict.get("name"),
                            "target_type": child_dict.get("type"),
                        }
                    )

            # Build navigation hints
            navigation_hints = []
            if adjacent_concepts:
                # Suggest exploring key adjacent concepts
                for adj in adjacent_concepts[:3]:
                    if adj["entity_id"]:
                        navigation_hints.append(
                            f"Explore '{adj['child_name']}' via relation '{adj['relation_type']}': {adj['relation_description']}"
                        )

            return {
                "node_data": {
                    "entity_id": node.get("entity_id"),
                    "name": node.get("name"),
                    "type": node.get("type"),
                    "description": node.get("description"),
                    "properties": {
                        k: v
                        for k, v in node.items()
                        if k not in ["entity_id", "name", "type", "description"]
                    },
                },
                "relationships": relationships,
                "adjacent_concepts": adjacent_concepts,
                "navigation_hints": navigation_hints,
                "source": "neo4j_ontology",
            }

        result = await asyncio.to_thread(lambda: driver.session().execute_read(_query))

        if result is None:
            return {
                "node_data": None,
                "relationships": [],
                "adjacent_concepts": [],
                "navigation_hints": [f"No concept found with entity_id: {entity_id}"],
                "source": "neo4j_ontology",
            }

        return result

    except Exception as e:
        logger.error(f"Error retrieving concept details for entity_id {entity_id}: {e}")
        return {
            "node_data": None,
            "relationships": [],
            "adjacent_concepts": [],
            "navigation_hints": [f"Error retrieving concept details: {str(e)}"],
            "source": "neo4j_ontology_error",
        }


async def get_adjacent_concepts(entity_id: str, state: GraphState) -> dict[str, Any]:
    """
    Deterministic Neo4j query to retrieve all adjacent concepts for an entity.

    Returns direct neighbors with relationship types and traversal instructions.
    This helps the LLM understand the connectivity and decide what concepts
    to explore to answer comparative questions.

    Args:
        entity_id: The entity_id to get adjacent concepts for
        state: Current pipeline state for context

    Returns:
        Dict containing:
        - adjacent_concepts: Full list of adjacent concept details
        - relation_summary: Count of different relationship types
        - traversal_options: Structured recommendations for next hops
        - source: "neo4j_ontology"
    """
    from app.dependencies import get_container
    from rag.kg_expansion import (
        _edge_scope_predicate,
        _is_governed_or_enforced,
        _node_scope_predicate,
    )

    scope = _resolve_tools_scope(state)
    if scope is None:
        return {
            "adjacent_concepts": [],
            "relation_summary": {},
            "traversal_options": [
                "Graph traversal requires explicit tenant_id and corpus_id scope"
            ],
            "source": "neo4j_ontology",
        }
    eff_tenant, eff_corpus, allow_legacy_null = scope
    n_pred = _node_scope_predicate("n", has_corpus=True, allow_legacy_null=allow_legacy_null)
    r_pred = _edge_scope_predicate("r", has_corpus=True, allow_legacy_null=allow_legacy_null)
    m_pred = _node_scope_predicate("m", has_corpus=True, allow_legacy_null=allow_legacy_null)

    try:
        driver = get_container().neo4j_driver
        if driver is None:
            raise RuntimeError("Neo4j driver unavailable")

        def _query(tx):
            cypher = f"""
            MATCH (n {{entity_id: $entity_id}})-[r]->(m)
            WHERE m.entity_id IS NOT NULL
              AND {n_pred}
              AND {r_pred}
              AND {m_pred}
            RETURN n.entity_id AS source, m.entity_id AS target, type(r) AS relation_type, r.description AS relation_description, m.name AS target_name, m.type AS target_type
            """
            if not _is_governed_or_enforced() and not _tx_accepts_scope_kwargs(tx):
                result = tx.run(cypher, entity_id=entity_id)
            else:
                result = tx.run(
                    cypher,
                    entity_id=entity_id,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                )

            adjacent_concepts = []
            relation_counts = {}

            for record in result:
                target_entity_id = record["target"]
                target_name = record["target_name"]
                target_type = record["target_type"]
                relation_type = record["relation_type"]
                relation_desc = record["relation_description"] or relation_type

                adj = {
                    "entity_id": target_entity_id,
                    "name": target_name,
                    "type": target_type,
                    "relation_type": relation_type,
                    "relation_description": relation_desc,
                    "navigation_hint": f"Follow '{relation_type}' from '{entity_id}' to '{target_name}'",
                }
                adjacent_concepts.append(adj)

                relation_type_key = relation_type
                relation_counts[relation_type_key] = relation_counts.get(relation_type_key, 0) + 1

            traversal_options = []

            # Prioritize by relation type diversity
            for rel_type, count in sorted(relation_counts.items(), key=lambda x: -x[1]):
                rel_concepts = [c for c in adjacent_concepts if c["relation_type"] == rel_type]
                if rel_concepts:
                    example = rel_concepts[0]
                    traversal_options.append(
                        {
                            "option": f"Explore {len(rel_concepts)} concepts via '{rel_type}'",
                            "examples": [
                                f"{example['name']} ({example['type']}) via {example['relation_type']}",
                            ],
                            "relation_type": rel_type,
                            "count": count,
                        }
                    )

            return {
                "adjacent_concepts": adjacent_concepts,
                "relation_summary": relation_counts,
                "traversal_options": traversal_options,
                "source": "neo4j_ontology",
            }

        result = await asyncio.to_thread(lambda: driver.session().execute_read(_query))
        return result

    except Exception as e:
        logger.error(f"Error retrieving adjacent concepts for entity_id {entity_id}: {e}")
        return {
            "adjacent_concepts": [],
            "relation_summary": {},
            "traversal_options": [f"Error retrieving adjacent concepts: {str(e)}"],
            "source": "neo4j_ontology_error",
        }


async def get_graph_traversal_context(state: GraphState) -> dict[str, Any]:
    """
    Utility function to retrieve the current graph traversal context from state.

    Args:
        state: Current pipeline state

    Returns:
        Current graph traversal context or empty dict if not present
    """
    return {
        "traversed_concepts": state.get("graph_traversal_context", []),
        "traversal_step": state.get("graph_traversal_steps", 0),
        "traversal_done": state.get("graph_traversal_done", False),
        "start_concepts": state.get("graph_traversal_start_concepts", []),
    }
