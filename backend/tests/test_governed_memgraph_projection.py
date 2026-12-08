"""Test the leased canonical graph projection on disposable PostgreSQL and Memgraph."""

import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from neo4j import GraphDatabase

from services.evidence_adapters.memgraph_adapter import MemgraphEvidenceAdapter
from services.evidence_adapters.memgraph_projection import (
    PROJECTION_CONSTRAINT,
    GovernedMemgraphProjection,
)


@pytest.mark.parametrize("extended", [False, True])
def test_constraint_metadata_accepts_optional_fields(extended):
    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    values = ["unique", "GovernedEvidenceProjection", ["projection_key"]]
    if extended:
        values.append("extra constraint metadata")
    session.run.return_value = [SimpleNamespace(values=lambda: values)]
    GovernedMemgraphProjection(None, driver).verify_target()
    session.run.assert_called_once_with("SHOW CONSTRAINT INFO")


@pytest.mark.parametrize("coordinates", [{"start_char": 4, "end_char": 8}, {}])
def test_projection_uses_canonical_coordinates_and_clears_missing(coordinates):
    tx = MagicMock()
    snapshot = {
        "tenant_id": "tenant",
        "corpus_id": "corpus",
        "release_id": "release",
        "evidence_id": "evidence",
        "concepts": [{"concept_id": "concept"}],
        "candidate": {
            "source_id": "source",
            "source_version": "1",
            "rights_status": "licensed",
            "teacher_id": "teacher",
            "text": "test",
            "provenance": {"release_checksum": "checksum", **coordinates},
        },
    }
    GovernedMemgraphProjection._reconcile(tx, "key", 1, snapshot)
    source = tx.run.call_args_list[-1].kwargs["source"]
    assert source["start_char"] == coordinates.get("start_char")
    assert source["end_char"] == coordinates.get("end_char")


@pytest.mark.parametrize(
    "coordinates",
    [
        {"start_char": 4},
        {"start_char": True, "end_char": 4},
        {"start_char": 4, "end_char": 9},
    ],
)
def test_projection_refuses_invalid_canonical_coordinates(coordinates):
    tx = MagicMock()
    snapshot = {
        "tenant_id": "tenant",
        "corpus_id": "corpus",
        "release_id": "release",
        "evidence_id": "evidence",
        "concepts": [{"concept_id": "concept"}],
        "candidate": {
            "source_id": "source",
            "source_version": "1",
            "rights_status": "licensed",
            "teacher_id": "teacher",
            "text": "test",
            "provenance": {"release_checksum": "checksum", **coordinates},
        },
    }
    assert GovernedMemgraphProjection._reconcile(tx, "key", 1, snapshot) is True
    assert "REMOVE p:TUTeachingUnit" in tx.run.call_args_list[-1].args[0]


def test_invalid_coordinates_commit_withholding_before_retryable_failure():
    snapshot = {
        "tenant_id": "tenant",
        "corpus_id": "corpus",
        "release_id": "release",
        "evidence_id": "evidence",
        "concepts": [{"concept_id": "concept"}],
        "candidate": {"text": "test", "provenance": {"start_char": 1}},
    }
    client, driver = MagicMock(), MagicMock()
    client.rpc.return_value.execute.return_value.data = snapshot
    session = driver.session.return_value.__enter__.return_value
    session.execute_write.return_value = True
    with pytest.raises(ValueError, match="Invalid canonical character coordinates"):
        GovernedMemgraphProjection(client, driver).apply(
            {"id": 1, "delivery_token": "token", "evidence_id": "evidence", "release_id": "release"}
        )
    session.execute_write.assert_called_once()


def test_replayed_invalid_delivery_stays_retryable():
    tx = MagicMock()
    tx.run.return_value.single.return_value = None
    snapshot = {
        "candidate": {"text": "test", "provenance": {"start_char": 1}},
        "concepts": [{"concept_id": "concept"}],
    }
    assert GovernedMemgraphProjection._reconcile(tx, "key", 1, snapshot) is True
    assert tx.run.call_count == 1


def test_corrected_same_delivery_does_not_acknowledge_withheld_projection():
    tx = MagicMock()
    tx.run.return_value.single.side_effect = [None, {"delivery_id": 2, "release_status": None}]
    snapshot = {
        "candidate": {"text": "test", "provenance": {"start_char": 0, "end_char": 4}},
        "concepts": [{"concept_id": "concept"}],
    }
    assert GovernedMemgraphProjection._reconcile(tx, "key", 2, snapshot) is True


def test_reviewed_canonical_graph_projection_is_replayable_and_revocable():
    dsn = os.environ.get("GOVERNED_MEMGRAPH_TEST_PG_DSN")
    port = os.environ.get("GOVERNED_MEMGRAPH_TEST_PORT")
    if not dsn or not port:
        pytest.skip("Requires disposable PostgreSQL migrations and a disposable Memgraph port")

    def sql(query):
        return subprocess.run(
            ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", dsn],
            input=query,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    class ProjectionClient:
        def rpc(self, name, params):
            assert name == "read_evidence_graph_projection"
            delivery_id = int(params["p_id"])
            token = params["p_token"]
            return SimpleNamespace(
                execute=lambda: SimpleNamespace(
                    data=json.loads(
                        sql(
                            "SET ROLE service_role;"
                            f"SELECT coalesce(read_evidence_graph_projection({delivery_id},'{token}'),"
                            "'null'::jsonb);"
                        ).removeprefix("SET\n")
                    )
                )
            )

    with GraphDatabase.driver(f"bolt://127.0.0.1:{int(port)}", connection_timeout=3) as driver:
        with driver.session() as session:
            assert session.run("MATCH (n) RETURN count(n)").single()[0] == 0
            session.run(PROJECTION_CONSTRAINT).consume()
        assert sql("SELECT count(*) FROM public.source_releases;") == "0"

        release = sql(
            """
            SELECT register_evidence_source(
                'fixture-corpus','https://example.test/source','source-1',repeat('a',64),
                jsonb_build_array(jsonb_build_object(
                    'evidence_id','fixture-passage','source_type','document','source_id','source-1',
                    'canonical_uri','https://example.test/source','source_version','1',
                    'original_text','Do not copy passage text into Memgraph.',
                    'content_hash',encode(sha256(convert_to(
                        'Do not copy passage text into Memgraph.','UTF8')),'hex')
                )), 'fixture-tenant'
            );
            """
        )

        sql(
            f"""
            UPDATE source_releases SET status='active', rights_status='licensed',
                approved_by='fixture approver', approved_at=now(), rights_basis_ref='license fixture'
            WHERE id='{release}';
            """
        )
        projector = GovernedMemgraphProjection(ProjectionClient(), driver)
        projector.verify_target()
        adapter = MemgraphEvidenceAdapter(driver, tenant_id="fixture-tenant")

        def claim():
            row = sql("SELECT to_jsonb(d) FROM claim_evidence_delivery('memgraph') AS d;")
            return json.loads(row) if row else None

        def complete(row):
            assert (
                sql(f"SELECT complete_evidence_delivery({row['id']},'{row['delivery_token']}');")
                == "t"
            )

        def drain():
            while row := claim():
                projector.apply(row)
                complete(row)

        drain()
        assert not adapter.discover_by_concepts(["Reflection"], raise_on_error=True)

        sql(
            """
            INSERT INTO evidence_graph_reviews
                (evidence_id, tenant_id, concept_id, concept_name, reviewer_id, review_ref, review_status)
            VALUES ('fixture-passage','fixture-tenant','reflection','Reflection',
                    '00000000-0000-0000-0000-000000000001','decision/reflection/1','approved'),
                   ('fixture-passage','fixture-tenant','attention','Attention',
                    '00000000-0000-0000-0000-000000000001','decision/attention/1','rejected');
            """
        )
        stale = claim()
        projector.apply(stale)
        projector.apply(stale)
        complete(stale)
        drain()

        [pointer] = adapter.discover_by_concepts(["Reflection"], raise_on_error=True)
        assert pointer.evidence_id == "fixture-passage"
        assert (
            pointer.provenance["paths"][0]["relationships"][0]["review_ref"]
            == "decision/reflection/1"
        )
        assert pointer.provenance["source_hash"] == "a" * 64
        assert pointer.text == ""
        assert not adapter.discover_by_concepts(["Attention"], raise_on_error=True)

        sql(
            "UPDATE evidence_graph_reviews SET review_status='rejected' WHERE concept_id='reflection';"
        )
        drain()
        assert not adapter.discover_by_concepts(["Reflection"], raise_on_error=True)

        sql(
            "UPDATE evidence_graph_reviews SET review_status='approved' WHERE concept_id='reflection';"
        )
        drain()
        assert adapter.discover_by_concepts(["Reflection"], raise_on_error=True)
        sql(f"SELECT withdraw_evidence_release('{release}', 'fixture withdrawal');")
        drain()
        assert not adapter.discover_by_concepts(["Reflection"], raise_on_error=True)
        with pytest.raises(ValueError, match="no current authorized projection snapshot"):
            projector.apply(stale)
