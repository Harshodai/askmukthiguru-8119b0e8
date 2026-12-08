"""Row 26.1.9 (code): TU graph offsets mirror canonical evidence offsets. Pure unit, synthetic payloads."""

import importlib

import pytest

builder = importlib.import_module("scripts.ops.build_teaching_unit_graph")


def test_canonical_char_names_map_to_node_offsets():
    o = builder._offset_params({"start_ms": 0, "end_ms": 5, "start_char": 3, "end_char": 9})
    assert (o["start_ms"], o["end_ms"], o["char_start"], o["char_end"]) == (0, 5, 3, 9)


def test_merge_query_writes_canonical_names_too():
    q = builder._load_queries()["merge_teaching_unit"]
    assert "n.start_char = $char_start" in q and "n.end_char = $char_end" in q


@pytest.mark.parametrize(
    "bad",
    [
        {"start_ms": 5, "end_ms": 5},
        {"word_start": 3},
        {"start_char": 9, "end_char": 3},
        {"start_ms": -1, "end_ms": 4},
    ],
)
def test_inconsistent_offsets_are_rejected_not_repaired(bad):
    assert builder._check_offsets(bad)


def test_consistent_or_absent_offsets_pass():
    assert builder._check_offsets({}) == []
    assert (
        builder._check_offsets({"start_ms": 0, "end_ms": 1, "start_char": 0, "end_char": 4}) == []
    )
