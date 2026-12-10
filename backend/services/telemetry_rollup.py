"""Pre-purge telemetry analytics rollup & PII-stripped compressed archiving.

Before 90-day retention deletes rows from raw telemetry tables (`chat_queries`,
`chat_responses`, `trigger_events`, `token_usage`, `feedback_events`), this
module aggregates non-PII daily counts/sums into `telemetry_daily_rollups` and
optionally writes PII-stripped diagnostic records to a `zstd`/`gzip` archive.
"""

from __future__ import annotations

import gzip
import json
import logging
import shutil
import subprocess
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PII_FIELDS = frozenset(
    {
        "user_id",
        "anon_user_id",
        "session_id",
        "user_message_id",
        "query_text",
        "response_text",
        "citations",
        "excerpt",
        "message",
        "metadata_json",
        "email",
        "ip_address",
        "trace_payload",
    }
)

_ROLLUP_SOURCE_TABLES = (
    "chat_queries",
    "chat_responses",
    "trigger_events",
    "token_usage",
    "feedback_events",
)

_SUM_INT_FIELDS = (
    "query_count",
    "error_count",
    "distress_trigger_count",
    "hallucination_count",
    "retrieval_hit_count",
    "refusal_count",
    "thumbs_up_count",
    "thumbs_down_count",
    "faithfulness_count",
    "total_tokens_in",
    "total_tokens_out",
    "latency_sum_ms",
    "latency_count",
    "unique_seekers_estimate",
)


def _bucket_date(row: Any) -> str | None:
    if not isinstance(row, dict):
        return None
    ts = row.get("created_at")
    if not isinstance(ts, str) or len(ts) < 10:
        return None
    day = ts[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    return day


def _tenant(row: dict[str, Any]) -> str:
    val = str(row.get("tenant_id") or "").strip()
    return val or "oneness"


def _percentile_int(values: list[int], pct: int) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = int(round((len(ordered) - 1) * (pct / 100.0)))
    idx = max(0, min(idx, len(ordered) - 1))
    return int(ordered[idx])


def strip_pii_for_archive(table: str, row: Any) -> dict[str, Any] | None:
    """Return a non-PII dict for compressed archival, or None if invalid."""
    if not isinstance(row, dict):
        return None
    cleaned = {k: v for k, v in row.items() if k not in _PII_FIELDS}
    cleaned["_table"] = table
    return cleaned


def build_daily_rollups(
    *,
    queries: list[dict[str, Any]] | None = None,
    responses: list[dict[str, Any]] | None = None,
    triggers: list[dict[str, Any]] | None = None,
    token_usage: list[dict[str, Any]] | None = None,
    feedback: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate stale telemetry rows into non-PII daily rollup records."""
    from app.telemetry_db import _is_clip_report, _looks_like_refusal

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    seekers: dict[tuple[str, str], set[str]] = defaultdict(set)
    latencies: dict[tuple[str, str], list[int]] = defaultdict(list)
    has_token_usage_day: set[tuple[str, str]] = set()

    def slot(day: str, tenant: str) -> dict[str, Any]:
        key = (day, tenant)
        if key not in buckets:
            buckets[key] = {
                "bucket_date": day,
                "tenant_id": tenant,
                "query_count": 0,
                "error_count": 0,
                "distress_trigger_count": 0,
                "hallucination_count": 0,
                "retrieval_hit_count": 0,
                "refusal_count": 0,
                "thumbs_up_count": 0,
                "thumbs_down_count": 0,
                "faithfulness_sum": 0.0,
                "faithfulness_count": 0,
                "total_tokens_in": 0,
                "total_tokens_out": 0,
                "estimated_cost_usd": 0.0,
                "latency_sum_ms": 0,
                "latency_count": 0,
                "p50_latency_ms": 0,
                "p95_latency_ms": 0,
                "p99_latency_ms": 0,
                "unique_seekers_estimate": 0,
            }
        return buckets[key]

    query_fallback_tokens: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    query_fallback_cost: dict[tuple[str, str], float] = defaultdict(float)

    for row in queries or []:
        day = _bucket_date(row)
        if not day:
            continue
        tenant = _tenant(row)
        b = slot(day, tenant)
        b["query_count"] += 1
        if row.get("status") == "error":
            b["error_count"] += 1
        lat = row.get("latency_ms")
        if isinstance(lat, (int, float)) and not isinstance(lat, bool) and lat >= 0:
            lat_int = int(round(float(lat)))
            latencies[(day, tenant)].append(lat_int)
            b["latency_sum_ms"] += lat_int
            b["latency_count"] += 1
        uid = row.get("user_id") or row.get("anon_user_id")
        if isinstance(uid, str) and uid:
            seekers[(day, tenant)].add(uid)
        query_fallback_tokens[(day, tenant)][0] += int(row.get("prompt_tokens") or 0)
        query_fallback_tokens[(day, tenant)][1] += int(row.get("completion_tokens") or 0)
        query_fallback_cost[(day, tenant)] += float(row.get("cost_estimate") or 0.0)

    for row in responses or []:
        day = _bucket_date(row)
        if not day:
            continue
        b = slot(day, _tenant(row))
        if row.get("hallucination_flag"):
            b["hallucination_count"] += 1
        cits = row.get("citations")
        if isinstance(cits, list) and len(cits) > 0:
            b["retrieval_hit_count"] += 1
        txt = row.get("response_text")
        if isinstance(txt, str) and _looks_like_refusal(txt):
            b["refusal_count"] += 1
        faith = row.get("faithfulness")
        if isinstance(faith, (int, float)) and not isinstance(faith, bool) and float(faith) > 0.0:
            b["faithfulness_sum"] += float(faith)
            b["faithfulness_count"] += 1

    for row in triggers or []:
        day = _bucket_date(row)
        if not day:
            continue
        if row.get("trigger_name") == "DISTRESS":
            slot(day, _tenant(row))["distress_trigger_count"] += 1

    for row in token_usage or []:
        day = _bucket_date(row)
        if not day:
            continue
        tenant = _tenant(row)
        key = (day, tenant)
        has_token_usage_day.add(key)
        b = slot(day, tenant)
        b["total_tokens_in"] += int(row.get("tokens_in") or 0)
        b["total_tokens_out"] += int(row.get("tokens_out") or 0)
        b["estimated_cost_usd"] += float(row.get("cost_usd") or 0.0)

    for row in feedback or []:
        day = _bucket_date(row)
        if not day:
            continue
        if _is_clip_report(row):
            continue
        rating = row.get("rating")
        if rating is None:
            continue
        b = slot(day, _tenant(row))
        if rating > 0:
            b["thumbs_up_count"] += 1
        elif rating <= 0:
            b["thumbs_down_count"] += 1

    for key, b in buckets.items():
        if key not in has_token_usage_day:
            b["total_tokens_in"] += query_fallback_tokens[key][0]
            b["total_tokens_out"] += query_fallback_tokens[key][1]
            b["estimated_cost_usd"] += query_fallback_cost[key]
        b["estimated_cost_usd"] = round(float(b["estimated_cost_usd"]), 6)
        b["faithfulness_sum"] = round(float(b["faithfulness_sum"]), 6)
        b["unique_seekers_estimate"] = len(seekers[key])
        lats = latencies[key]
        if lats:
            b["p50_latency_ms"] = _percentile_int(lats, 50)
            b["p95_latency_ms"] = _percentile_int(lats, 95)
            b["p99_latency_ms"] = _percentile_int(lats, 99)

    return [buckets[k] for k in sorted(buckets)]


def merge_rollup_row(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    """Combine a newly aggregated rollup chunk into an existing day row."""
    if not isinstance(existing, dict) or not existing:
        merged = dict(incoming)
        merged["updated_at"] = datetime.now(UTC).isoformat()
        return merged

    merged = {
        "bucket_date": incoming["bucket_date"],
        "tenant_id": incoming["tenant_id"],
        "updated_at": datetime.now(UTC).isoformat(),
    }
    for field in _SUM_INT_FIELDS:
        merged[field] = int(existing.get(field) or 0) + int(incoming.get(field) or 0)
    merged["faithfulness_sum"] = round(
        float(existing.get("faithfulness_sum") or 0.0)
        + float(incoming.get("faithfulness_sum") or 0.0),
        6,
    )
    merged["estimated_cost_usd"] = round(
        float(existing.get("estimated_cost_usd") or 0.0)
        + float(incoming.get("estimated_cost_usd") or 0.0),
        6,
    )
    old_cnt = int(existing.get("latency_count") or 0)
    new_cnt = int(incoming.get("latency_count") or 0)
    tot_cnt = old_cnt + new_cnt
    for pfield in ("p50_latency_ms", "p95_latency_ms", "p99_latency_ms"):
        if tot_cnt > 0:
            merged[pfield] = int(
                round(
                    (
                        int(existing.get(pfield) or 0) * old_cnt
                        + int(incoming.get(pfield) or 0) * new_cnt
                    )
                    / tot_cnt
                )
            )
        else:
            merged[pfield] = 0
    return merged


def write_compressed_archive(
    records_by_table: dict[str, list[dict[str, Any]]],
    archive_dir: str | Path,
    *,
    cutoff: str,
) -> Path | None:
    """Write PII-stripped telemetry records as zstd (else gzip) compressed NDJSON."""
    lines: list[str] = []
    for table, rows in records_by_table.items():
        for row in rows:
            cleaned = strip_pii_for_archive(table, row)
            if cleaned is not None:
                lines.append(json.dumps(cleaned, default=str, ensure_ascii=False))
    if not lines:
        return None

    out_dir = Path(archive_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    cutoff_tag = cutoff[:10].replace("-", "")
    payload = ("\n".join(lines) + "\n").encode("utf-8")

    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        zst_path = out_dir / f"telemetry_before_{cutoff_tag}_{stamp}.jsonl.zst"
        proc = subprocess.run(
            [zstd_bin, "-19", "-q", "-c"],
            input=payload,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            zst_path.write_bytes(proc.stdout)
            return zst_path

    gz_path = out_dir / f"telemetry_before_{cutoff_tag}_{stamp}.jsonl.gz"
    gz_path.write_bytes(gzip.compress(payload, compresslevel=9))
    return gz_path


def _fetch_stale_rows(supabase: Any, table: str, cutoff: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    start = 0
    page_size = 1000
    while True:
        res = (
            supabase.table(table)
            .select("*")
            .lt("created_at", cutoff)
            .order("created_at")
            .range(start, start + page_size - 1)
            .execute()
        )
        batch = res.data or []
        if not isinstance(batch, list) or not batch:
            break
        dict_batch = [r for r in batch if isinstance(r, dict) and _bucket_date(r) is not None]
        rows.extend(dict_batch)
        if len(batch) < page_size:
            break
        start += page_size
    return rows


def rollup_and_archive_before_purge(
    supabase: Any,
    cutoff: str,
    *,
    dry_run: bool = False,
    archive_dir: str | None = None,
) -> dict[str, Any]:
    """Compute and persist daily rollups (and optional archive) before deleting stale rows."""
    stale_by_table: dict[str, list[dict[str, Any]]] = {}
    for table in _ROLLUP_SOURCE_TABLES:
        try:
            rows = _fetch_stale_rows(supabase, table, cutoff)
            if rows:
                stale_by_table[table] = rows
        except Exception as exc:
            logger.debug("Telemetry rollup fetch skipped for %s: %s", table, type(exc).__name__)

    if not stale_by_table:
        return {"days_rolled_up": 0, "archive_path": None}

    rollups = build_daily_rollups(
        queries=stale_by_table.get("chat_queries"),
        responses=stale_by_table.get("chat_responses"),
        triggers=stale_by_table.get("trigger_events"),
        token_usage=stale_by_table.get("token_usage"),
        feedback=stale_by_table.get("feedback_events"),
    )
    if dry_run or not rollups:
        return {"days_rolled_up": len(rollups), "archive_path": None}

    existing_rows = (
        supabase.table("telemetry_daily_rollups")
        .select("*")
        .in_("bucket_date", [r["bucket_date"] for r in rollups])
        .execute()
        .data
        or []
    )
    existing_map = {
        (str(r.get("bucket_date") or "")[:10], _tenant(r)): r
        for r in existing_rows
        if isinstance(r, dict)
    }
    merged = [
        merge_rollup_row(existing_map.get((r["bucket_date"], r["tenant_id"])), r) for r in rollups
    ]
    supabase.table("telemetry_daily_rollups").upsert(
        merged, on_conflict="bucket_date,tenant_id"
    ).execute()

    # Read through Settings (not os.environ) so the value is declared, validated and
    # visible in .env.example (settings guard: test_no_direct_os_environ_in_owned_modules).
    from app.config import settings

    target_archive = (
        archive_dir if archive_dir is not None else settings.telemetry_archive_dir
    ).strip()
    archive_path = (
        str(write_compressed_archive(stale_by_table, target_archive, cutoff=cutoff) or "") or None
        if target_archive
        else None
    )
    return {"days_rolled_up": len(merged), "archive_path": archive_path}
