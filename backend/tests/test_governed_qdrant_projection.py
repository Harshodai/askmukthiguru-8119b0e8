"""Test canonical projection and scoped discovery on disposable Qdrant and PostgreSQL."""

import json
import os
import subprocess
from contextlib import closing
from types import SimpleNamespace
from uuid import UUID

import pytest
from qdrant_client import QdrantClient, models

from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection
from services.evidence_governance import EvidenceGovernanceStore


def test_governed_discovery_requires_tenant_and_corpus():
    with pytest.raises(ValueError, match="explicit tenant and corpus"):
        QdrantEvidenceAdapter(None, "governed_evidence_fixture")


def test_projection_refuses_changed_text_after_embedding_and_preserves_withdrawal():
    from unittest.mock import MagicMock

    delivery = {"id": 4, "delivery_token": "token", "evidence_id": "e1", "release_id": "r1"}
    base = {"evidence_id": "e1", "release_id": "r1", "tenant_id": "t1", "corpus_id": "c1"}
    first = {**base, "candidate": {"text": "old text"}}
    changed = {**base, "candidate": {"text": "corrected text"}}
    withdrawn = {**base, "candidate": None}
    qdrant = MagicMock()
    qdrant.get_aliases.return_value.aliases = []
    canonical = MagicMock()
    embed = MagicMock(return_value=[1.0, 0.0])
    projection = GovernedQdrantProjection(canonical, qdrant, "governed_evidence_test", embed)
    canonical.rpc.return_value.execute.side_effect = [
        SimpleNamespace(data=first),
        SimpleNamespace(data=changed),
    ]
    with pytest.raises(ValueError, match="text changed during embedding"):
        projection.apply(delivery)
    embed.assert_called_once_with("old text")
    qdrant.upsert.assert_not_called()

    canonical.rpc.return_value.execute.side_effect = [
        SimpleNamespace(data=first),
        SimpleNamespace(data=withdrawn),
    ]
    projection.apply(delivery)
    tombstone = qdrant.upsert.call_args.kwargs["points"][0]
    assert not tombstone.vector
    assert tombstone.payload["domain_rights_status"] == "unverified"
    assert "verbatim_text" not in tombstone.payload


def test_qdrant_projection_is_scoped_replayable_and_revocable():
    dsn = os.environ.get("GOVERNED_QDRANT_TEST_PG_DSN")
    port = os.environ.get("GOVERNED_QDRANT_TEST_PORT")
    if not dsn or not port:
        pytest.skip("Requires disposable PostgreSQL migrations and a disposable Qdrant port")

    def sql(query, **variables):
        assignments = [
            arg for name, value in variables.items() for arg in ("-v", f"{name}={value}")
        ]
        return subprocess.run(
            ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", *assignments, dsn],
            input=query,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    class PostgrestFixture:
        """Drive the production RPCs in PostgreSQL using the serving role."""

        def rpc(self, name, params):
            variables = {}
            if name == "claim_evidence_delivery":
                assert params["p_store"] == "qdrant"
                variables["lease"] = int(params["p_lease_seconds"])
                query = (
                    "SELECT coalesce(jsonb_agg(to_jsonb(d)), '[]'::jsonb)"
                    " FROM claim_evidence_delivery('qdrant',:'lease'::integer) d;"
                )
            else:
                variables = {"row": int(params["p_id"]), "token": UUID(params["p_token"])}
                if name == "read_evidence_qdrant_projection":
                    query = (
                        "SELECT coalesce(read_evidence_qdrant_projection(:'row'::bigint,:'token'::uuid),"
                        "'null'::jsonb);"
                    )
                elif name == "complete_evidence_delivery":
                    query = "SELECT to_jsonb(complete_evidence_delivery(:'row'::bigint,:'token'::uuid));"
                else:
                    assert name == "fail_evidence_delivery"
                    assert params["p_error"] == "RuntimeError"
                    query = "SELECT to_jsonb(fail_evidence_delivery(:'row'::bigint,:'token'::uuid,'RuntimeError'));"
            return SimpleNamespace(
                execute=lambda: SimpleNamespace(
                    data=json.loads(sql("SET ROLE service_role;\n" + query, **variables))
                )
            )

    assert sql("SELECT count(*) FROM public.source_releases;") == "0"
    release = sql(
        """
        SELECT register_evidence_source(
            'fixture-corpus','https://example.test/doc','fixture-source',repeat('a',64),
            jsonb_build_array(jsonb_build_object(
                'evidence_id','fixture-passage','source_type','document','source_id','fixture-source',
                'canonical_uri','https://example.test/doc','source_version','1',
                'original_text','  Retain exact whitespace.  ',
                'content_hash',encode(sha256(convert_to('  Retain exact whitespace.  ','UTF8')),'hex')
            )), 'fixture-tenant'
        );
        """
    )
    sql(
        """
        UPDATE source_releases SET status='active', rights_status='licensed',
            approved_by='fixture approver', approved_at=now(), rights_basis_ref='fixture license'
        WHERE id=:'release'::uuid;
        """,
        release=release,
    )
    collection = "governed_evidence_fixture"
    with closing(QdrantClient(url=f"http://127.0.0.1:{int(port)}")) as qdrant:
        assert not qdrant.get_collections().collections
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(size=3, distance=models.Distance.COSINE)
            },
        )
        client = PostgrestFixture()
        outbox = EvidenceGovernanceStore(client)
        projection = GovernedQdrantProjection(client, qdrant, collection, lambda _: [1.0, 0.0, 0.0])

        def fail_after_apply(delivery):
            projection.apply(delivery)
            raise RuntimeError("Synthetic crash after remote write")

        with pytest.raises(RuntimeError, match="Synthetic crash"):
            outbox.dispatch_one("qdrant", fail_after_apply)
        while outbox.dispatch_one("qdrant", projection.apply):
            pass
        assert qdrant.count(collection, exact=True).count == 1

        reader = QdrantEvidenceAdapter(
            qdrant, collection, tenant_id="fixture-tenant", corpus_id="fixture-corpus"
        )
        [candidate] = reader.search(query_dense=[1.0, 0.0, 0.0], raise_on_error=True)
        assert candidate.text == "  Retain exact whitespace.  "
        assert candidate.evidence_id == "fixture-passage"
        assert candidate.source_id == "fixture-source"
        assert candidate.source_url == "https://example.test/doc"
        assert candidate.source_version == "1"
        assert "fixture-passage" in reader.fetch_by_ids(["fixture-passage"])
        for tenant, corpus in [("other", "fixture-corpus"), ("fixture-tenant", "other")]:
            other = QdrantEvidenceAdapter(qdrant, collection, tenant_id=tenant, corpus_id=corpus)
            assert not other.search(query_dense=[1.0, 0.0, 0.0], raise_on_error=True)
            assert not other.fetch_by_ids(["fixture-passage"])

        sql(
            "SELECT withdraw_evidence_release(:'release'::uuid, 'fixture withdrawal');",
            release=release,
        )
        while outbox.dispatch_one("qdrant", projection.apply):
            pass
        assert not reader.search(query_dense=[1.0, 0.0, 0.0], raise_on_error=True)
        assert not reader.fetch_by_ids(["fixture-passage"])
        [tombstone], _ = qdrant.scroll(collection, with_payload=True, with_vectors=True)
        assert "verbatim_text" not in tombstone.payload
        assert not tombstone.vector
