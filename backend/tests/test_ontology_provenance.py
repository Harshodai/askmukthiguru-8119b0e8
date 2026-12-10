"""Regression coverage for corpus-scoped ontology relationship writes."""

from __future__ import annotations

import pytest

from ingest.ontology_writer import _MockDriver, write_extraction_to_neo4j


@pytest.mark.asyncio
async def test_ontology_relationships_are_merged_with_corpus_provenance():
    driver = _MockDriver()

    writes = await write_extraction_to_neo4j(
        driver,
        entities=["Teacher", "Meditation"],
        relationships=[("Teacher", "teaches", "Meditation")],
        source_doc_id="source-1",
        source_chunk_id="chunk-1",
        corpus_id="teacher-a-corpus",
        teacher_id="teacher-a",
        tenant_id="tenant-a",
        triples=[{"subject": "Teacher", "relation": "leads_to", "object": "Meditation"}],
        source_evidence="Meditation excerpt",
    )

    assert writes == 4
    calls = driver.sessions[0].tx.calls
    node_calls = [(cypher, params) for cypher, params in calls if "MERGE (n:base" in cypher]
    relationship_calls = [(cypher, params) for cypher, params in calls if "MERGE (s)-[r:" in cypher]
    assert len(node_calls) == 2
    for cypher, params in node_calls:
        assert "{entity_id: $entity_id, tenant_id: $tenant_id, corpus_id: $corpus_id}" in cypher
        assert params["tenant_id"] == "tenant-a"
        assert params["corpus_id"] == "teacher-a-corpus"
        assert params["rights_status"] == "unverified"
        assert params["ontology_version"]
        assert params["provenance_kind"] == "auto_extraction"
        assert "n.review_status = 'pending'" in cypher
        assert "n.release_status = 'pending'" in cypher

    assert len(relationship_calls) == 2
    for cypher, params in relationship_calls:
        assert "{entity_id: $subject_id, tenant_id: $tenant_id, corpus_id: $corpus_id}" in cypher
        assert "{entity_id: $object_id, tenant_id: $tenant_id, corpus_id: $corpus_id}" in cypher
        assert "{tenant_id: $tenant_id, corpus_id: $corpus_id}" in cypher
        assert params["corpus_id"] == "teacher-a-corpus"
        assert params["teacher_id"] == "teacher-a"
        assert params["tenant_id"] == "tenant-a"
        assert params["evidence"] == "Meditation excerpt"
        assert params["ontology_version"]


@pytest.mark.asyncio
async def test_ontology_nodes_isolated_across_tenants():
    driver = _MockDriver()

    await write_extraction_to_neo4j(
        driver,
        entities=["Karma"],
        relationships=[],
        source_doc_id="doc-a",
        source_chunk_id="c-a",
        corpus_id="corpus-a",
        tenant_id="tenant-a",
    )
    await write_extraction_to_neo4j(
        driver,
        entities=["Karma"],
        relationships=[],
        source_doc_id="doc-b",
        source_chunk_id="c-b",
        corpus_id="corpus-b",
        tenant_id="tenant-b",
    )

    params_a = driver.sessions[0].tx.calls[0][1]
    params_b = driver.sessions[1].tx.calls[0][1]
    assert params_a["entity_id"] == params_b["entity_id"]
    assert (params_a["tenant_id"], params_a["corpus_id"]) == ("tenant-a", "corpus-a")
    assert (params_b["tenant_id"], params_b["corpus_id"]) == ("tenant-b", "corpus-b")


@pytest.mark.asyncio
async def test_ontology_write_failure_is_explicit():
    from unittest.mock import MagicMock

    from ingest.ontology_writer import OntologyWriteError

    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    tx = session.begin_transaction.return_value
    tx.__enter__.return_value = tx
    tx.run.side_effect = RuntimeError("Neo4j unavailable")

    with pytest.raises(OntologyWriteError, match="materialization failed"):
        await write_extraction_to_neo4j(
            driver,
            entities=["Meditation"],
            relationships=[],
            source_doc_id="source-1",
            source_chunk_id="chunk-1",
        )
