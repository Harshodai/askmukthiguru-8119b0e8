"""ED-12 backfill: stamp source-provided ``published_at`` onto existing Qdrant points.

DRY-RUN BY DEFAULT: reads the collection and prints a report; writes nothing. ``--apply`` needs
``--snapshot-ref`` (a Qdrant snapshot taken first: dry-run -> snapshot -> ask -> apply).

Only the single payload key ``published_at`` is written, via set_payload (a merge). Text, hashes
(transcript_hash / source_text_hash) and rights fields are never touched (invariant 13, X40).
Dates come only from yt-dlp metadata the owner already holds (``*.info.json`` dirs or JSON
inventories with video_id + upload_date/published_at). The audio-archive manifest has no
publication date (``archived_at`` is download time and is deliberately NOT used). Points that
already carry a ``published_at`` are never overwritten; videos with no source date stay undated.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from services.source_dates import normalize_published_at  # noqa: E402

_DATE_KEYS = ("upload_date", "published_at")
_BATCH = 256


def _row_date(row: dict[str, Any]) -> str | None:
    for key in _DATE_KEYS:
        iso = normalize_published_at(row.get(key))
        if iso:
            return iso
    return None


def _rows_of(doc: Any) -> list[dict[str, Any]]:
    if isinstance(doc, list):
        return [r for r in doc if isinstance(r, dict)]
    if isinstance(doc, dict):
        for key in ("rows", "videos"):
            if isinstance(doc.get(key), list):
                return [r for r in doc[key] if isinstance(r, dict)]
        return [doc]  # a single yt-dlp info.json
    return []


def load_dates(paths: list[Path]) -> dict[str, str]:
    """video_id -> ISO date from info.json dirs / JSON inventories. Conflicting dates raise."""
    files: list[Path] = []
    for p in paths:
        files += sorted(p.glob("*.json")) if p.is_dir() else [p]
    dates: dict[str, str] = {}
    for f in files:
        for row in _rows_of(json.loads(f.read_text(encoding="utf-8"))):
            vid = row.get("video_id") or row.get("id")
            iso = _row_date(row)
            if not vid or not iso:
                continue
            if dates.setdefault(str(vid), iso) != iso:
                raise ValueError(f"conflicting dates for {vid}: {dates[str(vid)]} vs {iso} ({f})")
    return dates


def plan_updates(
    points: Any, dates: dict[str, str]
) -> tuple[dict[str, list[Any]], Counter, list[str]]:
    """Group point ids to stamp by ISO date; count outcomes. Pure, no writes."""
    by_date: dict[str, list[Any]] = {}
    stats: Counter = Counter()
    undated_videos: set[str] = set()
    for pid, payload in points:
        stats["points"] += 1
        if payload.get("published_at"):
            stats["already_dated"] += 1
            continue
        vid = payload.get("video_id")
        iso = dates.get(str(vid)) if vid else None
        if iso:
            by_date.setdefault(iso, []).append(pid)
            stats["to_stamp"] += 1
        else:
            stats["undated"] += 1
            if vid:
                undated_videos.add(str(vid))
    return by_date, stats, sorted(undated_videos)


def scroll_points(client: Any, collection: str) -> Any:
    offset = None
    while True:
        batch, offset = client.scroll(
            collection_name=collection,
            limit=_BATCH,
            offset=offset,
            with_payload=["video_id", "published_at"],
            with_vectors=False,
        )
        for rec in batch:
            yield rec.id, dict(rec.payload or {})
        if offset is None:
            return


def run(
    client: Any,
    collection: str,
    dates: dict[str, str],
    *,
    apply: bool = False,
    snapshot_ref: str | None = None,
) -> dict[str, Any]:
    if apply and not snapshot_ref:
        raise SystemExit("--apply requires --snapshot-ref (take a Qdrant snapshot first)")
    by_date, stats, undated_videos = plan_updates(scroll_points(client, collection), dates)
    if apply:
        for iso, ids in by_date.items():
            for i in range(0, len(ids), _BATCH):
                client.set_payload(
                    collection_name=collection,
                    payload={"published_at": iso},  # the only key written
                    points=ids[i : i + _BATCH],
                )
    return {
        "mode": "APPLY" if apply else "DRY-RUN",
        "collection": collection,
        "dates_known_for_videos": len(dates),
        **stats,
        "undated_video_count": len(undated_videos),
        "sample_undated_videos": undated_videos[:5],
        "sample_stamp": {iso: len(ids) for iso, ids in list(by_date.items())[:5]},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--collection", required=True)
    ap.add_argument("--dates", type=Path, nargs="+", required=True, help="info.json dir(s)/files")
    ap.add_argument("--qdrant-url", default="http://localhost:6333")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--snapshot-ref")
    args = ap.parse_args(argv)
    from qdrant_client import QdrantClient

    report = run(
        QdrantClient(url=args.qdrant_url),
        args.collection,
        load_dates(args.dates),
        apply=args.apply,
        snapshot_ref=args.snapshot_ref,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
