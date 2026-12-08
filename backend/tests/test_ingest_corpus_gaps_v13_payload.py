"""Payload for hand-listed v13 gap clips must fail closed on speaker verification."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "ingest_corpus_gaps_v13.py"
SPEC = importlib.util.spec_from_file_location("ingest_corpus_gaps_v13_under_test", SCRIPT)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MOD
SPEC.loader.exec_module(MOD)


def test_new_clip_payload_fails_closed_on_speaker_and_keeps_rights() -> None:
    payload = MOD.build_clip_payload(MOD.NEW_CORPUS_CLIPS[0])
    assert payload["speaker_verified"] is False
    assert payload["speaker_verification_status"] == "pending_voice_check"
    # X40 rights fields untouched
    assert payload["rights_cleared"] is True
    assert payload["domain_rights_status"] == "licensed"


def test_duration_ms_is_never_the_clip_length() -> None:
    """Row 26.4.7: duration_ms is the source recording length; unknown stays null."""
    clip = MOD.NEW_CORPUS_CLIPS[0]
    assert "source_duration_ms" not in clip  # fixture has no genuine source length
    assert MOD.build_clip_payload(clip)["duration_ms"] is None
    known = {**clip, "source_duration_ms": 3_600_000}
    assert MOD.build_clip_payload(known)["duration_ms"] == 3_600_000
    # A bool or non-positive value is not a duration.
    assert MOD.build_clip_payload({**clip, "source_duration_ms": True})["duration_ms"] is None
    assert MOD.build_clip_payload({**clip, "source_duration_ms": 0})["duration_ms"] is None


def test_null_duration_means_no_playback_cap_downstream() -> None:
    """The v9 -> context builder keeps null as null (no fabricated cap)."""
    spec = importlib.util.spec_from_file_location(
        "build_fp_ctx_under_test", SCRIPT.with_name("build_fp_context_from_v9.py")
    )
    assert spec and spec.loader
    builder = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = builder
    spec.loader.exec_module(builder)
    assert builder._source_duration_ms({"duration_ms": None, "end_ms": 5000}) is None
    assert builder._source_duration_ms({"duration_ms": 4000, "end_ms": 5000}) is None
    assert builder._source_duration_ms({"duration_ms": 90_000, "end_ms": 5000}) == 90_000


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
