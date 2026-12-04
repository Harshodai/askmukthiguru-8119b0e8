#!/usr/bin/env python3
"""Ops control for the personal-data restore serving fence (plan section 26.5.6).

Real: drives the production fence module and the shared erasure core.
Not proven here: that the receipt ledger imported into the restored database is
complete/authentic (hosted ledger authenticity is an open item), which is why
`clear` demands an operator-attested --ledger-through.

Restore runbook order:
  1. restore the snapshot into Postgres (API NOT yet serving personal data)
  2. import the preserved erasure-receipt ledger into memory_deletion_receipts
  3. restore_fence.py set --watermark <snapshot time> --reason "<why>"
  4. start the API (personal routes now answer 503 "restore replay pending")
  5. restore_fence.py replay      # replays each pending receipt, records markers
  6. restore_fence.py clear --ledger-through <a time at or after the replay>
     (the replay writes its own receipts, so the attested ledger must cover
     them; an earlier time is refused by the database guard)
Apply migration 20261204100000 BEFORE deploying code that reads the fence:
without the table every personal-data route answers 503 by design.
Run `set` BEFORE the API serves: until it runs, a restored DB that still says
'clear' would serve unreplayed data.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from services.personalization import restore_fence as rf  # noqa: E402


def _ts(value: str) -> datetime:
    """Argparse type: strict timezone-aware ISO timestamp, never a guessed zone."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError(
            "timestamp must include a timezone, e.g. 2026-12-04T00:00:00Z"
        )
    return parsed


async def _replay(client, container) -> int:
    """Replay every pending completed receipt through the shared erasure core.

    Why the shared core: a second erasure implementation would be a second thing
    to keep correct; the receipt only proves WHO was erased, the core does it.
    """
    from app.api.memory import delete_all_memory_endpoint

    pending = rf.pending_receipts(client)
    replayed = 0
    for receipt_id in pending:
        rows = rf._rows(
            client.table(rf.RECEIPT_TABLE)
            .select("id,user_id,status")
            .eq("id", receipt_id)
            .limit(2)
            .execute()
        )
        if len(rows) != 1 or rows[0].get("status") != "completed":
            # partial_failure (or odd) receipts stay unverified so the fence
            # stays closed until a human resolves them.
            print(f"SKIP {receipt_id}: not a completed receipt; fence stays closed")
            continue
        result = await delete_all_memory_endpoint(
            user={"id": rows[0]["user_id"]}, _tenant=None, container=container
        )
        rf.record_verified_replay(client, receipt_id, dict(result))
        # Why a second marker: the replay writes its OWN completed receipt dated
        # after the watermark. The DB clear-guard counts every receipt in the
        # window, so without this the fence could never clear (review blocker
        # 2026-12-04). It is the output of the verified replay just recorded.
        own_receipt = result.get("receipt_id")
        if not own_receipt:
            raise rf.RestoreFenceError("Erasure core returned no receipt id for the replay")
        rf.record_verified_replay(client, str(own_receipt), dict(result))
        replayed += 1
    return replayed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("--watermark", type=_ts, required=True)
    s.add_argument("--reason", required=True)
    sub.add_parser("status")
    sub.add_parser("replay")
    c = sub.add_parser("clear")
    c.add_argument("--ledger-through", type=_ts, required=True)
    args = ap.parse_args(argv)

    from app.dependencies import get_container

    container = get_container()
    client = container.supabase_client
    try:
        if args.cmd == "set":
            rf.set_fence(client, snapshot_watermark=args.watermark, reason=args.reason)
        elif args.cmd == "replay":
            print(f"replayed {asyncio.run(_replay(client, container))} receipt(s)")
        elif args.cmd == "clear":
            # redis_url: refuse to clear while the imported ledger lags the
            # external mark (re-review 2026-12-04).
            from app.config import settings

            rf.clear_fence(
                client,
                ledger_high_water=args.ledger_through,
                redis_url=getattr(settings, "redis_url", None),
            )
        fence = rf.read_fence(client)
        print(f"state={fence['state']} pending={len(rf.pending_receipts(client))}")
        return 0
    except rf.RestoreFenceError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
