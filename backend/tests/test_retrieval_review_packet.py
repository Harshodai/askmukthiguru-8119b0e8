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
        "corpus_fingerprint": {"collection": "fixture", "points": 1, "ids_sha256": "a" * 64},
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


@pytest.mark.parametrize("invalid", ["fingerprint", "duplicate", "label", "digest"])
def test_invalid_export_produces_no_review_packet(tmp_path, invalid):
    report = evaluation()
    rows = report["candidate_cases_for_human_review"]
    if invalid == "fingerprint":
        report["corpus_fingerprint"]["points"] = 0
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
