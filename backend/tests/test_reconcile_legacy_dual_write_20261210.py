"""Reconciler for the legacy Qdrant + graph/OKF dual write (task A2, 2026-12-10).

Why: ingest/pipeline.py saves the checkpoint even when the optional graph write
fails, so Qdrant can hold sources the graph/OKF never got. These tests use fixture
stores only; nothing here touches live Qdrant/Memgraph/OKF.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ops"))

import reconcile_legacy_dual_write as r  # noqa: E402

A = "https://www.youtube.com/watch?v=AAAAAAAAAAA"  # in all three
B = "https://www.youtube.com/watch?v=BBBBBBBBBBB"  # missing from graph only
C = "https://www.youtube.com/watch?v=CCCCCCCCCCC"  # missing from OKF only
D = "https://www.youtube.com/watch?v=DDDDDDDDDDD"  # missing from both
NON_YT = "https://example.org/doc"


def _readers():
    # Graph/OKF use different URL spellings than Qdrant to prove normalisation.
    return (
        lambda: {A, B, C, D, NON_YT},
        lambda: {"https://youtu.be/AAAAAAAAAAA", C, NON_YT},
        lambda: {A, "https://www.youtube.com/watch?v=BBBBBBBBBBB&t=5s"},
    )


def test_report_is_exact():
    q, g, o = _readers()
    rep = r.reconcile(q, g, o)
    assert rep.missing_from_graph == {"BBBBBBBBBBB", "DDDDDDDDDDD"}
    assert rep.missing_from_okf == {"CCCCCCCCCCC", "DDDDDDDDDDD", NON_YT}
    assert rep.missing_from_both == {"DDDDDDDDDDD"}
    assert rep.qdrant_total == 5


def test_dry_run_never_calls_repair():
    q, g, o = _readers()
    calls: list = []
    rep = r.run(q, g, o, apply=False, repair=lambda plan: calls.append(plan))
    assert calls == []
    assert rep.missing_from_graph


def test_apply_passes_exact_plan_to_repair():
    q, g, o = _readers()
    calls: list = []
    r.run(q, g, o, apply=True, repair=lambda plan: calls.append(plan))
    assert len(calls) == 1
    assert calls[0] == {
        "graph": ["BBBBBBBBBBB", "DDDDDDDDDDD"],
        "okf": ["CCCCCCCCCCC", "DDDDDDDDDDD", NON_YT],
    }


def test_default_repair_only_emits_plan(capsys):
    q, g, o = _readers()
    r.run(q, g, o, apply=True)  # no repair injected -> plan is printed, nothing written
    assert "BBBBBBBBBBB" in capsys.readouterr().out
