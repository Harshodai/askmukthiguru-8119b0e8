"""Offline tests for disposable governed Qdrant shadow construction."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/ops/build_governed_qdrant_shadow.py"
SPEC = importlib.util.spec_from_file_location("build_governed_qdrant_shadow", SCRIPT)
assert SPEC and SPEC.loader
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def _row(**changes):
    row = {
        "evidence_id": "ev-1",
        "source_id": "src-1",
        "tenant_id": "tenant-1",
        "corpus_id": "corpus-1",
        "release_id": "rel-1",
        "source_version": "1",
        "release_version": 1,
        "release_checksum": "a" * 64,
        "content_checksum": "a" * 64,
        "content_hash": "b" * 64,
        "computed_content_hash": "b" * 64,
        "status": "active",
        "withdrawn_at": None,
        "rights_status": "licensed",
        "rights_basis_ref": "rights-ref",
        "approved_by": "reviewer",
        "approved_at": "now",
        "canonical_uri": "https://example.test/source",
        "source_url": "https://example.test/source",
        "verification_status": "verified",
        "latest_delivery_id": 43,
        "qdrant_outbox_watermark": 43,
        "latest_delivery_status": "completed",
        "source_type": "document",
        "source_title": "Source",
        "original_text": "Exact passage.",
        "start_time_ms": None,
        "end_time_ms": None,
        "page_number": 2,
        "chapter": "Chapter",
        "language": "en",
        "speaker_verified": True,
        "teacher_id": "teacher-1",
        "chunker_version": "adaptive_v1",
    }
    row.update(changes)
    return row


def _checkpoint(row):
    review_fingerprint = builder._speaker_review_fingerprint_for_build_row(row)
    release_fingerprint = builder._release_decision_fingerprint(row)
    return {
        "mode": "read_only_candidate_build_checkpoint",
        "target_collection": "governed_evidence_disposable_test",
        "tenant_id": row["tenant_id"],
        "corpus_id": row["corpus_id"],
        "qdrant_outbox_watermark": row["qdrant_outbox_watermark"],
        "expected_points": [
            {
                "point_id": builder.projection_point_id(row),
                "evidence_id": row["evidence_id"],
                "release_id": row["release_id"],
                "source_id": row["source_id"],
                "source_version": row["source_version"],
                "release_checksum": row["release_checksum"],
                "content_hash": row["content_hash"],
                "chunker_version": row["chunker_version"],
                "speaker_verified": row["speaker_verified"],
                "speaker_review_fingerprint": review_fingerprint,
                "release_decision_fingerprint": release_fingerprint,
            }
        ],
        "qdrant_schema_plan": {"vectors": {"passage_dense": {"size": 3}}},
    }


def _build_shadow(**kwargs):
    kwargs["manifest_identity"] = builder._build_manifest_identity(
        kwargs["checkpoint"], kwargs["rows"], kwargs["collection"]
    )
    return builder.build_shadow(**kwargs)


class FakeQdrant:
    def __init__(self):
        self.points = []
        self.indexes = []
        self.collection = None

    def create_collection(self, **kwargs):
        self.collection = kwargs

    def get_collections(self):
        return (
            SimpleNamespace(collections=[SimpleNamespace(name="governed_evidence_disposable_test")])
            if self.collection
            else SimpleNamespace(collections=[])
        )

    def get_collection(self, **kwargs):
        return SimpleNamespace(
            config=SimpleNamespace(
                metadata=self.collection.get("metadata"),
                params=SimpleNamespace(vectors=self.collection.get("vectors_config")),
            ),
            payload_schema={},
        )

    def create_payload_index(self, **kwargs):
        self.indexes.append(kwargs)

    def upsert(self, **kwargs):
        for point in kwargs["points"]:
            vector = point.vector["passage_dense"]
            norm = sum(component * component for component in vector) ** 0.5
            point.vector = {"passage_dense": [component / norm for component in vector]}
            self.points.append(point)

    def count(self, **kwargs):
        return SimpleNamespace(count=len(self.points))

    def scroll(self, **kwargs):
        return self.points, None


def test_shadow_build_matches_worker_scope_id_and_real_delivery_fence():
    qdrant = FakeQdrant()
    row = _row()
    checkpoint = _checkpoint(row)
    result = _build_shadow(
        rows=[row],
        qdrant=qdrant,
        collection="governed_evidence_disposable_test",
        dimension=3,
        embed=lambda _text: [1.0, 0.0, 0.0],
        checkpoint=checkpoint,
    )
    point = qdrant.points[0]
    assert point.payload["projection_delivery_id"] == 43
    assert point.payload["verbatim_text"] == "Exact passage."
    assert point.payload["domain_rights_status"] == "licensed"
    assert point.vector == {"passage_dense": [1.0, 0.0, 0.0]}
    assert result["points"] == 1 and result["cutover_performed"] is False


@pytest.mark.parametrize("target", ["governed_evidence_live", "ordinary_collection"])
def test_shadow_refuses_non_disposable_target(target):
    with pytest.raises(builder.ReleasePlanError, match="disposable"):
        _build_shadow(
            rows=[_row()],
            qdrant=FakeQdrant(),
            collection=target,
            dimension=3,
            embed=lambda _text: [1.0, 0.0, 0.0],
            checkpoint=_checkpoint(_row()),
        )


def test_shadow_refuses_missing_real_delivery_fence():
    row = _row(latest_delivery_id=None)
    with pytest.raises(builder.ReleasePlanError, match="real completed"):
        _build_shadow(
            rows=[row],
            qdrant=FakeQdrant(),
            collection="governed_evidence_disposable_test",
            dimension=3,
            embed=lambda _text: [1.0, 0.0, 0.0],
            checkpoint=_checkpoint(_row()),
        )


@pytest.mark.parametrize("speaker_verified", ["false", 0, None])
def test_shadow_refuses_non_boolean_speaker_verification(speaker_verified):
    with pytest.raises(builder.ReleasePlanError, match="must be a boolean"):
        builder._validate_rows([_row(speaker_verified=speaker_verified)], "tenant-1", "corpus-1")


@pytest.mark.parametrize("chunker_version", ["", "legacy", "proposition_v1"])
def test_shadow_refuses_unknown_chunker_version(chunker_version):
    with pytest.raises(builder.ReleasePlanError, match="declared algorithms or unknown_legacy"):
        builder._validate_rows([_row(chunker_version=chunker_version)], "tenant-1", "corpus-1")


def test_shadow_refuses_embedding_dimension_mismatch():
    with pytest.raises(builder.ReleasePlanError, match="dimension"):
        _build_shadow(
            rows=[_row()],
            qdrant=FakeQdrant(),
            collection="governed_evidence_disposable_test",
            dimension=3,
            embed=lambda _text: [1.0],
            checkpoint=_checkpoint(_row()),
        )


@pytest.mark.parametrize(
    "vector", [[0.0, 0.0, 0.0], [float("nan"), 0.0, 1.0], [float("inf"), 0.0, 1.0]]
)
def test_shadow_refuses_zero_or_non_finite_vectors(vector):
    with pytest.raises(builder.ReleasePlanError, match="non-zero|non-finite"):
        _build_shadow(
            rows=[_row()],
            qdrant=FakeQdrant(),
            collection="governed_evidence_disposable_test",
            dimension=3,
            embed=lambda _text: vector,
            checkpoint=_checkpoint(_row()),
        )


@pytest.mark.parametrize("field", ["speaker_review_fingerprint", "release_decision_fingerprint"])
def test_checkpoint_binds_release_and_speaker_decisions(field):
    row = _row()
    checkpoint = _checkpoint(row)
    checkpoint["expected_points"][0][field] = "stale"
    with pytest.raises(builder.ReleasePlanError, match="differs from planner checkpoint"):
        builder.validate_checkpoint(checkpoint, [row], "governed_evidence_disposable_test")


def test_checkpoint_binds_embedding_dimension():
    row = _row()
    with pytest.raises(builder.ReleasePlanError, match="dimension"):
        builder.validate_checkpoint(_checkpoint(row), [row], "governed_evidence_disposable_test", 4)


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_id", "source-2"),
        ("source_version", "2"),
        ("release_checksum", "c" * 64),
        ("chunker_version", "semantic_v1"),
        ("speaker_verified", False),
    ],
)
def test_checkpoint_binds_source_version_and_chunker_contract(field, value):
    row = _row()
    with pytest.raises(builder.ReleasePlanError, match="differs from planner checkpoint"):
        builder.validate_checkpoint(
            _checkpoint(row),
            [_row(**{field: value})],
            "governed_evidence_disposable_test",
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_title", "Changed title"),
        ("source_url", "https://example.test/changed"),
        ("start_time_ms", 1000),
        ("end_time_ms", 2000),
        ("page_number", 9),
        ("chapter", "Changed chapter"),
        ("language", "hi"),
    ],
)
def test_source_fingerprint_binds_all_projected_payload_fields(field, value):
    assert builder._source_fingerprint([_row()]) != builder._source_fingerprint(
        [_row(**{field: value})]
    )


def test_unknown_legacy_chunker_version_is_explicitly_allowed():
    builder._validate_rows([_row(chunker_version="unknown_legacy")], "tenant-1", "corpus-1")


def test_cli_refuses_encoder_contract_drift_before_reading_registry(monkeypatch, tmp_path, capsys):
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps({"index_contract": {"dense_dimension": 3}}))
    monkeypatch.setenv("LOCAL_CANONICAL_EVIDENCE_DSN", "host=127.0.0.1")
    monkeypatch.setenv("LOCAL_QDRANT_URL", "http://127.0.0.1:6333")
    monkeypatch.setattr(
        builder, "load_build_snapshot", lambda *_: pytest.fail("registry must not be read")
    )

    result = builder.main(
        [
            "--tenant",
            "fixture",
            "--corpus",
            "fixture",
            "--dimension",
            "3",
            "--target-collection",
            "governed_evidence_disposable_test",
            "--checkpoint",
            str(checkpoint),
        ]
    )

    assert result == 2
    assert "configuration differs from checkpoint" in capsys.readouterr().err


def test_resume_refuses_existing_unmanifested_point():
    row = _row()
    qdrant = FakeQdrant()
    qdrant.create_collection(collection_name="governed_evidence_disposable_test")
    qdrant.points.append(SimpleNamespace(id="unexpected", payload={}, vector={}))
    with pytest.raises(builder.ReleasePlanError, match="build manifest"):
        _build_shadow(
            rows=[row],
            qdrant=qdrant,
            collection="governed_evidence_disposable_test",
            dimension=3,
            embed=lambda _text: [3.0, 0.0, 0.0],
            checkpoint=_checkpoint(row),
            resume=True,
        )


def test_manifest_bound_resume_verifies_existing_normalized_point():
    row = _row()
    qdrant = FakeQdrant()
    result = _build_shadow(
        rows=[row],
        qdrant=qdrant,
        collection="governed_evidence_disposable_test",
        dimension=3,
        embed=lambda _text: [4.0, 0.0, 0.0],
        checkpoint=_checkpoint(row),
    )
    resumed = _build_shadow(
        rows=[row],
        qdrant=qdrant,
        collection="governed_evidence_disposable_test",
        dimension=3,
        embed=lambda _text: [4.0, 0.0, 0.0],
        checkpoint=_checkpoint(row),
        resume=True,
    )
    assert resumed["point_ids_sha256"] == result["point_ids_sha256"]
    assert resumed["collection_fingerprint"] == result["collection_fingerprint"]
    assert result["collection_fingerprint"]["ids_sha256"] == result["point_ids_sha256"]
    assert len(result["collection_fingerprint"]["points_sha256"]) == 64
    assert (result["tenant_id"], result["corpus_id"]) == (row["tenant_id"], row["corpus_id"])
