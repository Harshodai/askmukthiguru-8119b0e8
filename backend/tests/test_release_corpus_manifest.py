"""Regression checks for read-only release lineage reporting."""

import pytest

from scripts.ops.build_release_corpus_manifest import build, lineage_audit, load_register, sha


def test_conflicting_rights_decisions_never_depend_on_row_order(tmp_path):
    register = tmp_path / "rights.csv"
    register.write_text(
        "asset_key,canonical_source_url,decision_approve_exclude_hold\nsame,,approve\nsame,,\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Conflicting rights decisions"):
        load_register(register)


def test_all_failures_are_reported_and_counted_for_approved_only():
    def child(point_id, video):
        return {
            "id": point_id,
            "payload": {
                "record_type": "retrieval_child",
                "video_id": video,
                "source_span_id": point_id,
                "verbatim_text": "mismatch",
                "source_text_hash": "wrong",
                "source_transcript_text": "different words",
                "start_ms": 0,
                "end_ms": 5,
                "word_start": 0,
                "word_end": 1,
            },
        }

    manifest = build(
        [child("approved", "approved"), child("held", "held")], {"approved": "approve", "held": ""}
    )
    summary = manifest["lineage"]
    assert summary["checks"]["offset_verbatim_words_inside_source_transcript"]["fail"] == 2
    assert (
        "integrity_sha256_verbatim_eq_source_text_hash" in summary["failures_by_point"]["approved"]
    )
    assert (
        "offset_verbatim_words_inside_source_transcript" in summary["failures_by_point"]["approved"]
    )
    assert (
        manifest["lineage_included_failures_by_check"][
            "offset_verbatim_words_inside_source_transcript"
        ]
        == 1
    )
    assert manifest["totals"]["included"] == 1
    assert manifest["excluded_reasons"] == {"undecided": 1}


def test_punctuation_only_is_not_a_transcript_word_match():
    child = {
        "id": "1",
        "payload": {
            "record_type": "retrieval_child",
            "video_id": "x",
            "source_span_id": "s",
            "verbatim_text": "...",
            "source_text_hash": sha("..."),
            "source_transcript_text": "anything",
            "start_ms": 0,
            "end_ms": 1,
            "word_start": 0,
            "word_end": 1,
        },
    }
    _, result = lineage_audit([child])
    assert result["checks"]["offset_verbatim_words_inside_source_transcript"] == {"fail": 1}


def test_duplicate_span_and_parent_ids_do_not_resolve():
    payload = {
        "record_type": "retrieval_child",
        "video_id": "x",
        "source_span_id": "s",
        "parent_unit_id": "p",
        "verbatim_text": "word",
        "source_text_hash": sha("word"),
        "source_transcript_text": "word",
        "start_ms": 0,
        "end_ms": 1,
        "word_start": 0,
        "word_end": 1,
    }
    parent = {
        "record_type": "parent_unit",
        "parent_unit_id": "p",
        "start_ms": 0,
        "end_ms": 1,
        "ordered_source_span_ids": ["s"],
        "parent_text_hash": sha("word"),
    }
    _, summary = lineage_audit(
        [
            {"id": "1", "payload": payload},
            {"id": "2", "payload": payload},
            {"id": "3", "payload": parent},
            {"id": "4", "payload": parent},
        ]
    )
    assert summary["duplicate_source_span_ids"] == 1
    assert summary["duplicate_parent_unit_ids"] == 1
    assert summary["checks"]["unique_source_span_id"] == {"fail": 2}
    assert summary["checks"]["parent_unit_exists"] == {"fail": 2}


def test_default_load_register_composes_supplemental_youtube_signoffs():
    reg = load_register()
    # Confirmed post-2026-10-22 videos
    assert reg["xuVGD2FZP1g"] == "approve"
    assert reg["Ez1157gXUgg"] == "approve"
    # Newly discovered @theonenessmovement/videos without owner sign-off stay undecided
    assert reg["1P4aCQMIg04"] == ""
    # Third-party channel in 04-rights-signoff.csv remains undecided
    assert reg["UlOt31lBhLY"] == ""
