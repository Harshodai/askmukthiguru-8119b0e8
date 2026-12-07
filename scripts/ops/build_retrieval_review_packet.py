#!/usr/bin/env python3
"""Create a new retrieval review packet from a fingerprinted evaluation export."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

INPUT_FIELDS = (
    "item_id",
    "question_class",
    "query",
    "status",
    "abstain_reason",
    "top_evidence_id",
    "top_teacher_id",
    "top_source_url",
    "top_start_time_s",
    "top_text_snippet",
)
DECISION_FIELDS = (
    "human_relevance_0_3",
    "human_speaker_ok",
    "human_complete",
    "human_verdict",
    "reviewer_id",
    "reviewed_at",
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def build_packet(evaluation: dict[str, Any], destination: Path) -> None:
    if not isinstance(evaluation, dict):
        raise ValueError("Evaluation export must be a JSON object")
    if (
        evaluation.get("mechanical_passed") is not True
        or evaluation.get("mechanical_failures") != []
    ):
        raise ValueError(
            "An evaluation with failed mechanical checks cannot produce a review packet"
        )
    fingerprint = evaluation.get("corpus_fingerprint")
    if (
        not isinstance(fingerprint, dict)
        or not isinstance(fingerprint.get("collection"), str)
        or not fingerprint["collection"].strip()
        or type(fingerprint.get("points")) is not int
        or fingerprint["points"] <= 0
        or not _SHA256.fullmatch(str(fingerprint.get("ids_sha256", "")))
        or not _SHA256.fullmatch(str(fingerprint.get("points_sha256", "")))
    ):
        raise ValueError("A nonempty collection fingerprint is required")
    for key in ("dataset_sha256", "implementation_sha256"):
        if not _SHA256.fullmatch(str(evaluation.get(key, ""))):
            raise ValueError(f"A valid {key} is required")

    rows = evaluation.get("candidate_cases_for_human_review")
    if not isinstance(rows, list) or not rows:
        raise ValueError("At least one candidate case is required")
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(INPUT_FIELDS):
            raise ValueError("Candidate input fields must match the review format")
        item_id = row["item_id"]
        if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id) or item_id in seen:
            raise ValueError("Candidate IDs must be unique, nonempty identifiers")
        seen.add(item_id)

    if "graph_ablation" in evaluation:
        ablation = evaluation["graph_ablation"]
        if not isinstance(ablation, dict):
            raise ValueError("Invalid ablation evidence")
        reports = ablation.get("arm_reports")
        comparisons = ablation.get("arm_comparisons")
        arm_names = {"vector_only", "vector_graph", "vector_okf", "combined"}
        if not isinstance(reports, dict) or set(reports) != arm_names:
            raise ValueError("All four ablation arms are required")
        if not isinstance(comparisons, dict) or set(comparisons) != arm_names - {"vector_only"}:
            raise ValueError("All ablation comparisons are required")
        replays = ablation.get("replay_status")
        if (
            not isinstance(replays, dict)
            or set(replays) != arm_names
            or any(
                not isinstance(row, dict)
                or row.get("stable") is not True
                or row.get("unstable_item_ids") != []
                for row in replays.values()
            )
        ):
            raise ValueError("All ablation arm replays must be stable")
        for arm in reports.values():
            if (
                not isinstance(arm, dict)
                or arm.get("mechanical_passed") is not True
                or arm.get("mechanical_failures") != []
            ):
                raise ValueError("Ablation arms must pass mechanical checks")
            observations = arm.get("observations")
            if (
                not isinstance(observations, list)
                or len(observations) != len(seen)
                or any(not isinstance(item, dict) for item in observations)
                or any(not isinstance(item.get("item_id"), str) for item in observations)
                or {item["item_id"] for item in observations} != seen
            ):
                raise ValueError("Ablation arm observations are incomplete")
        for comparison in comparisons.values():
            if not isinstance(comparison, dict) or comparison.get("comparable_cases") != len(seen):
                raise ValueError("Ablation comparison is incomplete")
            pairs = comparison.get("per_item")
            if (
                not isinstance(pairs, list)
                or len(pairs) != len(seen)
                or any(not isinstance(pair, dict) for pair in pairs)
                or any(not isinstance(pair.get("item_id"), str) for pair in pairs)
                or {pair.get("item_id") for pair in pairs} != seen
                or any(pair.get("comparison_status") != "comparable" for pair in pairs)
            ):
                raise ValueError("Ablation comparison is incomplete")

    frozen = {
        "corpus_fingerprint": fingerprint,
        "dataset_sha256": evaluation["dataset_sha256"],
        "implementation_sha256": evaluation["implementation_sha256"],
        "candidate_cases": rows,
    }
    inputs = json.dumps(frozen, ensure_ascii=False, indent=2, allow_nan=False) + "\n"

    # Exclusive directory creation is the overwrite boundary, even when
    # another process is creating the same run concurrently.
    destination.mkdir(parents=False, exist_ok=False)
    (destination / "inputs.json").write_bytes(inputs.encode("utf-8"))
    with (destination / "decisions.csv").open("x", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(("item_id", *DECISION_FIELDS))
        writer.writerows((row["item_id"], *("" for _ in DECISION_FIELDS)) for row in rows)

    manifest = {
        "generated_at": datetime.now(UTC).isoformat(),
        "inputs_sha256": hashlib.sha256(inputs.encode("utf-8")).hexdigest(),
        "human_label_status_at_creation": "UNVERIFIED",
        # Stamped so verify_promotion_packet can require the verdict (row 26.8.7);
        # build_packet raised above unless it was true.
        "mechanical_passed": True,
    }
    (destination / "PROVENANCE.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    (destination / "README.md").write_text(
        "# Retrieval review packet\n\n"
        "Read the source cases in inputs.json. Record independent decisions in decisions.csv, "
        "using the existing item IDs. The provenance checksum covers inputs.json and stays "
        "constant as reviewers fill in their decisions.\n",
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "evaluation", type=Path, help="JSON export with corpus and input fingerprints"
    )
    parser.add_argument(
        "destination", type=Path, help="A new packet directory in an existing parent"
    )
    args = parser.parse_args()
    try:
        build_packet(json.loads(args.evaluation.read_text(encoding="utf-8")), args.destination)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Cannot create review packet: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
