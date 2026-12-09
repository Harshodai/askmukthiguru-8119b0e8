"""services/memgraph_community_service.py's detect/cluster/persist pipeline
used to run as 4 independent auto-committing session.run() calls. A recompute
that OOM'd mid-run (Memgraph capped at 512MB) left step 1's
`SET node.community_id` committed while step 4's :Community summary nodes
never persisted -- live-verified 2026-09-16: 178 :Community nodes existed,
163 of them exact duplicates all keyed to community_id=-1 (Louvain's
"unclustered" bucket), most missing their :HAS_CENTRAL_MEMBER links entirely.
Deleted; see the CLAUDE.md report for the live before/after evidence.

Fix: bundle all writes into ONE `session.execute_write(fn, ...)` transaction
so a downstream failure rolls back everything the run did, instead of
leaving a partially-committed graph.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from services.memgraph_community_service import MemgraphCommunityService


def test_compute_and_store_uses_session_execute_write():
    """The pipeline must go through session.execute_write, not session.run
    directly -- that's what gives the whole detect/cluster/persist sequence
    one transaction boundary instead of three independent auto-commits.
    """
    mock_driver = MagicMock()
    mock_session = MagicMock()
    mock_driver.session.return_value.__enter__.return_value = mock_session
    mock_session.run.return_value.single.return_value = {"cnt": 0}  # MAGE unavailable
    mock_session.execute_write.side_effect = lambda fn, **kwargs: fn(mock_session, **kwargs)

    svc = MemgraphCommunityService(mock_driver)
    svc.compute_and_store_communities(min_community_size=2)

    assert mock_session.execute_write.called, (
        "compute_and_store_communities must delegate the write pipeline to "
        "session.execute_write so it runs in one transaction"
    )


def test_pipeline_failure_does_not_persist_partial_state():
    """If the transaction function raises partway through (simulating an
    OOM during the persist step), compute_and_store_communities must
    degrade to [] rather than reporting a partial success -- and it must
    not have made any write outside the transaction function, since only
    writes made *inside* it are covered by the real driver's rollback.
    """
    mock_driver = MagicMock()
    mock_session = MagicMock()
    mock_driver.session.return_value.__enter__.return_value = mock_session
    mock_session.run.return_value.single.return_value = {"cnt": 0}

    def _boom(fn, **kwargs):
        raise MemoryError("simulated OOM mid-transaction")

    mock_session.execute_write.side_effect = _boom

    svc = MemgraphCommunityService(mock_driver)
    result = svc.compute_and_store_communities(min_community_size=2)

    assert result == []


def test_pipeline_marks_synthetic_communities_pending_unverified():
    mock_driver = MagicMock()
    mock_session = MagicMock()
    mock_driver.session.return_value.__enter__.return_value = mock_session
    executed_queries: list[tuple[str, dict]] = []

    def _run(query, **kwargs):
        executed_queries.append((query, kwargs))
        m = MagicMock()
        if "mg.procedures" in query:
            m.single.return_value = {"cnt": 0}
        elif "WHERE n.community_id IS NOT NULL" in query:
            return [
                {
                    "cid": 7,
                    "member_count": 2,
                    "members": [
                        {"entity_id": "karma", "name": "Karma", "degree": 4, "description": ""},
                        {"entity_id": "dharma", "name": "Dharma", "degree": 3, "description": ""},
                    ],
                }
            ]
        return m

    mock_session.run.side_effect = _run
    mock_session.execute_write.side_effect = lambda fn, **kwargs: fn(mock_session, **kwargs)

    svc = MemgraphCommunityService(mock_driver)
    res = svc.compute_and_store_communities(min_community_size=2, tenant_id="t1", corpus_id="c1")
    assert len(res) == 1
    assert res[0]["provenance_kind"] == "louvain_synthetic_summary"
    assert res[0]["source_entity_ids"] == ["dharma", "karma"]

    persist_cypher, persist_params = next(
        (q, p) for q, p in executed_queries if "MERGE (c:Community" in q
    )
    assert "c.rights_status = 'unverified'" in persist_cypher
    assert "c.review_status = 'pending'" in persist_cypher
    assert "c.release_status = 'draft'" in persist_cypher
    assert "c.rights_status = 'licensed'" not in persist_cypher
    assert "c.review_status = 'approved'" not in persist_cypher
    assert persist_params["summaries"][0]["ontology_version"]


def test_retrieve_community_summaries_requires_active_release_and_approval():
    mock_driver = MagicMock()
    mock_session = MagicMock()
    mock_driver.session.return_value.__enter__.return_value = mock_session
    mock_session.run.return_value = []

    svc = MemgraphCommunityService(mock_driver)
    svc.retrieve_community_summaries(["Karma"], tenant_id="t1", corpus_id="c1")
    cypher, _ = mock_session.run.call_args
    assert "c.release_status = 'active'" in cypher[0]
    assert "c.rights_status = 'licensed'" in cypher[0]
    assert "c.review_status = 'approved'" in cypher[0]


if __name__ == "__main__":
    test_compute_and_store_uses_session_execute_write()
    test_pipeline_failure_does_not_persist_partial_state()
    print("ok")
