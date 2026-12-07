from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ops" / "build_retrieval_review_packet.py"


def evaluation():
    return {
        "mechanical_passed": True,
        "mechanical_failures": [],
        "corpus_fingerprint": {
            "collection": "fixture",
            "points": 1,
            "ids_sha256": "a" * 64,
            "points_sha256": "d" * 64,
        },
        "dataset_sha256": "b" * 64,
        "implementation_sha256": "c" * 64,
        "candidate_cases_for_human_review": [
            {
                "item_id": "case-1",
                "question_class": "fixture",
                "query": "Question?",
                "status": "answered",
                "abstain_reason": "",
                "top_evidence_id": "ev-1",
                "top_teacher_id": "fixture-teacher",
                "top_source_url": "https://example.invalid/fixture",
                "top_start_time_s": 0,
                "top_text_snippet": "Exact fixture text.",
            }
        ],
    }


def run_packet(tmp_path, report, destination):
    source = tmp_path / "evaluation.json"
    source.write_text(json.dumps(report), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(source), str(destination)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_packet_provenance_survives_review_and_repeated_run(tmp_path):
    destination = tmp_path / "packet"
    payload = evaluation()
    created = run_packet(tmp_path, payload, destination)
    assert created.returncode == 0, created.stderr
    inputs = (destination / "inputs.json").read_bytes()
    manifest = json.loads((destination / "PROVENANCE.json").read_text(encoding="utf-8"))
    assert manifest["inputs_sha256"] == hashlib.sha256(inputs).hexdigest()
    assert json.loads(inputs)["candidate_cases"] == payload["candidate_cases_for_human_review"]
    decisions = destination / "decisions.csv"
    reviewed = decisions.read_text(encoding="utf-8").replace(
        "case-1,,,,,,", "case-1,3,true,true,accept,reviewer,2026-11-27"
    )
    decisions.write_text(reviewed, encoding="utf-8")

    repeated = run_packet(tmp_path, payload, destination)
    assert repeated.returncode != 0
    assert decisions.read_text(encoding="utf-8") == reviewed
    assert (destination / "inputs.json").read_bytes() == inputs


@pytest.mark.parametrize(
    "invalid",
    [
        "fingerprint",
        "point_digest",
        "duplicate",
        "label",
        "digest",
        "missing_verdict",
        "failed_checks",
    ],
)
def test_invalid_export_produces_no_review_packet(tmp_path, invalid):
    report = evaluation()
    rows = report["candidate_cases_for_human_review"]
    if invalid == "fingerprint":
        report["corpus_fingerprint"]["points"] = 0
    elif invalid == "point_digest":
        del report["corpus_fingerprint"]["points_sha256"]
    elif invalid == "missing_verdict":
        del report["mechanical_passed"]
    elif invalid == "failed_checks":
        report["mechanical_failures"] = [{"reason": "incomplete_ablation"}]
    elif invalid == "duplicate":
        rows.append(rows[0].copy())
    elif invalid == "label":
        rows[0]["human_verdict"] = "accept"
    else:
        del report["implementation_sha256"]
    destination = tmp_path / "packet"

    result = run_packet(tmp_path, report, destination)

    assert result.returncode != 0
    assert not destination.exists()


@pytest.mark.parametrize(
    "defect",
    [
        "missing_arm",
        "missing_pair",
        "incomplete",
        "failed_arm",
        "missing_observation",
        "null_ablation",
        "unstable_replay",
    ],
)
def test_packet_rejects_incomplete_ablation_even_if_top_level_says_pass(tmp_path, defect):
    report = evaluation()
    names = ("vector_only", "vector_graph", "vector_okf", "combined")
    arms = {
        name: {
            "mechanical_passed": True,
            "mechanical_failures": [],
            "observations": [{"item_id": "case-1"}],
        }
        for name in names
    }
    comparisons = {
        name: {
            "comparable_cases": 1,
            "per_item": [{"item_id": "case-1", "comparison_status": "comparable"}],
        }
        for name in names
        if name != "vector_only"
    }
    replays = {name: {"stable": True, "unstable_item_ids": []} for name in names}
    if defect == "missing_arm":
        del arms["vector_okf"]
    elif defect == "missing_pair":
        del comparisons["vector_okf"]
    elif defect == "incomplete":
        comparisons["vector_okf"]["per_item"][0]["comparison_status"] = "incomplete"
    elif defect == "failed_arm":
        arms["vector_okf"]["mechanical_failures"] = [{"reason": "degraded_store"}]
    elif defect == "unstable_replay":
        replays["vector_okf"] = {"stable": False, "unstable_item_ids": ["case-1"]}
    else:
        arms["vector_okf"]["observations"] = []
    report["graph_ablation"] = (
        None
        if defect == "null_ablation"
        else {"arm_reports": arms, "arm_comparisons": comparisons, "replay_status": replays}
    )
    destination = tmp_path / "packet"
    assert run_packet(tmp_path, report, destination).returncode != 0
    assert not destination.exists()
