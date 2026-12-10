#!/usr/bin/env python3
"""Release-corpus manifest + lineage audit for ``first_person_v13_shadow`` (26.1.9 / 26.4.7 / 26.7.1).

READ-ONLY. Scrolls the local Qdrant collection (no writes), joins every point to the owner-signed
rights register (docs/reviews/2026-11-14-human-gates/04-rights-signoff.csv) and writes
``evals/results/release_corpus_2026-12-07/manifest.json``.

Rights decision per point:
  approve          video is in the register with decision ``approve`` (owner-signed)
  undecided        video is in the register with a BLANK decision (NOT approved)
  not-in-register  video id missing, or not in the register at all
Only ``approve`` points are ``included``; every other point is listed under ``excluded`` with its
reason, never silently dropped. This script never authors or infers a rights decision.

Usage: backend/.venv/bin/python3 backend/scripts/ops/build_release_corpus_manifest.py [--qdrant URL]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "backend"))
from services.first_person_serving_contract import compute_collection_digest  # noqa: E402

COLLECTION = "first_person_v13_shadow"
REGISTER = REPO / "docs/reviews/2026-11-14-human-gates/04-rights-signoff.csv"
SUPPLEMENTAL_REGISTERS = (REPO / "docs/reviews/2026-12-09-new-youtube-rights-signoff.csv",)
PINNED_MANIFEST = REPO / "audits/evidence/public_release_phase4_rights_manifest_2026-10-22.json"
APPROVED_SUPPLEMENTAL_MANIFEST = (
    REPO / "audits/evidence/supplemental_youtube_rights_manifest_2026-12-09.json"
)
SUPPLEMENTAL_SCHEMA = "first-person-supplemental-rights-manifest-v1"
OUT_DIR = REPO / "evals/results/release_corpus_2026-12-07"
_YT_ID = re.compile(r"(?:v=|youtu\.be/|shorts/|/embed/)([A-Za-z0-9_-]{11})")
EXAMPLES = 5


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def video_key(value: str) -> str:
    """Canonical key: the 11-char YouTube id when the value is a URL, else the value itself."""
    m = _YT_ID.search(value or "")
    return m.group(1) if m else (value or "").strip()


def _merge_csv_register(csv_path: Path, reg: dict[str, str]) -> None:
    with csv_path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            decision = (row["decision_approve_exclude_hold"] or "").strip()
            for k in (row["asset_key"], video_key(row["canonical_source_url"])):
                if k:
                    if k in reg and reg[k] != decision:
                        raise ValueError(f"Conflicting rights decisions for asset {k}")
                    reg[k] = decision


def _merge_json_manifest(
    manifest_path: Path, reg: dict[str, str], *, only_if_missing: bool = False
) -> None:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    for asset in data.get("assets", []):
        status = str(asset.get("rights_status") or "")
        review_status = str(asset.get("owner_review_status") or "")
        is_cleared = status in (
            "confirmed_channel_owner",
            "confirmed_video_owner",
            "cleared",
        ) or review_status.startswith("owner_confirmed")
        decision = "approve" if is_cleared else ""
        keys = (
            str(asset.get("video_id") or "").strip(),
            str(asset.get("source_asset_id") or "").strip(),
            video_key(str(asset.get("canonical_source_url") or "")),
        )
        for k in keys:
            if not k:
                continue
            if only_if_missing and k in reg:
                continue
            if k in reg and reg[k] != decision:
                raise ValueError(f"Conflicting rights decisions for asset {k}")
            reg[k] = decision


def _validate_supplemental_manifest(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != SUPPLEMENTAL_SCHEMA:
        raise ValueError(f"unsupported supplemental rights schema: {path}")
    if (
        data.get("base_manifest")
        != "audits/evidence/public_release_phase4_rights_manifest_2026-10-22.json"
    ):
        raise ValueError(f"supplemental base manifest mismatch: {path}")
    if data.get("source_signoff_csv") != "docs/reviews/2026-12-09-new-youtube-rights-signoff.csv":
        raise ValueError(f"supplemental source register mismatch: {path}")
    assets = data.get("assets")
    if not isinstance(assets, list) or data.get("asset_count") != len(assets):
        raise ValueError(f"supplemental asset count mismatch: {path}")


def load_register(path: Path = REGISTER) -> dict[str, str]:
    """asset id -> decision ('approve' | '' ...). Keyed by both asset_key and URL-derived id."""
    reg: dict[str, str] = {}
    _merge_csv_register(path, reg)
    if path == REGISTER:
        for sup_csv in SUPPLEMENTAL_REGISTERS:
            if sup_csv.is_file():
                _merge_csv_register(sup_csv, reg)
        if PINNED_MANIFEST.is_file():
            # Preserve explicit undecided/excluded rows in 04-rights-signoff.csv; only
            # backfill keys missing from the CSV register.
            _merge_json_manifest(PINNED_MANIFEST, reg, only_if_missing=True)
        if APPROVED_SUPPLEMENTAL_MANIFEST.is_file():
            _validate_supplemental_manifest(APPROVED_SUPPLEMENTAL_MANIFEST)
            _merge_json_manifest(APPROVED_SUPPLEMENTAL_MANIFEST, reg)
    return reg


def scroll_all(qdrant: str, collection: str = COLLECTION, with_vector: bool = False) -> list[dict]:
    pts: list[dict] = []
    offset: Any = None
    while True:
        body = {"limit": 500, "with_payload": True, "with_vector": with_vector, "offset": offset}
        req = urllib.request.Request(
            f"{qdrant}/collections/{collection}/points/scroll",
            json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        res = json.load(urllib.request.urlopen(req, timeout=60))["result"]  # noqa: S310
        pts += res["points"]
        offset = res.get("next_page_offset")
        if offset is None:
            return pts


def point_video(payload: dict) -> str:
    return video_key(str(payload.get("video_id") or payload.get("source_url") or ""))


def rights_decision(video: str, register: dict[str, str]) -> str:
    if not video or video not in register:
        return "not-in-register"
    return "approve" if register[video] == "approve" else "undecided"


def lineage_audit(points: list[dict]) -> tuple[dict[str, str], dict]:
    """Per-point lineage status + counts/examples. Only ``retrieval_child`` carries the full chain."""
    by_span = {
        p["payload"]["source_span_id"]: p
        for p in points
        if p["payload"].get("record_type") == "retrieval_child"
        and p["payload"].get("source_span_id")
    }
    parents = {
        p["payload"]["parent_unit_id"]: p
        for p in points
        if p["payload"].get("record_type") == "parent_unit"
    }
    span_counts = Counter(
        p["payload"].get("source_span_id")
        for p in points
        if p["payload"].get("record_type") == "retrieval_child"
        and p["payload"].get("source_span_id")
    )
    parent_counts = Counter(
        p["payload"].get("parent_unit_id")
        for p in points
        if p["payload"].get("record_type") == "parent_unit" and p["payload"].get("parent_unit_id")
    )
    # Ambiguous identities cannot establish lineage, even if one duplicate happens to match.
    by_span = {key: value for key, value in by_span.items() if span_counts[key] == 1}
    parents = {key: value for key, value in parents.items() if parent_counts[key] == 1}
    status: dict[str, str] = {}
    failures: dict[str, list[str]] = {}
    exact_miss = [0]
    checks: dict[str, Counter] = {}
    examples: dict[str, list] = {}

    def record(check: str, ok: bool, pid: str, why: str = "") -> None:
        checks.setdefault(check, Counter())["pass" if ok else "fail"] += 1
        if not ok:
            lst = examples.setdefault(check, [])
            if len(lst) < EXAMPLES:
                lst.append({"point_id": pid, "why": why})
            failures.setdefault(pid, []).append(check)
            status[pid] = f"fail:{check}"

    for p in points:
        pid, pl = str(p["id"]), p["payload"]
        if pl.get("record_type") != "retrieval_child":
            status[pid] = "n/a:" + str(pl.get("record_type") or "legacy_no_record_type")
            continue
        status[pid] = "pass"
        record(
            "unique_source_span_id",
            bool(pl.get("source_span_id")) and span_counts[pl.get("source_span_id")] == 1,
            pid,
            "missing or duplicate span id",
        )
        text, st = pl.get("verbatim_text") or "", pl.get("source_text_hash")
        record(
            "integrity_sha256_verbatim_eq_source_text_hash", sha(text) == st, pid, "hash mismatch"
        )
        # why: 26.1.9 offset parity. The stored span must literally sit inside the stored transcript.
        src = pl.get("source_transcript_text") or ""
        # why: asr_cleaner legitimately changes trailing punctuation/stutters, so parity is judged on the
        # word sequence; the byte-exact substring count is reported separately, not as a failure.
        record(
            "offset_verbatim_words_inside_source_transcript",
            # why: pad with spaces so "he art" cannot match inside "the art" (whole-word sequence).
            bool(_words(text)) and f" {_words(text)} " in f" {_words(src)} ",
            pid,
            "word sequence not in source",
        )
        if text not in src:
            exact_miss[0] += 1
        s, e = pl.get("start_ms"), pl.get("end_ms")
        record(
            "offset_time_range_valid",
            isinstance(s, int) and isinstance(e, int) and 0 <= s < e,
            pid,
            f"{s}-{e}",
        )
        ws, we = pl.get("word_start"), pl.get("word_end")
        # why: this only checks the range is well formed; it does not resolve word_start/word_end
        # against the transcript, so it is not offset-parity evidence on its own.
        record(
            "offset_word_range_valid",
            isinstance(ws, int) and isinstance(we, int) and 0 <= ws < we,
            pid,
            f"{ws}-{we}",
        )
        if pl.get("duration_ms") is not None:
            record(
                "offset_duration_eq_end_minus_start",
                # why: compare raw ints; `or 0` would turn a missing bound into a fake pass.
                isinstance(s, int) and isinstance(e, int) and pl["duration_ms"] == e - s,
                pid,
                "duration",
            )
        par = parents.get(pl.get("parent_unit_id"))
        record("parent_unit_exists", par is not None, pid, "missing parent")
        if par:
            pp = par["payload"]
            record(
                "offset_child_within_parent_range",
                # why: `s or -1` turned a valid start_ms=0 into -1 and failed every child at 0.
                isinstance(s, int)
                and isinstance(e, int)
                and pp["start_ms"] <= s
                and e <= pp["end_ms"],
                pid,
                f"child {s}-{e} parent {pp['start_ms']}-{pp['end_ms']}",
            )
            record(
                "child_listed_in_parent_span_ids",
                pl.get("source_span_id") in pp["ordered_source_span_ids"],
                pid,
                "span not in parent",
            )
        for link in ("previous_span_id", "next_span_id"):
            ref = pl.get(link)
            if ref:
                nb = by_span.get(ref)
                record(
                    f"chain_{link}_resolves_same_video",
                    bool(nb) and nb["payload"]["video_id"] == pl["video_id"],
                    pid,
                    "dangling",
                )
    # why: parent hash lineage is informational; we report which join (if any) reproduces it.
    joins = Counter()
    for par in parents.values():
        pp = par["payload"]
        kids = [by_span.get(i) for i in pp["ordered_source_span_ids"]]
        if any(k is None for k in kids):
            joins["children_missing"] += 1
            continue
        texts = [k["payload"]["verbatim_text"] for k in kids]
        hit = next(
            (
                n
                for n, j in (("space", " "), ("none", ""), ("newline", "\n"))
                if sha(j.join(texts)) == pp["parent_text_hash"]
            ),
            "no_join_matches",
        )
        joins[hit] += 1
    summary = {
        "checks": {k: dict(v) for k, v in sorted(checks.items())},
        "word_sequence_check_scope": "normalized whole-word sequence anywhere in stored transcript; not byte or offset reconstruction",
        "duplicate_source_span_ids": sum(count > 1 for count in span_counts.values()),
        "duplicate_parent_unit_ids": sum(count > 1 for count in parent_counts.values()),
        "failure_examples": examples,
        "failures_by_point": failures,
        "parent_text_hash_reproduction": dict(joins),
        "verbatim_not_byte_exact_substring_of_source_transcript": exact_miss[0],
        "not_checkable_records": dict(Counter(v for v in status.values() if v.startswith("n/a"))),
    }
    return status, summary


def build(points: list[dict], register: dict[str, str]) -> dict:
    lineage, lin_summary = lineage_audit(points)
    rows, totals = [], Counter()
    for p in sorted(points, key=lambda x: str(x["id"])):
        pl, pid = p["payload"], str(p["id"])
        video = point_video(pl)
        dec = rights_decision(video, register)
        totals[dec] += 1
        rows.append(
            {
                "point_id": pid,
                "record_type": pl.get("record_type") or "legacy",
                "video_id": video,
                "source_text_hash": pl.get("source_text_hash")
                or pl.get("span_text_sha256")
                or pl.get("transcript_hash")
                or pl.get("content_hash"),
                "start_ms": pl.get("start_ms"),
                "end_ms": pl.get("end_ms"),
                "rights": dec,
                "included": dec == "approve",
                "lineage": lineage[pid],
            }
        )
    inc = [r for r in rows if r["included"]]
    inc_ids = {r["point_id"] for r in inc}
    body = {
        "collection": COLLECTION,
        "register": str(REGISTER.relative_to(REPO)),
        "register_sha256": hashlib.sha256(REGISTER.read_bytes()).hexdigest(),
        "totals": {
            "points": len(rows),
            "approve": totals["approve"],
            "undecided": totals["undecided"],
            "not-in-register": totals["not-in-register"],
            "included": len(inc),
            "excluded": len(rows) - len(inc),
        },
        "collection_digest_all_points": compute_collection_digest(points),
        "collection_digest_included_points": compute_collection_digest(
            [p for p in points if str(p["id"]) in inc_ids]
        ),
        "lineage": lin_summary,
        "lineage_included_fail": sum(1 for r in inc if r["lineage"].startswith("fail")),
        "lineage_included_failures_by_check": dict(
            Counter(
                check
                for pid, point_failures in lin_summary["failures_by_point"].items()
                if pid in inc_ids
                for check in point_failures
            )
        ),
        # why: included points with no checkable chain (legacy/passage/parent rows) are reported apart,
        # so "not failing" is never read as "checked and passing".
        "lineage_included_not_checkable": sum(1 for r in inc if r["lineage"].startswith("n/a")),
        "excluded_reasons": dict(Counter(r["rights"] for r in rows if not r["included"])),
        "points": rows,
    }
    # why: manifest_sha256 covers everything except itself, so the drill can pin the exact file.
    body["manifest_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return body


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--qdrant", default="http://localhost:6333")
    ap.add_argument("--out", type=Path, default=OUT_DIR / "manifest.json")
    a = ap.parse_args()
    manifest = build(scroll_all(a.qdrant), load_register())
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {k: manifest[k] for k in ("totals", "lineage_included_fail", "manifest_sha256")},
            indent=1,
        )
    )
    return 0


def _self_check() -> None:
    assert video_key("https://www.youtube.com/watch?v=4ytgjpow498") == "4ytgjpow498"
    reg = {"abc": "approve", "def": ""}
    assert rights_decision("abc", reg) == "approve"
    assert rights_decision("def", reg) == "undecided"
    assert (
        rights_decision("zzz", reg) == "not-in-register"
        and rights_decision("", reg) == "not-in-register"
    )
    t = "hello"
    child = {
        "id": "1",
        "payload": {
            "record_type": "retrieval_child",
            "verbatim_text": t,
            "source_text_hash": sha(t),
            "source_transcript_text": t,
            "start_ms": 0,
            "end_ms": 5,
            "word_start": 0,
            "word_end": 1,
            "video_id": "abc",
            "source_span_id": "s",
        },
    }
    bad = {
        "id": "2",
        "payload": {**child["payload"], "source_text_hash": "x", "source_span_id": "s2"},
    }
    st, _ = lineage_audit([child, bad])
    assert st["1"].startswith("fail:parent") and st["2"].startswith(
        "fail:"
    )  # no parent in fixture -> fail
    # why: regression for the start_ms=0 false failure (Opus review 2026-12-07).
    parent = {
        "id": "p",
        "payload": {
            "record_type": "parent_unit",
            "parent_unit_id": "p",
            "parent_text_hash": sha(t),
            "start_ms": 0,
            "end_ms": 5,
            "ordered_source_span_ids": ["s"],
        },
    }
    child0 = {**child, "payload": {**child["payload"], "parent_unit_id": "p"}}
    st0, _ = lineage_audit([child0, parent])
    assert st0["1"] == "pass", st0
    assert f" {_words('he art')} " not in f" {_words('the art')} "
    m = build([child, bad], reg)
    assert (
        m["totals"]["approve"] == 2
        and m["lineage"]["checks"]["integrity_sha256_verbatim_eq_source_text_hash"]["fail"] == 1
    )
    print("self-check ok")


if __name__ == "__main__":
    if "--self-check" in sys.argv:
        _self_check()
        sys.exit(0)
    sys.exit(main())
