"""Durable failed-source ledger for the legacy ingestion pipeline (A1).

Why: only the canonical corpus_sync_outbox had lease/retry/dead-letter. A legacy
playlist member that failed was reported once in the job result and then lost, so
recovery meant re-running the whole playlist. This reuses IngestionCheckpoint
(Redis -> Supabase -> JSON file, whichever tier is live) instead of a new store.

One record per source, keyed on (corpus, source identity): a repeat failure upserts
and bumps attempt_count. Records carry status="failed", which IngestionCheckpoint
already treats as NOT processed, so a ledger row can never make a source look ingested.
"""

from __future__ import annotations

import time
from typing import Any, Optional

from ingest.handlers.checkpoint import IngestionCheckpoint

_PREFIX = "failed_source:"
PENDING = "pending"
REPLAYED = "replayed"


class FailedSourceLedger:
    def __init__(self, checkpoint: IngestionCheckpoint, corpus_id: str) -> None:
        self._ckpt = checkpoint
        self._corpus_id = corpus_id

    def _key(self, source_identity: str) -> str:
        return f"{_PREFIX}{self._corpus_id}:{source_identity}"

    def record_failure(
        self,
        source_identity: str,
        *,
        error: str,
        error_class: str,
        source_url: str = "",
        playlist_url: Optional[str] = None,
        index: Optional[int] = None,
        total: Optional[int] = None,
    ) -> dict[str, Any]:
        # ponytail: read-then-write is not atomic across workers; a lost increment
        # under a concurrent double failure is acceptable for an attempt counter.
        key = self._key(source_identity)
        prev = self._ckpt.get(key) or {}
        now = time.time()
        rec = {
            "status": "failed",  # checkpoint contract: failed != processed
            "kind": "legacy_ingest_failed_source",
            "state": PENDING,
            "corpus_id": self._corpus_id,
            "source_identity": source_identity,
            "source_url": source_url,
            "playlist_url": playlist_url,
            "index": index,
            "total": total,
            "error_class": error_class,
            "error": str(error)[:2000],
            "attempt_count": int(prev.get("attempt_count", 0)) + 1,
            "first_failed_at": prev.get("first_failed_at", now),
            "last_failed_at": now,
        }
        self._ckpt.save(key, rec)
        return rec

    def pending(self) -> list[dict[str, Any]]:
        rows = self._ckpt.list_prefix(f"{_PREFIX}{self._corpus_id}:")
        return sorted(
            (r for r in rows.values() if r.get("state") == PENDING),
            key=lambda r: (r.get("first_failed_at", 0), r.get("source_identity", "")),
        )

    def mark_replayed(self, record: dict[str, Any]) -> None:
        self._ckpt.save(
            self._key(record["source_identity"]),
            {**record, "state": REPLAYED, "replayed_at": time.time()},
        )

    def note_replay_failure(self, record: dict[str, Any], error: str, error_class: str) -> None:
        self.record_failure(
            record["source_identity"],
            error=error,
            error_class=error_class,
            source_url=record.get("source_url", ""),
            playlist_url=record.get("playlist_url"),
            index=record.get("index"),
            total=record.get("total"),
        )
