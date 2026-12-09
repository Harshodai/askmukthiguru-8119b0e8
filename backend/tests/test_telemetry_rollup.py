"""Tests for pre-purge telemetry daily rollups, compressed archives, and KPI/timeseries blending."""

from __future__ import annotations

import asyncio
import gzip
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from services.telemetry_rollup import (
    build_daily_rollups,
    merge_rollup_row,
    rollup_and_archive_before_purge,
    strip_pii_for_archive,
    write_compressed_archive,
)


def test_strip_pii_for_archive_removes_sensitive_fields() -> None:
    row = {
        "id": "r1",
        "user_id": "u-secret",
        "anon_user_id": "a-secret",
        "session_id": "s-secret",
        "query_text": "my private question",
        "response_text": "private response",
        "citations": [{"video_id": "v1", "text": "quote"}],
        "status": "ok",
        "latency_ms": 420,
        "created_at": "2026-08-01T10:00:00Z",
    }
    cleaned = strip_pii_for_archive("chat_queries", row)
    assert cleaned is not None
    assert cleaned["_table"] == "chat_queries"
    assert cleaned["status"] == "ok"
    assert cleaned["latency_ms"] == 420
    for banned in (
        "user_id",
        "anon_user_id",
        "session_id",
        "query_text",
        "response_text",
        "citations",
    ):
        assert banned not in cleaned


def test_build_daily_rollups_aggregates_counts_costs_and_percentiles() -> None:
    rows = build_daily_rollups(
        queries=[
            {
                "id": "q1",
                "user_id": "u1",
                "latency_ms": 100,
                "status": "ok",
                "created_at": "2026-08-01T08:00:00Z",
            },
            {
                "id": "q2",
                "anon_user_id": "a2",
                "latency_ms": 500,
                "status": "error",
                "created_at": "2026-08-01T09:00:00Z",
            },
            {
                "id": "q3",
                "user_id": "u1",
                "latency_ms": 900,
                "status": "ok",
                "created_at": "2026-08-01T10:00:00Z",
            },
        ],
        responses=[
            {
                "hallucination_flag": False,
                "citations": [{"url": "https://youtu.be/abc"}],
                "response_text": "Silence heals the restless mind.",
                "faithfulness": 0.9,
                "created_at": "2026-08-01T08:00:01Z",
            },
            {
                "hallucination_flag": True,
                "citations": [],
                "response_text": "I don't have a verified verbatim teaching for this question.",
                "faithfulness": 0.0,
                "created_at": "2026-08-01T09:00:01Z",
            },
        ],
        triggers=[
            {"trigger_name": "DISTRESS", "created_at": "2026-08-01T09:00:02Z"},
        ],
        token_usage=[
            {
                "tokens_in": 120,
                "tokens_out": 80,
                "cost_usd": 0.015,
                "created_at": "2026-08-01T08:00:02Z",
            }
        ],
        feedback=[
            {"rating": 1, "metadata_json": {}, "created_at": "2026-08-01T08:00:05Z"},
            {
                "rating": -1,
                "metadata_json": {"kind": "clip_report"},
                "created_at": "2026-08-01T08:00:06Z",
            },
            {"rating": -1, "metadata_json": {}, "created_at": "2026-08-01T10:00:05Z"},
        ],
    )
    assert len(rows) == 1
    r = rows[0]
    assert r["bucket_date"] == "2026-08-01"
    assert r["query_count"] == 3
    assert r["error_count"] == 1
    assert r["unique_seekers_estimate"] == 2
    assert r["distress_trigger_count"] == 1
    assert r["hallucination_count"] == 1
    assert r["retrieval_hit_count"] == 1
    assert r["refusal_count"] == 1
    assert r["thumbs_up_count"] == 1
    assert r["thumbs_down_count"] == 1
    assert r["total_tokens_in"] == 120
    assert r["total_tokens_out"] == 80
    assert r["estimated_cost_usd"] == 0.015
    assert r["p50_latency_ms"] == 500
    assert r["latency_count"] == 3


def test_merge_rollup_row_combines_incremental_batches() -> None:
    first = build_daily_rollups(
        queries=[
            {"id": "q1", "latency_ms": 200, "status": "ok", "created_at": "2026-08-02T01:00:00Z"}
        ],
        token_usage=[
            {
                "tokens_in": 50,
                "tokens_out": 20,
                "cost_usd": 0.01,
                "created_at": "2026-08-02T01:00:00Z",
            }
        ],
    )[0]
    second = build_daily_rollups(
        queries=[
            {"id": "q2", "latency_ms": 400, "status": "error", "created_at": "2026-08-02T02:00:00Z"}
        ],
        token_usage=[
            {
                "tokens_in": 30,
                "tokens_out": 10,
                "cost_usd": 0.02,
                "created_at": "2026-08-02T02:00:00Z",
            }
        ],
    )[0]
    merged = merge_rollup_row(first, second)
    assert merged["query_count"] == 2
    assert merged["error_count"] == 1
    assert merged["total_tokens_in"] == 80
    assert merged["total_tokens_out"] == 30
    assert merged["estimated_cost_usd"] == 0.03
    assert merged["p50_latency_ms"] == 300


def test_write_compressed_archive_decompressed_roundtrip_without_pii(tmp_path: Path) -> None:
    archive = write_compressed_archive(
        {
            "chat_queries": [
                {
                    "id": "q1",
                    "user_id": "u-hidden",
                    "query_text": "secret",
                    "status": "ok",
                    "latency_ms": 150,
                    "created_at": "2026-08-03T00:00:00Z",
                }
            ]
        },
        tmp_path,
        cutoff="2026-09-01T00:00:00Z",
    )
    assert archive is not None and archive.exists()
    if archive.suffix == ".zst":
        proc = subprocess.run(
            ["zstd", "-d", "-q", "-c", str(archive)], capture_output=True, check=True
        )
        raw = proc.stdout.decode("utf-8")
    else:
        raw = gzip.decompress(archive.read_bytes()).decode("utf-8")
    parsed = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert len(parsed) == 1
    assert parsed[0]["_table"] == "chat_queries"
    assert parsed[0]["status"] == "ok"
    assert "user_id" not in parsed[0]
    assert "query_text" not in parsed[0]


class _FakeQuery:
    def __init__(self, rows: list[dict], *, count: int | None = None) -> None:
        self._rows = list(rows)
        self._count = count
        self.lt_calls: list[tuple[str, str]] = []
        self.in_calls: list[tuple[str, list]] = []

    def select(self, *args, **kwargs):
        return self

    def delete(self, *args, **kwargs):
        return self

    def eq(self, *args, **kwargs):
        return self

    def gte(self, *args, **kwargs):
        return self

    def lte(self, *args, **kwargs):
        return self

    def lt(self, col, val):
        self.lt_calls.append((col, val))
        return self

    def in_(self, col, vals):
        self.in_calls.append((col, list(vals)))
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def range(self, start, end):
        self._rows = self._rows[start : end + 1]
        return self

    def upsert(self, payload, **kwargs):
        self._upsert_payload = payload
        return self

    def execute(self):
        return SimpleNamespace(
            data=getattr(self, "_upsert_payload", self._rows),
            count=self._count if self._count is not None else len(self._rows),
        )


def test_rollup_and_archive_before_purge_persists_rollup_and_writes_archive(tmp_path: Path) -> None:
    tables = {
        "chat_queries": [
            {
                "id": "q1",
                "user_id": "u1",
                "latency_ms": 240,
                "status": "ok",
                "created_at": "2026-07-01T12:00:00Z",
            }
        ],
        "chat_responses": [],
        "trigger_events": [],
        "token_usage": [
            {
                "tokens_in": 40,
                "tokens_out": 60,
                "cost_usd": 0.005,
                "created_at": "2026-07-01T12:00:01Z",
            }
        ],
        "feedback_events": [],
        "telemetry_daily_rollups": [],
    }
    upserted: list[dict] = []

    class FakeClient:
        def table(self, name: str):
            q = _FakeQuery(tables.get(name, []))
            if name == "telemetry_daily_rollups":
                orig_upsert = q.upsert

                def capture(payload, **kwargs):
                    upserted.extend(payload)
                    return orig_upsert(payload, **kwargs)

                q.upsert = capture  # type: ignore[method-assign]
            return q

    res = rollup_and_archive_before_purge(
        FakeClient(),
        "2026-08-01T00:00:00Z",
        dry_run=False,
        archive_dir=str(tmp_path),
    )
    assert res["days_rolled_up"] == 1
    assert len(upserted) == 1
    assert upserted[0]["bucket_date"] == "2026-07-01"
    assert upserted[0]["query_count"] == 1
    assert res["archive_path"] is not None
    assert Path(res["archive_path"]).exists()


def test_get_kpis_and_timeseries_blend_historical_rollups_with_live_rows(monkeypatch) -> None:
    from app import telemetry_db

    live_queries = [
        {
            "id": "live-1",
            "user_id": "u-live",
            "latency_ms": 100,
            "status": "ok",
            "created_at": "2026-12-08T10:00:00Z",
        }
    ]
    rollups = [
        {
            "bucket_date": "2026-07-01",
            "tenant_id": "oneness",
            "query_count": 4,
            "error_count": 1,
            "distress_trigger_count": 1,
            "hallucination_count": 1,
            "retrieval_hit_count": 3,
            "refusal_count": 1,
            "thumbs_up_count": 2,
            "thumbs_down_count": 0,
            "faithfulness_sum": 0.0,
            "faithfulness_count": 0,
            "total_tokens_in": 400,
            "total_tokens_out": 200,
            "estimated_cost_usd": 0.04,
            "latency_sum_ms": 1200,
            "latency_count": 4,
            "p50_latency_ms": 300,
            "p95_latency_ms": 500,
            "p99_latency_ms": 600,
            "unique_seekers_estimate": 3,
        }
    ]
    tables = {
        "chat_queries": live_queries,
        "chat_responses": [
            {
                "hallucination_flag": False,
                "citations": [{"url": "https://x"}],
                "response_text": "ok",
                "faithfulness": 0.9,
            }
        ],
        "trigger_events": [],
        "token_usage": [
            {
                "tokens_in": 100,
                "tokens_out": 50,
                "cost_usd": 0.01,
                "created_at": "2026-12-08T10:00:00Z",
            }
        ],
        "feedback_events": [{"rating": 1, "metadata_json": {}}],
        "telemetry_daily_rollups": rollups,
    }
    fake = MagicMock()
    fake.table.side_effect = lambda name: _FakeQuery(tables.get(name, []))
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: fake)

    kpis = asyncio.run(
        telemetry_db.get_kpis(from_date="2026-07-01T00:00:00Z", to_date="2026-12-09T00:00:00Z")
    )
    assert kpis["total_queries"] == 5
    assert kpis["total_seekers"] == 4
    assert kpis["total_tokens_in"] == 500
    assert kpis["total_tokens_out"] == 250
    assert kpis["estimated_cost_usd"] == 0.05

    series = asyncio.run(
        telemetry_db.get_timeseries_data(
            "queries",
            from_date="2026-07-01T00:00:00Z",
            to_date="2026-12-09T00:00:00Z",
            buckets=4,
        )
    )
    assert sum(point["value"] for point in series) == 5
