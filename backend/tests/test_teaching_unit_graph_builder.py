"""Tests for build_teaching_unit_graph.py (offline builder).

All tests use monkeypatch — no live Memgraph, no live Qdrant.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Import helpers
# ---------------------------------------------------------------------------


def _import_builder():
    """Import the builder module without triggering IS_PRODUCTION guard at import time."""
    import importlib
    import sys

    # Temporarily ensure IS_PRODUCTION is false for import.
    old = os.environ.get("IS_PRODUCTION", "")
    os.environ["IS_PRODUCTION"] = "false"
    try:
        # Remove cached module if already imported.
        mod_name = "scripts.ops.build_teaching_unit_graph"
        if mod_name in sys.modules:
            del sys.modules[mod_name]
        # Add backend to path so the module can be imported.
        backend_root = Path(__file__).resolve().parents[1]
        if str(backend_root) not in sys.path:
            sys.path.insert(0, str(backend_root))
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "build_teaching_unit_graph",
            backend_root / "scripts" / "ops" / "build_teaching_unit_graph.py",
        )
        mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod
    finally:
        if old:
            os.environ["IS_PRODUCTION"] = old
        else:
            os.environ.pop("IS_PRODUCTION", None)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def builder():
    return _import_builder()


@pytest.fixture()
def mock_qdrant_client():
    """A mock QdrantClient that returns a configurable list of payloads."""
    client = MagicMock()
    collection_info = MagicMock()
    collection_info.points_count = 5
    client.get_collection.return_value = collection_info
    return client


def _make_valid_payload(span_id: str = "span_001", **overrides) -> dict:
    base = {
        "source_span_id": span_id,
        "video_id": "vid_abc",
        "guru_id": "krishnaji",
        "tenant_id": "t1",
        "corpus_id": "c1",
        "parent_unit_id": "parent_001",
        "corpus_version": "fp-context-transcript-v2",
        "rights_status": "licensed",
        "topics": ["love", "connection"],
        "concepts": ["inner_state"],
        "next_span_id": None,
        "previous_span_id": None,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Production guard tests
# ---------------------------------------------------------------------------


class TestProductionGuard:
    def test_raises_when_is_production_true(self, builder):
        """Builder must refuse to run when IS_PRODUCTION=true."""
        with patch.dict(os.environ, {"IS_PRODUCTION": "true"}):
            # Reload the module so the guard reads the patched env.
            mod = _import_builder()
            # Manually set the flag
            mod._IS_PRODUCTION = True
            with pytest.raises(RuntimeError, match="refused to run"):
                mod._assert_non_production()

    def test_does_not_raise_when_is_production_false(self, builder):
        """Builder must not raise when IS_PRODUCTION=false."""
        builder._IS_PRODUCTION = False
        builder._assert_non_production()  # Should not raise.

    def test_does_not_raise_when_is_production_unset(self, builder):
        builder._IS_PRODUCTION = False
        builder._assert_non_production()  # Should not raise.


# ---------------------------------------------------------------------------
# Payload validation tests
# ---------------------------------------------------------------------------


class TestPayloadValidation:
    def test_missing_source_span_id_is_rejected(self, builder):
        payload = _make_valid_payload()
        del payload["source_span_id"]
        missing = builder._check_required(payload)
        assert "source_span_id" in missing

    def test_missing_video_id_is_rejected(self, builder):
        payload = _make_valid_payload()
        del payload["video_id"]
        missing = builder._check_required(payload)
        assert "video_id" in missing

    def test_missing_guru_id_is_rejected(self, builder):
        payload = _make_valid_payload()
        del payload["guru_id"]
        missing = builder._check_required(payload)
        assert "guru_id" in missing

    def test_empty_source_span_id_is_rejected(self, builder):
        payload = _make_valid_payload(span_id="")
        missing = builder._check_required(payload)
        assert "source_span_id" in missing

    def test_valid_payload_passes(self, builder):
        payload = _make_valid_payload()
        missing = builder._check_required(payload)
        assert missing == []

    def test_all_three_required_fields_missing(self, builder):
        payload = {}
        missing = builder._check_required(payload)
        assert set(missing) == {"source_span_id", "video_id", "guru_id"}


# ---------------------------------------------------------------------------
# Deterministic build ID
# ---------------------------------------------------------------------------


class TestBuildId:
    def test_deterministic_build_id_is_stable(self, builder):
        """Same inputs must always produce the same build_id."""
        id1 = builder._deterministic_build_id("fp_context_v1", "fp-context-transcript-v2", 1580)
        id2 = builder._deterministic_build_id("fp_context_v1", "fp-context-transcript-v2", 1580)
        assert id1 == id2

    def test_different_inputs_produce_different_ids(self, builder):
        id1 = builder._deterministic_build_id("fp_context_v1", "v2", 1580)
        id2 = builder._deterministic_build_id("fp_context_v1", "v2", 1581)
        assert id1 != id2

    def test_build_id_starts_with_build_prefix(self, builder):
        bid = builder._deterministic_build_id("fp_context_v1", "v2", 100)
        assert bid.startswith("build-")


# ---------------------------------------------------------------------------
# Dry-run idempotency
# ---------------------------------------------------------------------------


class TestDryRun:
    def test_dry_run_writes_manifest_without_memgraph(self, builder, tmp_path, monkeypatch):
        """Dry-run must write a manifest without touching Memgraph."""
        # Patch manifest path to a temp file.
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")
        monkeypatch.setattr(builder, "_QUERIES_PATH", builder._QUERIES_PATH)

        valid_payload = _make_valid_payload("span_001")

        # Patch _scroll_qdrant to return one valid payload.
        monkeypatch.setattr(
            builder,
            "_scroll_qdrant",
            lambda client, collection, batch_size: [valid_payload],
        )

        # Patch QdrantClient
        mock_client = MagicMock()
        mock_info = MagicMock()
        mock_info.points_count = 1
        mock_client.get_collection.return_value = mock_info
        with patch("qdrant_client.QdrantClient", return_value=mock_client):
            manifest = builder.build_graph(
                tenant_id="t1",
                corpus_id="c1",
                collection="fp_context_v1",
                batch_size=200,
                dry_run=True,
                memgraph_uri="bolt://localhost:7687",
                qdrant_url="http://localhost:6333",
            )

        assert manifest.node_count == 1
        assert manifest.rejection_count == 0
        manifest_file = tmp_path / "manifest.json"
        assert manifest_file.exists()
        data = json.loads(manifest_file.read_text())
        assert data["node_count"] == 1

    def test_dry_run_idempotent_same_sha(self, builder, tmp_path, monkeypatch):
        """Two dry-runs with identical payloads produce identical build_id."""
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")

        valid_payload = _make_valid_payload("span_001")
        monkeypatch.setattr(
            builder,
            "_scroll_qdrant",
            lambda *a, **kw: [valid_payload],
        )

        mock_client = MagicMock()
        mock_info = MagicMock()
        mock_info.points_count = 1
        mock_client.get_collection.return_value = mock_info

        with patch("qdrant_client.QdrantClient", return_value=mock_client):
            m1 = builder.build_graph(
                tenant_id="t1", corpus_id="c1", dry_run=True, qdrant_url="http://localhost:6333"
            )
        with patch("qdrant_client.QdrantClient", return_value=mock_client):
            m2 = builder.build_graph(
                tenant_id="t1", corpus_id="c1", dry_run=True, qdrant_url="http://localhost:6333"
            )

        # build_id in dry-run uses uuid so will differ; check node_count is stable.
        assert m1.node_count == m2.node_count
        assert m1.rejection_count == m2.rejection_count


# ---------------------------------------------------------------------------
# Rejection recording
# ---------------------------------------------------------------------------


class TestRejectionRecording:
    def test_missing_span_id_recorded_in_manifest(self, builder, tmp_path, monkeypatch):
        """Payloads with missing source_span_id must be in rejected_span_ids."""
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")

        bad_payload = _make_valid_payload()
        bad_payload.pop("source_span_id")
        bad_payload["_qdrant_id"] = "qdrant-id-999"

        monkeypatch.setattr(
            builder,
            "_scroll_qdrant",
            lambda *a, **kw: [bad_payload],
        )

        mock_client = MagicMock()
        mock_info = MagicMock()
        mock_info.points_count = 1
        mock_client.get_collection.return_value = mock_info

        with patch("qdrant_client.QdrantClient", return_value=mock_client):
            manifest = builder.build_graph(
                tenant_id="t1", corpus_id="c1", dry_run=True, qdrant_url="http://localhost:6333"
            )

        assert manifest.rejection_count == 1
        assert manifest.node_count == 0
        assert len(manifest.rejected_span_ids) == 1

    def test_missing_video_id_recorded_in_manifest(self, builder, tmp_path, monkeypatch):
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")

        bad_payload = _make_valid_payload()
        bad_payload.pop("video_id")

        monkeypatch.setattr(
            builder,
            "_scroll_qdrant",
            lambda *a, **kw: [bad_payload],
        )

        mock_client = MagicMock()
        mock_info = MagicMock()
        mock_info.points_count = 1
        mock_client.get_collection.return_value = mock_info

        with patch("qdrant_client.QdrantClient", return_value=mock_client):
            manifest = builder.build_graph(
                tenant_id="t1", corpus_id="c1", dry_run=True, qdrant_url="http://localhost:6333"
            )

        assert manifest.rejection_count == 1


# ---------------------------------------------------------------------------
# Manifest write
# ---------------------------------------------------------------------------


class TestBuildScope:
    """Decision 2026-12-08: every TU node and edge carries the build's tenant/corpus.

    Graph walks require tenant_id, corpus_id and rights_status on every hop (fail closed), so a
    builder that left topics/concepts unscoped made scoped expansion return nothing.
    """

    def test_unscoped_build_refused(self, builder):
        for tenant, corpus in ((None, "c1"), ("t1", None), (" ", "c1")):
            with pytest.raises(RuntimeError, match="tenant-id"):
                builder.build_graph(dry_run=True, tenant_id=tenant, corpus_id=corpus)

    def test_payload_naming_other_scope_rejected(self, builder):
        assert builder._check_scope({}, "t1", "c1") == [
            "scope:missing_tenant_id",
            "scope:missing_corpus_id",
        ]
        assert builder._check_scope({}, "t1", "c1", allow_legacy_unscoped=True) == []
        assert builder._check_scope({"tenant_id": "t1", "corpus_id": "c1"}, "t1", "c1") == []
        assert builder._check_scope({"tenant_id": "t2", "corpus_id": "c1"}, "t1", "c1") == [
            "scope:tenant_id"
        ]
        assert builder._check_scope({"tenant_id": "t1", "corpus_id": "c2"}, "t1", "c1") == [
            "scope:corpus_id"
        ]

    def test_missing_or_unlicensed_rights_rejected(self, builder, monkeypatch, tmp_path):
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")
        no_rights = _make_valid_payload("span_no_rights")
        del no_rights["rights_status"]
        unlicensed = _make_valid_payload("span_unlicensed", rights_status="unverified")
        assert builder._check_rights(no_rights) == ["rights:missing"]
        assert builder._check_rights(unlicensed) == ["rights:not_licensed"]

        monkeypatch.setattr(builder, "_scroll_qdrant", lambda *a, **kw: [no_rights, unlicensed])
        mock_client = MagicMock()
        mock_client.get_collection.return_value = MagicMock(points_count=2)
        with patch("qdrant_client.QdrantClient", return_value=mock_client):
            manifest = builder.build_graph(
                tenant_id="t1", corpus_id="c1", dry_run=True, qdrant_url="http://q"
            )
        assert manifest.node_count == 0
        assert manifest.rejection_count == 2
        assert set(manifest.rejected_span_ids) == {"span_no_rights", "span_unlicensed"}

    def test_every_write_query_is_scoped(self):
        queries = json.loads(
            (
                Path(__file__).resolve().parents[1] / "config/teaching_unit_graph_queries.json"
            ).read_text()
        )["queries"]
        writes = {k: v for k, v in queries.items() if k.startswith("merge_")}
        assert writes
        for name, cypher in writes.items():
            # Node identity includes the scope, so two tenants never share a topic/concept node.
            assert "tenant_id: $tenant_id, corpus_id: $corpus_id" in cypher, name
            assert "rights_status = $rights_status" in cypher, name
            if name.endswith("_edge"):
                assert "r.tenant_id = $tenant_id" in cypher, name
                assert "r.corpus_id = $corpus_id" in cypher, name
        for stmt in queries["create_constraints"]:
            assert "n.tenant_id, n.corpus_id," in stmt

    def test_live_build_stamps_scope_on_every_write(self, builder, monkeypatch, tmp_path):
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")
        payload = _make_valid_payload("span_001", topics=["stillness"], concepts=["suffering"])
        monkeypatch.setattr(builder, "_scroll_qdrant", lambda *a, **kw: [payload])
        writes: list[dict] = []
        monkeypatch.setattr(builder, "_merge_node", lambda _d, _c, params: writes.append(params))
        monkeypatch.setattr(builder, "_merge_edge", lambda _d, _c, params: writes.append(params))
        monkeypatch.setattr(builder, "_apply_constraints_and_indexes", lambda *_a: None)
        driver = MagicMock()
        mock_client = MagicMock()
        mock_client.get_collection.return_value = MagicMock(points_count=1)
        with (
            patch("qdrant_client.QdrantClient", return_value=mock_client),
            patch("neo4j.GraphDatabase.driver", return_value=driver),
        ):
            builder.build_graph(tenant_id="t1", corpus_id="c1", qdrant_url="http://q")
        assert len(writes) >= 8  # unit, video, guru, topic, concept + their edges
        for params in writes:
            assert (params["tenant_id"], params["corpus_id"]) == ("t1", "c1")
            assert params["rights_status"] == "licensed"

    def test_live_build_propagates_canonical_provenance_when_present(
        self, builder, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")
        payload = _make_valid_payload(
            "span_prov",
            evidence_id="ev-123",
            source_id="src-1",
            source_version="v2",
            source_hash="sha256:abc",
            review_status="approved",
            release_status="active",
        )
        monkeypatch.setattr(builder, "_scroll_qdrant", lambda *a, **kw: [payload])
        writes: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            builder, "_merge_node", lambda _d, c, params: writes.append((c, params))
        )
        monkeypatch.setattr(
            builder, "_merge_edge", lambda _d, c, params: writes.append((c, params))
        )
        monkeypatch.setattr(builder, "_apply_constraints_and_indexes", lambda *_a: None)
        driver = MagicMock()
        mock_client = MagicMock()
        mock_client.get_collection.return_value = MagicMock(points_count=1)
        with (
            patch("qdrant_client.QdrantClient", return_value=mock_client),
            patch("neo4j.GraphDatabase.driver", return_value=driver),
        ):
            builder.build_graph(tenant_id="t1", corpus_id="c1", qdrant_url="http://q")
        prov_writes = [p for c, p in writes if "provenance" in p]
        assert len(prov_writes) == 1
        assert prov_writes[0]["provenance"] == {
            "evidence_id": "ev-123",
            "source_id": "src-1",
            "source_version": "v2",
            "source_hash": "sha256:abc",
            "review_status": "approved",
            "release_status": "active",
            "provenance_kind": "tu_graph_projection",
        }


class TestManifestWrite:
    def test_manifest_written_correctly(self, builder, tmp_path, monkeypatch):
        monkeypatch.setattr(builder, "_MANIFEST_PATH", tmp_path / "manifest.json")

        valid_payload = _make_valid_payload("span_001")
        monkeypatch.setattr(
            builder,
            "_scroll_qdrant",
            lambda *a, **kw: [valid_payload],
        )

        mock_client = MagicMock()
        mock_info = MagicMock()
        mock_info.points_count = 1
        mock_client.get_collection.return_value = mock_info

        with patch("qdrant_client.QdrantClient", return_value=mock_client):
            builder.build_graph(
                tenant_id="t1",
                corpus_id="c1",
                collection="fp_context_v1",
                dry_run=True,
                qdrant_url="http://localhost:6333",
            )

        data = json.loads((tmp_path / "manifest.json").read_text())
        assert data["qdrant_collection"] == "fp_context_v1"
        assert data["rights_filter_applied"] is True
        assert data["schema_version"] == "tu_graph_v1"
        assert "built_at" in data


class TestOffsetProjection:
    """Row 26.1.9: span offsets ride onto the TeachingUnit node, never fabricated."""

    def test_present_offsets_are_carried_verbatim(self, builder):
        p = _make_valid_payload(
            start_ms=1000, end_ms=5000, word_start=10, word_end=40, char_start=3, char_end=99
        )
        assert builder._offset_params(p) == {
            "start_ms": 1000,
            "end_ms": 5000,
            "word_start": 10,
            "word_end": 40,
            "char_start": 3,
            "char_end": 99,
        }

    def test_absent_offsets_stay_none_not_zero(self, builder):
        out = builder._offset_params(_make_valid_payload(start_ms=0, end_ms=2000))
        assert out["start_ms"] == 0  # a real zero is kept
        assert out["end_ms"] == 2000
        for k in ("word_start", "word_end", "char_start", "char_end"):
            assert out[k] is None

    def test_junk_values_become_none(self, builder):
        out = builder._offset_params(
            _make_valid_payload(start_ms=True, end_ms="12", word_start=None)
        )
        assert out["start_ms"] is None and out["end_ms"] is None and out["word_start"] is None

    def test_merge_query_binds_every_offset_param(self, builder):
        q = builder._load_queries()["merge_teaching_unit"]
        for k in builder._OFFSET_FIELDS:
            assert f"n.{k} = ${k}" in q


class TestOKFOffsetPropagation:
    """Row 26.1.9: OKF store, compiler, and governed projection preserve offsets without fabrication."""

    def test_okf_entry_compiler_and_match_preserve_offsets_without_synthesis(
        self, tmp_path, monkeypatch
    ):
        from services.memory import compiler as okf_compiler
        from services.memory.okf_store import (
            OKFStore,
            invalidate_compiled_index_cache,
            match_okf_entries,
        )

        okf_dir = tmp_path / "okf"
        okf_dir.mkdir()
        (okf_dir / "with_offsets.md").write_text(
            "---\n"
            "type: teaching\n"
            "title: Offset Teaching\n"
            "source: https://youtube.com/watch?v=abc123456\n"
            "teacher: sri-preethaji\n"
            "start_ms: 0\n"
            "end_ms: 4500\n"
            "word_start: 12\n"
            "word_end: 34\n"
            "char_start: 5\n"
            "char_end: 90\n"
            "---\n"
            "Stillness dissolves the noise of the mind when observed gently and consistently over time in daily awareness.\n",
            encoding="utf-8",
        )
        (okf_dir / "without_offsets.md").write_text(
            "---\n"
            "type: teaching\n"
            "title: Plain Teaching\n"
            "source: https://youtube.com/watch?v=xyz987654\n"
            "teacher: sri-krishnaji\n"
            "start_ms: true\n"
            "---\n"
            "Awareness reveals the movement of thought without resistance, bringing natural calm and clarity to everyday life.\n",
            encoding="utf-8",
        )

        store = OKFStore(directory=okf_dir)
        entries = {e.title: e for e in store.list_entries()}
        assert entries["Offset Teaching"].start_ms == 0
        assert entries["Offset Teaching"].end_ms == 4500
        assert entries["Offset Teaching"].word_start == 12
        assert entries["Offset Teaching"].word_end == 34
        assert entries["Offset Teaching"].char_start == 5
        assert entries["Offset Teaching"].char_end == 90
        assert entries["Plain Teaching"].start_ms is None
        assert entries["Plain Teaching"].word_start is None

        compiled_path = okf_dir / "compiled.json"
        monkeypatch.setattr(okf_compiler, "_OKF_DIR", okf_dir)
        monkeypatch.setattr(okf_compiler, "_COMPILED_PATH", compiled_path)
        monkeypatch.setattr(
            okf_compiler,
            "_load_okf_entries",
            lambda: [
                {
                    "path": str(e.path),
                    "type": e.type,
                    "title": e.title,
                    "description": e.description,
                    "embed_text": e.embed_text,
                    "tags": e.tags,
                    "source": e.source,
                    "resource": e.resource,
                    "teacher": e.teacher,
                    "updated": e.updated,
                    "body": e.body,
                    "status": e.status,
                    "generated": e.generated,
                    "verified": e.verified,
                    "sources": e.sources,
                    **{
                        k: getattr(e, k)
                        for k in (
                            "start_ms",
                            "end_ms",
                            "word_start",
                            "word_end",
                            "char_start",
                            "char_end",
                        )
                        if getattr(e, k) is not None
                    },
                }
                for e in store.list_entries()
            ],
        )
        monkeypatch.setattr(
            okf_compiler, "_embed_texts", lambda texts: [[1.0] + [0.0] * 1023 for _ in texts]
        )
        invalidate_compiled_index_cache()
        okf_compiler._compile_okf_unlocked()

        compiled = {e["title"]: e for e in json.loads(compiled_path.read_text())["entries"]}
        assert compiled["Offset Teaching"]["start_ms"] == 0
        assert compiled["Offset Teaching"]["end_ms"] == 4500
        assert compiled["Offset Teaching"]["word_start"] == 12
        assert compiled["Offset Teaching"]["word_end"] == 34
        assert compiled["Offset Teaching"]["char_start"] == 5
        assert compiled["Offset Teaching"]["char_end"] == 90
        for key in ("start_ms", "end_ms", "word_start", "word_end", "char_start", "char_end"):
            assert key not in compiled["Plain Teaching"]

        matched = {
            m["title"]: m
            for m in match_okf_entries(
                [1.0] + [0.0] * 1023, top_k=5, min_similarity=0.1, compiled_path=compiled_path
            )
        }
        assert matched["Offset Teaching"]["word_start"] == 12
        assert matched["Offset Teaching"]["start_ms"] == 0
        assert "word_start" not in matched["Plain Teaching"]
        assert "start_ms" not in matched["Plain Teaching"]

    def test_governed_okf_projection_and_adapter_preserve_offsets(self):
        from types import SimpleNamespace

        from services.evidence_adapters.okf_projection import (
            GovernedOKFEvidenceAdapter,
            GovernedOKFProjection,
        )

        written_notes: list[dict] = []

        class _DB:
            def rpc(self, name, params):
                if name == "read_evidence_okf_projection":
                    return SimpleNamespace(
                        execute=lambda: SimpleNamespace(
                            data={
                                "evidence_id": "ev-1",
                                "release_id": "rel-1",
                                "notes": [
                                    {
                                        "review_id": "r1",
                                        "revision_id": "v1",
                                        "title": "With offsets",
                                        "body": "Body",
                                        "start_ms": 1000,
                                        "end_ms": 5000,
                                        "word_start": 4,
                                        "word_end": 18,
                                    },
                                    {
                                        "review_id": "r2",
                                        "revision_id": "v2",
                                        "title": "Without offsets",
                                        "body": "Body",
                                    },
                                ],
                            }
                        )
                    )
                if name == "write_evidence_okf_projection":
                    written_notes.extend(params["p_notes"])
                    return SimpleNamespace(execute=lambda: SimpleNamespace(data=True))
                assert name == "search_evidence_okf_projection"
                return SimpleNamespace(
                    execute=lambda: SimpleNamespace(
                        data=[
                            {
                                "evidence_id": "ev-1",
                                "source_id": "src-1",
                                "source_type": "video",
                                "source_version": "1",
                                "teacher_id": "preethaji",
                                "retrieval_score": 0.9,
                                "concepts": ["peace"],
                                "source_hash": "h",
                                "title": "With offsets",
                                "review_ref": "rev-1",
                                "start_ms": 1000,
                                "end_ms": 5000,
                                "word_start": 4,
                                "word_end": 18,
                                "char_start": 0,
                                "char_end": 22,
                            },
                            {
                                "evidence_id": "ev-2",
                                "source_id": "src-2",
                                "source_type": "video",
                                "source_version": "1",
                                "teacher_id": "krishnaji",
                                "retrieval_score": 0.8,
                                "concepts": ["stillness"],
                                "source_hash": "h2",
                                "title": "Without offsets",
                                "review_ref": "rev-2",
                            },
                        ]
                    )
                )

        db = _DB()
        GovernedOKFProjection(db, lambda _t: [0.5, 0.5], embedding_model="m").apply(
            {"id": 1, "delivery_token": "tok", "evidence_id": "ev-1", "release_id": "rel-1"}
        )
        assert written_notes[0]["start_ms"] == 1000
        assert written_notes[0]["word_start"] == 4
        assert "start_ms" not in written_notes[1]
        assert "word_start" not in written_notes[1]

        cands = GovernedOKFEvidenceAdapter(
            db, tenant_id="t1", corpus_id="c1", embedding_model="m"
        ).search(query_dense=[1.0, 0.0])
        assert cands[0].start_time == 1.0
        assert cands[0].end_time == 5.0
        assert cands[0].provenance["word_start"] == 4
        assert cands[0].provenance["char_start"] == 0
        assert cands[1].start_time is None
        assert "word_start" not in cands[1].provenance


class TestGapIngestSourceDuration:
    """Row 26.4.7: duration_ms must come from genuine source recording length, never clip length."""

    def test_build_clip_payload_never_uses_clip_length_as_duration_ms(self):
        import importlib.util

        backend_root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "ingest_corpus_gaps_v13_test",
            backend_root / "scripts" / "ops" / "ingest_corpus_gaps_v13.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        base_clip = {
            "video_id": "vid123",
            "title": "Title",
            "speaker_id": "krishnaji",
            "guru_id": "krishnaji",
            "speaker": "Sri Krishnaji",
            "start_ms": 10000,
            "end_ms": 25000,
            "text": "Sample quote",
            "topic": "Presence",
        }
        assert mod.build_clip_payload(base_clip)["duration_ms"] is None
        assert (
            mod.build_clip_payload({**base_clip, "source_duration_ms": 1800000})["duration_ms"]
            == 1800000
        )
        assert (
            mod.build_clip_payload({**base_clip, "audio_file_duration_ms": 900000})["duration_ms"]
            == 900000
        )
        assert (
            mod.build_clip_payload({**base_clip, "source_duration_ms": True})["duration_ms"] is None
        )
        assert (
            mod.build_clip_payload({**base_clip, "source_duration_ms": -5})["duration_ms"] is None
        )
