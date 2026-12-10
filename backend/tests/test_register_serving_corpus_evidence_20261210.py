"""register_serving_corpus_evidence: dry-run mapping, refusals, and apply guards (fake payloads only)."""

from __future__ import annotations

import hashlib
from unittest.mock import Mock, patch

import pytest

from domain.first_person_context import make_source_span_id
from scripts.ops import register_serving_corpus_evidence as mod

TEXT = "A source-backed teacher passage, complete and verbatim."
H = hashlib.sha256(TEXT.encode()).hexdigest()


def _payload(**over):
    p = {
        "record_type": "retrieval_child",
        "schema_version": "fp-context-v1",
        "corpus_version": "cv",
        "guru_id": "preethaji",
        "video_id": "abcde123456",
        "source_asset_id": "abcde123456",
        "source_span_id": make_source_span_id(
            guru_id="preethaji",
            video_id="abcde123456",
            corpus_version="cv",
            word_start=1,
            word_end=9,
            transcript_hash=H,
        ),
        "parent_unit_id": "p",
        "turn_id": "t",
        "turn_index": 0,
        "source_span_index": 0,
        "start_ms": 1000,
        "end_ms": 4000,
        "word_start": 1,
        "word_end": 9,
        "speaker_id": "preethaji",
        "speaker_role": "guru",
        "speaker_verified": False,
        "source_transcript_text": TEXT,
        "verbatim_text": TEXT,
        "transcript_hash": H,
        "source_text_hash": H,
        "boundary_status": "verified",
        "completeness_status": "complete",
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "caption_status": "auto",
        "source_url": "https://www.youtube.com/watch?v=abcde123456",
        "source_artifact_sha256": "a" * 64,
        "chunker_version": "boundary_v1:sentence_closing_12-40s",
        "_point_id": "pt-1",
    }
    p.update(over)
    return p


def _verified(**over):
    # speaker_verified=True with no method is refused by speaker_write_violations (bare flag).
    return _payload(speaker_verified=True, **over)


def test_unverified_speaker_refused():
    assert mod.map_payload(_payload())[1] == "speaker_not_verified"


def test_hash_mismatch_refused():
    assert mod.map_payload(_verified(source_text_hash="b" * 64))[1] == "source_text_hash_mismatch"


def test_non_child_refused():
    assert mod.map_payload(_verified(record_type="parent_unit"))[1] == "not_serving_child_record"


def test_bare_verified_flag_refused_by_speaker_provenance():
    rec, reason = mod.map_payload(_verified())
    assert rec is None and reason.startswith("speaker_provenance:")


def test_teacher_comes_from_stored_guru_not_text():
    # Text names the other teacher; the record must still carry the stored guru_id.
    text = "Sri Krishnaji says attention matters."
    h = hashlib.sha256(text.encode()).hexdigest()
    p = _payload(
        verbatim_text=text,
        source_transcript_text=text,
        source_text_hash=h,
        transcript_hash=h,
        source_span_id=make_source_span_id(
            guru_id="preethaji",
            video_id="abcde123456",
            corpus_version="cv",
            word_start=1,
            word_end=9,
            transcript_hash=h,
        ),
    )
    with patch.object(mod, "register_refusal_reasons", return_value=[]):
        # speaker_verified False path is refused earlier, so force it verified for the mapping.
        p["speaker_verified"] = True
        rec, reason = mod.map_payload(p)
    assert reason is None and rec.teacher_id == "preethaji" and rec.original_text == text
    assert rec.speaker_verified is False and rec.rights_status == "unverified"


def test_dry_run_never_calls_register_source():
    with (
        patch.object(mod, "scroll_payloads", return_value=iter([_payload(), _verified()])),
        patch.object(mod.EvidenceGovernanceStore, "register_source") as reg,
    ):
        report = mod.plan(mod.scroll_payloads("u", "c"))
    assert report["accepted"] == 0 and report["refused"] == 2
    reg.assert_not_called()


def test_apply_without_confirm_env_refuses(monkeypatch):
    monkeypatch.delenv("REGISTER_EVIDENCE_CONFIRM", raising=False)
    store = Mock()
    with pytest.raises(SystemExit):
        mod.apply_registration({"_records_by_source": {"u": [Mock()]}}, "col", "t", "c", store)
    store.register_source.assert_not_called()


def test_apply_empty_build_refuses(monkeypatch):
    monkeypatch.setenv("REGISTER_EVIDENCE_CONFIRM", "col")
    with pytest.raises(SystemExit):
        mod.apply_registration({"_records_by_source": {}}, "col", "t", "c", Mock())
