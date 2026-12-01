"""Unit coverage for the read-only governed Qdrant release planner."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


_SCRIPT = Path(__file__).parents[2] / "scripts/ops/plan_governed_qdrant_release.py"
_SPEC = importlib.util.spec_from_file_location("plan_governed_qdrant_release", _SCRIPT)
assert _SPEC and _SPEC.loader
_planner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_planner)


def _row(**overrides):
    row = {
        "evidence_id": "e1",
        "source_id": "source-1",
        "tenant_id": "tenant-1",
        "corpus_id": "corpus-1",
        "source_version": "v1",
        "release_version": "v1",
        "content_hash": "hash-1",
        "computed_content_hash": "hash-1",
        "release_checksum": "checksum-1",
        "content_checksum": "checksum-1",
        "release_id": "release-1",
        "chunker_version": "adaptive_v1",
        "canonical_uri": "https://example.test/source-1",
        "source_url": "https://example.test/source-1",
        "verification_status": "verified",
        "status": "active",
        "withdrawn_at": None,
        "rights_status": "licensed",
        "rights_basis_ref": "license-1",
        "approved_by": "owner-1",
        "approved_at": "2026-12-01T00:00:00Z",
        "speaker_verified": True,
        "teacher_id": "guru-1",
        "reviewer_id": "reviewer-1",
        "evidence_ref": "review-1",
        "reviewed_at": "2026-12-01T00:00:00Z",
    }
    row.update(overrides)
    return row


def test_checkpoint_binds_review_state_and_outbox_watermark():
    checkpoint = _planner.build_checkpoint(
        rows=[_row()],
        tenant="tenant-1",
        corpus="corpus-1",
        target="governed_evidence_candidate",
        active_collection="governed_evidence_active",
        collections=set(),
        aliases=set(),
        dense_dimension=3,
        index_contract={"model": "fixture"},
        outbox_watermark=17,
    )

    assert checkpoint["qdrant_outbox_watermark"] == 17
    assert len(checkpoint["speaker_review_state_sha256"]) == 64
    assert checkpoint["expected_points"][0]["speaker_review_fingerprint"]
    assert checkpoint["canonical_snapshot_sha256"]


def test_checkpoint_excludes_resolver_ineligible_rows():
    for field, value in (
        ("canonical_uri", "https://example.test/other"),
        ("verification_status", "quarantined"),
        ("release_checksum", "different"),
        ("content_hash", "different"),
    ):
        with pytest.raises(_planner.ReleasePlanError, match="no active, licensed"):
            _planner.build_checkpoint(
                rows=[_row(**{field: value})],
                tenant="tenant-1",
                corpus="corpus-1",
                target="governed_evidence_candidate",
                active_collection="governed_evidence_active",
                collections=set(),
                aliases=set(),
                dense_dimension=3,
                index_contract={"model": "fixture"},
                outbox_watermark=0,
            )
