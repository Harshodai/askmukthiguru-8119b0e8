"""Tests for scripts/ops/ingest_gap_videos_gpu.py sentence splitting and X40 rights filtering."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.ops.ingest_gap_videos_gpu import build_queue, split_sentences_from_whisper


def test_split_sentences_from_whisper_uses_word_level_terminal_punctuation() -> None:
    res = {
        "segments": [
            {
                "start": 0.5,
                "end": 12.0,
                "text": "Awareness frees the mind. Suffering ends here?",
                "words": [
                    {"word": " Awareness", "start": 0.5, "end": 1.2},
                    {"word": " frees", "start": 1.2, "end": 1.8},
                    {"word": " the", "start": 1.8, "end": 2.0},
                    {"word": " mind.", "start": 2.0, "end": 2.8},
                    {"word": " Suffering", "start": 3.5, "end": 4.2},
                    {"word": " ends", "start": 4.2, "end": 4.9},
                    {"word": " here?", "start": 4.9, "end": 5.6},
                ],
            }
        ]
    }
    segs = split_sentences_from_whisper(res)
    assert len(segs) == 2
    assert segs[0]["text"] == "Awareness frees the mind."
    assert segs[0]["start"] == 0.5
    assert segs[0]["end"] == 2.8
    assert segs[1]["text"] == "Suffering ends here?"
    assert segs[1]["start"] == 3.5
    assert segs[1]["end"] == 5.6


def test_build_queue_enforces_licensed_only_and_priority_order(tmp_path: Path) -> None:
    gap_file = tmp_path / "gap_list.json"
    gap_file.write_text(
        json.dumps(
            {
                "assets": [
                    {"video_id": "other_1"},
                    {"video_id": "N0EoDEdWKA4"},
                    {"video_id": "unlicensed_1"},
                    {"video_id": "already_done"},
                ]
            }
        ),
        encoding="utf-8",
    )
    rights = {
        "other_1": "licensed",
        "N0EoDEdWKA4": "licensed",
        "unlicensed_1": "unverified",
        "already_done": "licensed",
    }
    queued, skipped = build_queue(
        gap_list_path=gap_file,
        already_indexed={"already_done"},
        rights_resolver=lambda _url, vid: rights[vid],
    )
    assert queued == ["N0EoDEdWKA4", "other_1"]
    assert skipped == ["unlicensed_1"]
