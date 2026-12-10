#!/usr/bin/env python3
"""Replay legacy-ingest failed sources recorded by FailedSourceLedger (A1).

Idempotent: a record is marked "replayed" on success and is never ingested again, so
running this twice ingests each source at most once. A failed replay stays pending
with attempt_count + 1. Default is a dry run; --apply ingests.

    PYTHONPATH=/app python /app/scripts/ops/replay_failed_ingest.py            # list only
    PYTHONPATH=/app python /app/scripts/ops/replay_failed_ingest.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from ingest.failed_sources import FailedSourceLedger  # noqa: E402

_OK = ("ok", "success")


async def replay_pending(
    ledger: FailedSourceLedger,
    ingest: Callable[[str], Awaitable[dict[str, Any]]],
) -> dict[str, int]:
    """Re-ingest each pending source once; update its record. Returns counts."""
    replayed = failed = 0
    for rec in ledger.pending():
        try:
            result = await ingest(rec["source_url"])
        except Exception as exc:  # recorded, not swallowed: the row stays pending
            ledger.note_replay_failure(rec, str(exc), type(exc).__name__)
            failed += 1
            continue
        if isinstance(result, dict) and result.get("status") in _OK:
            ledger.mark_replayed(rec)
            replayed += 1
        else:
            msg = (
                result.get("message", "replay failed")
                if isinstance(result, dict)
                else "replay failed"
            )
            ledger.note_replay_failure(rec, str(msg), "ReplayNotSuccessful")
            failed += 1
    return {"replayed": replayed, "failed": failed}


async def _main(apply: bool) -> int:
    from app.config import settings
    from app.dependencies import get_container
    from ingest.handlers.checkpoint import IngestionCheckpoint

    ledger = FailedSourceLedger(IngestionCheckpoint(), settings.default_corpus_id)
    pending = ledger.pending()
    for rec in pending:
        print(
            f"{rec['source_identity']} attempts={rec['attempt_count']} "
            f"{rec['error_class']}: {rec['error'][:120]}"
        )
    print(f"{len(pending)} pending")
    if not apply:
        return 0
    pipeline = get_container().ingestion
    summary = await replay_pending(ledger, lambda u: pipeline.ingest_url(u))
    print(summary)
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="actually re-ingest (default: list)")
    sys.exit(asyncio.run(_main(ap.parse_args().apply)))
