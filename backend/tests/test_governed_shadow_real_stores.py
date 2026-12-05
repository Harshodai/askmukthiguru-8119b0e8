"""Opt-in acceptance test against empty disposable PostgreSQL and Qdrant stores."""

import importlib.util
import json
import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from qdrant_client import QdrantClient, models

from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection
from services.evidence_governance import EvidenceGovernanceStore


def test_shadow_resume_correction_and_withdrawal_on_real_stores(tmp_path, monkeypatch, capsys):
    dsn = os.environ.get("GOVERNED_SHADOW_TEST_PG_DSN")
    port = os.environ.get("GOVERNED_SHADOW_TEST_QDRANT_PORT")
    if not dsn or not port:
        pytest.skip("Requires empty disposable PostgreSQL and Qdrant stores")

    script = Path(__file__).parents[2] / "scripts/ops/build_governed_qdrant_shadow.py"
    spec = importlib.util.spec_from_file_location("build_governed_shadow_acceptance", script)
    assert spec and spec.loader
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    # Refuse non-loopback databases before issuing any SQL or creating a collection.
    builder._local_pg_params(dsn)
    import psycopg

    def sql(query, params=(), *, service=False):
        with psycopg.connect(dsn, autocommit=True) as connection:
            with connection.cursor() as cursor:
                if service:
                    cursor.execute("SET ROLE service_role")
                cursor.execute(query, params)
                return cursor.fetchone()[0] if cursor.description else None

    class Client:
        def rpc(self, name, params):
            if name == "claim_evidence_delivery":
                query = (
                    "SELECT coalesce(jsonb_agg(to_jsonb(d)), '[]'::jsonb) "
                    "FROM claim_evidence_delivery('qdrant',%s) d;"
                )
                values = (int(params["p_lease_seconds"]),)
            else:
                row, token = int(params["p_id"]), UUID(params["p_token"])
                values = (row, token)
                if name == "read_evidence_qdrant_projection":
                    query = "SELECT read_evidence_qdrant_projection(%s,%s);"
                elif name == "complete_evidence_delivery":
                    query = "SELECT complete_evidence_delivery(%s,%s);"
                else:
                    assert name == "fail_evidence_delivery"
                    query = "SELECT fail_evidence_delivery(%s,%s,'RuntimeError');"
            return SimpleNamespace(
                execute=lambda: SimpleNamespace(data=sql(query, values, service=True))
            )

    from app.config import settings
    from app.index_fingerprint import build_index_fingerprint
    from services import embedding_service

    real_encoder = os.environ.get("GOVERNED_SHADOW_TEST_REAL_ENCODER") == "1"
    dimension = settings.embedding_dimension if real_encoder else 2

    def fixture_embed(_):
        return [3.0, 4.0]

    embed = (
        embedding_service.get_embedding_service().encode_single if real_encoder else fixture_embed
    )

    assert sql("SELECT count(*) FROM public.source_releases;") == 0
    with closing(QdrantClient(url=f"http://127.0.0.1:{int(port)}")) as qdrant:
        assert not qdrant.get_collections().collections
        baseline, target = (
            "governed_evidence_disposable_baseline",
            "governed_evidence_disposable_shadow",
        )
        qdrant.create_collection(
            baseline,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=dimension, distance=models.Distance.COSINE
                )
            },
        )
        client = Client()
        outbox = EvidenceGovernanceStore(client)

        def register(
            version,
            checksum,
            passages,
            *,
            source="fixture-source",
            tenant="fixture-tenant",
            teacher="teacher-a",
        ):
            uri = f"https://example.test/{source}"
            import hashlib

            spans = [
                {
                    "evidence_id": evidence,
                    "source_type": "document",
                    "source_id": source,
                    "canonical_uri": uri,
                    "source_version": str(version),
                    "original_text": text,
                    "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                }
                for evidence, text in passages
            ]
            release = sql(
                "SELECT register_evidence_source('fixture-corpus',%s,%s,%s,%s::jsonb,%s);",
                (uri, source, checksum * 64, json.dumps(spans), tenant),
            )
            sql(
                "UPDATE source_releases SET rights_status='licensed', rights_basis_ref='fixture license' WHERE id=%s;",
                (release,),
            )
            sql("SELECT approve_source_release(%s,'fixture reviewer');", (release,))
            sql("SELECT activate_source_release(%s);", (release,))
            for evidence, _ in passages:
                sql(
                    "INSERT INTO evidence_speaker_reviews(evidence_id,teacher_id,reviewer_id,evidence_ref)"
                    " VALUES (%s,%s,'00000000-0000-4000-8000-000000000001','synthetic fixture');",
                    (evidence, teacher),
                )
            return release

        register(1, "a", [("old-1", "Old first passage."), ("old-2", "Old second passage.")])
        register(
            1,
            "c",
            [("other-1", "Second teacher passage.")],
            source="fixture-other",
            teacher="teacher-b",
        )
        register(
            1,
            "d",
            [("foreign-1", "Foreign tenant passage.")],
            source="fixture-foreign",
            tenant="foreign-tenant",
            teacher="teacher-c",
        )
        baseline_projection = GovernedQdrantProjection(client, qdrant, baseline, embed)
        while outbox.dispatch_one("qdrant", baseline_projection.apply):
            pass
        from plan_governed_qdrant_release import build_checkpoint, load_registry_snapshot

        registry, watermark = load_registry_snapshot(dsn, "fixture-tenant", "fixture-corpus")
        checkpoint = build_checkpoint(
            rows=registry,
            tenant="fixture-tenant",
            corpus="fixture-corpus",
            target=target,
            active_collection=baseline,
            collections={baseline},
            aliases=set(),
            dense_dimension=dimension,
            index_contract=build_index_fingerprint(
                settings, collection=target, corpus_version="fixture-corpus:candidate"
            ).published_payload(),
            outbox_watermark=watermark,
        )

        class InterruptedClient(QdrantClient):
            def upsert(self, **kwargs):
                super().upsert(**{**kwargs, "points": kwargs["points"][:1]})
                raise RuntimeError("fixture interruption")

        checkpoint_path = tmp_path / "checkpoint.json"
        checkpoint_path.write_text(json.dumps(checkpoint), encoding="utf-8")
        args = [
            "--tenant",
            "fixture-tenant",
            "--corpus",
            "fixture-corpus",
            "--target-collection",
            target,
            "--dimension",
            str(dimension),
            "--checkpoint",
            str(checkpoint_path),
        ]
        monkeypatch.setenv("LOCAL_CANONICAL_EVIDENCE_DSN", dsn)
        monkeypatch.setenv("LOCAL_QDRANT_URL", f"http://127.0.0.1:{int(port)}")
        if not real_encoder:
            monkeypatch.setattr(
                embedding_service,
                "get_embedding_service",
                lambda: SimpleNamespace(encode_single=embed),
            )
        with monkeypatch.context() as interrupted:
            interrupted.setattr("qdrant_client.QdrantClient", InterruptedClient)
            assert builder.main(args) == 2
        assert "RuntimeError" in capsys.readouterr().err
        assert qdrant.count(target, exact=True).count == 1
        assert builder.main([*args, "--resume"]) == 0
        assert json.loads(capsys.readouterr().out)["points"] == 3
        points, _ = qdrant.scroll(target, with_vectors=True, with_payload=True)
        assert {point.payload["evidence_id"]: point.payload["guru_id"] for point in points} == {
            "old-1": "teacher-a",
            "old-2": "teacher-a",
            "other-1": "teacher-b",
        }
        for point in points:
            vector = point.vector["passage_dense"]
            assert len(vector) == dimension
            assert sum(value * value for value in vector) == pytest.approx(1.0, abs=1e-5)
            if not real_encoder:
                assert vector == pytest.approx([0.6, 0.8])

        race_target = "governed_evidence_disposable_race"
        race_checkpoint = {**checkpoint, "target_collection": race_target}
        rows = builder.load_build_snapshot(dsn, "fixture-tenant", "fixture-corpus")
        raced_point_id = builder.projection_point_id(rows[0])

        class ConcurrentDeliveryClient:
            def __getattr__(self, name):
                return getattr(qdrant, name)

            def upsert(self, **kwargs):
                qdrant.upsert(
                    collection_name=race_target,
                    points=[
                        models.PointStruct(
                            id=raced_point_id,
                            vector={},
                            payload={"domain_rights_status": "revoked"},
                        )
                    ],
                    wait=True,
                )
                return qdrant.upsert(**kwargs)

        with pytest.raises(builder.ReleasePlanError, match="payload/vector differs"):
            builder.build_shadow(
                rows=rows,
                qdrant=ConcurrentDeliveryClient(),
                collection=race_target,
                dimension=dimension,
                embed=embed,
                checkpoint=race_checkpoint,
                manifest_identity=builder._build_manifest_identity(
                    race_checkpoint, rows, race_target
                ),
            )
        [tombstone] = qdrant.retrieve(race_target, [raced_point_id], with_vectors=True)
        assert tombstone.payload == {"domain_rights_status": "revoked"}
        assert not tombstone.vector

        projection = GovernedQdrantProjection(client, qdrant, target, embed)
        reader = QdrantEvidenceAdapter(
            qdrant, target, tenant_id="fixture-tenant", corpus_id="fixture-corpus"
        )
        corrected_release = register(2, "b", [("corrected-1", "Corrected passage.")])
        while outbox.dispatch_one("qdrant", projection.apply):
            pass
        assert not reader.fetch_by_ids(["old-1", "old-2"])
        assert reader.fetch_by_ids(["corrected-1"])["corrected-1"].text == "Corrected passage."
        sql("SELECT withdraw_evidence_release(%s, 'fixture withdrawal');", (corrected_release,))
        while outbox.dispatch_one("qdrant", projection.apply):
            pass
        assert not reader.fetch_by_ids(["old-1", "old-2", "corrected-1"])
        points, _ = qdrant.scroll(target, with_vectors=True, with_payload=True)
        surviving = reader.fetch_by_ids(["other-1", "foreign-1"])
        assert surviving["other-1"].text == "Second teacher passage."
        assert {item.text for item in surviving.values()} == {"Second teacher passage."}
        assert all(
            "verbatim_text" not in point.payload and not point.vector
            for point in points
            if point.payload["evidence_id"] != "other-1"
        )
