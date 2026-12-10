"""Tests for Task 5: shared evidence governance policy parity across chat, editorial, and FP."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def test_shared_governance_policy_rejects_stale_revoked_unlicensed_and_unattributed():
    from domain.evidence_contract import EvidenceCandidate
    from services.governed_evidence_policy import verify_candidate_governance

    hit = EvidenceCandidate(
        evidence_id="ev-1",
        source_id="src-1",
        source_url="https://example.org/watch?v=1",
        source_version="v2",
        teacher_id="preethaji",
        speaker_verified=True,
        text="Truth is clear.",
        content_hash="h1",
        retrieval_source="qdrant",
        rights_status="licensed",
    )
    stale_record = hit.model_copy(update={"source_version": "v1"})
    assert verify_candidate_governance(hit, None) == (False, "unregistered_or_stale")
    assert verify_candidate_governance(hit, stale_record) == (False, "unregistered_or_stale")

    unlicensed = hit.model_copy(update={"rights_status": "revoked"})
    assert verify_candidate_governance(hit, unlicensed) == (False, "scope_or_rights")

    unattributed = hit.model_copy(update={"teacher_id": "unattributed"})
    assert verify_candidate_governance(hit, unattributed) == (False, "scope_or_rights")

    unverified_speaker = hit.model_copy(update={"speaker_verified": False})
    assert verify_candidate_governance(hit, unverified_speaker, require_speaker_verified=True) == (
        False,
        "scope_or_rights",
    )
    assert verify_candidate_governance(hit, hit, require_speaker_verified=True) == (True, None)


@pytest.mark.asyncio
async def test_harness_and_filter_current_verbatim_clips_agree_on_revoked_evidence(monkeypatch):
    from app.config import settings
    from domain.evidence_contract import EvidenceCandidate
    from services.chat_evidence import filter_current_verbatim_clips
    from services.tenant_context import TenantContext
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    monkeypatch.setattr(settings, "first_person_canonical_adapter_enabled", True)

    active_record = EvidenceCandidate(
        evidence_id="ev-active",
        source_id="src-1",
        source_url="https://www.youtube.com/watch?v=abc123def45",
        source_version="v1",
        teacher_id="preethaji",
        speaker_verified=True,
        text="Stillness heals.",
        content_hash="h1",
        retrieval_source="canonical_registry",
        rights_status="licensed",
        start_time=10.0,
        end_time=20.0,
        provenance={"tenant_id": "oneness", "corpus_id": "askmukthiguru"},
    )

    async def fake_resolve(ids, **_kw):
        return {"ev-active": active_record} if "ev-active" in ids else {}

    monkeypatch.setattr("services.chat_evidence.resolve_active_candidates", fake_resolve)

    clips = [
        {
            "evidence_id": "ev-active",
            "source_id": "src-1",
            "source_url": "https://www.youtube.com/watch?v=abc123def45",
            "source_version": "v1",
            "teacher_id": "preethaji",
            "speaker": "Sri Preethaji",
            "speaker_verified": True,
            "verbatim_text": "Stillness heals.",
            "start_ms": 10000,
            "end_ms": 20000,
            "tenant_id": "oneness",
            "corpus_id": "askmukthiguru",
        },
        {
            "evidence_id": "ev-revoked",
            "source_id": "src-1",
            "source_url": "https://www.youtube.com/watch?v=abc123def45",
            "source_version": "v1",
            "teacher_id": "preethaji",
            "speaker": "Sri Preethaji",
            "speaker_verified": True,
            "verbatim_text": "Withdrawn clip.",
            "start_ms": 20000,
            "end_ms": 30000,
            "tenant_id": "oneness",
            "corpus_id": "askmukthiguru",
        },
    ]

    with TenantContext.scope("oneness", corpus_id="askmukthiguru"):
        kept_fp = await filter_current_verbatim_clips(
            clips, tenant_id="oneness", corpus_id="askmukthiguru"
        )
    assert [c["evidence_id"] for c in kept_fp] == ["ev-active"]

    revoked_candidate = active_record.model_copy(
        update={"evidence_id": "ev-revoked", "text": "Withdrawn clip."}
    )
    harness = UnifiedEvidenceHarness(
        qdrant_adapter=SimpleNamespace(search=lambda **_kw: [active_record, revoked_candidate]),
        resolve_candidates=lambda ids: {"ev-active": active_record} if "ev-active" in ids else {},
        config=HarnessConfig(graph_enabled=False, okf_enabled=False, require_speaker_verified=True),
    )
    pkg = harness.retrieve_and_verify(query="What is stillness?", query_dense=[1.0, 0.0])
    assert [ev.evidence_id for ev in pkg.evidence_items] == ["ev-active"]
    assert "ev-revoked:unregistered_or_stale" in pkg.rejected_stale_or_revoked
