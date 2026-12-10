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
        "language": "en",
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


# --- hardening (2026-12-10) -------------------------------------------------------------


def _accepted_record(**over):
    """A record that passes every gate: speaker gate is bypassed by patching the validator."""
    with patch.object(
        mod.EvidenceGovernanceStore, "_validate_first_person_speaker_provenance", return_value=None
    ):
        rec, reason = mod.map_payload(_verified(**over))
    assert reason is None, reason
    return rec


def test_missing_chunker_version_refused_and_flagged_only_blocker():
    with patch.object(
        mod.EvidenceGovernanceStore, "_validate_first_person_speaker_provenance", return_value=None
    ):
        rec, reason = mod.map_payload(_verified(chunker_version="unknown_legacy"))
    assert rec is None and reason == "chunker_version_unverified+only"


def test_cited_chunker_stamp_accepted_in_dry_run_only():
    # A real stored stamp is accepted; a non-whitelisted one (e.g. resegment_v2:words_v1) is not.
    assert _accepted_record(chunker_version="boundary_v1:hierarchical").chunker_version
    with patch.object(
        mod.EvidenceGovernanceStore, "_validate_first_person_speaker_provenance", return_value=None
    ):
        _, reason = mod.map_payload(_verified(chunker_version="resegment_v2:words_v1"))
    assert reason.startswith("chunker_version_unverified")


def test_one_shared_gate_is_used_by_register_source_and_the_tool():
    from services import evidence_governance as gov

    rec = _accepted_record()
    fp = mod.SourceSpan.model_validate(rec.provenance["first_person_span"])
    with patch.object(
        gov.EvidenceGovernanceStore, "_validate_first_person_speaker_provenance", return_value=None
    ):
        assert gov.first_person_span_gate_reasons(rec, fp) == []
        bad = fp.model_copy(update={"chunker_version": "unknown_legacy"})
        assert gov.first_person_span_gate_reasons(rec, bad) == ["chunker_version_unverified"]


def test_quarantine_matches_the_serving_filter():
    # Serving only quarantines on quarantine_reason or quality_status blocked/quarantined.
    assert mod.map_payload(_verified(quality_status="blocked"))[1] == "quarantined"
    assert mod.map_payload(_verified(quarantine_reason="x"))[1] == "quarantined"
    # An unlisted status is NOT quarantined by serving, so the tool must not refuse it as such.
    assert mod.map_payload(_verified(quality_status="reviewed"))[1] != "quarantined"


def test_undeclared_language_refused_unless_operator_opts_in():
    with patch.object(
        mod.EvidenceGovernanceStore, "_validate_first_person_speaker_provenance", return_value=None
    ):
        assert mod.map_payload(_verified(language=None))[1] == "language_undeclared"
        rec, reason = mod.map_payload(
            _verified(language=None), assume_undeclared_language_english=True
        )
    assert reason is None and rec.language == "en"


def test_source_checksum_is_the_artifact_hash_and_mixed_is_refused():
    rec = _accepted_record()
    assert mod.source_checksum([rec]) == "a" * 64
    other = rec.model_copy(
        update={"provenance": {**rec.provenance, "source_artifact_sha256": "b" * 64}}
    )
    with pytest.raises(ValueError):
        mod.source_checksum([rec, other])


def test_apply_calls_register_source_with_exact_arguments(monkeypatch):
    monkeypatch.setenv("REGISTER_EVIDENCE_CONFIRM", "col")
    rec = _accepted_record()
    store = Mock()
    n = mod.apply_registration(
        {"_records_by_source": {rec.canonical_uri: [rec]}}, "col", "tenant-x", "corpus-y", store
    )
    assert n == 1
    store.register_source.assert_called_once_with(
        corpus_id="corpus-y",
        source_identity=rec.source_id,
        tenant_id="tenant-x",
        source_checksum="a" * 64,
        spans=[rec],
        assign_timed_release_version=True,
    )


def test_main_apply_wires_supabase_client_into_the_store(monkeypatch):
    monkeypatch.setenv("REGISTER_EVIDENCE_CONFIRM", "col")
    rec = _accepted_record()
    report = {"_records_by_source": {rec.canonical_uri: [rec]}}
    client = object()
    fake_store = Mock()
    with (
        patch.object(mod, "scroll_payloads", return_value=iter([])),
        patch.object(mod, "plan", return_value=report),
        patch("app.telemetry_db._get_client", return_value=client),
        patch.object(mod, "EvidenceGovernanceStore", return_value=fake_store) as store_cls,
    ):
        assert mod.main(["--collection", "col", "--apply"]) == 0
    store_cls.assert_called_once_with(client)
    fake_store.register_source.assert_called_once()


def test_main_apply_without_supabase_client_refuses(monkeypatch):
    monkeypatch.setenv("REGISTER_EVIDENCE_CONFIRM", "col")
    with (
        patch.object(mod, "scroll_payloads", return_value=iter([])),
        patch.object(mod, "plan", return_value={"_records_by_source": {"u": [Mock()]}}),
        patch("app.telemetry_db._get_client", return_value=None),
        pytest.raises(SystemExit),
    ):
        mod.main(["--collection", "col", "--apply"])


def test_main_default_is_dry_run_and_never_builds_a_client(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    with (
        patch.object(mod, "scroll_payloads", return_value=iter([_payload()])),
        patch("app.telemetry_db._get_client") as get_client,
        patch.object(mod.EvidenceGovernanceStore, "register_source") as reg,
    ):
        assert mod.main(["--collection", "col"]) == 0
    get_client.assert_not_called()
    reg.assert_not_called()
