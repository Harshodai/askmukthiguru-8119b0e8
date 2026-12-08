"""Dry-run-by-default collector for unregistered, aged tenant PDF objects.

Usage (from backend/): python3 -m scripts.ops.collect_pdf_orphans --tenant T [--apply]
Nothing is deleted without --apply; see ingest/pdf_reconciliation.py for the fence.
"""

from __future__ import annotations

import argparse

from app.config import settings
from ingest.pdf_reconciliation import MIN_GRACE_S, collect_orphans, recover_stale_claims


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry-run)")
    ap.add_argument("--grace-hours", type=float, default=MIN_GRACE_S / 3600)
    ap.add_argument("--batch-size", type=int, default=100)
    ap.add_argument(
        "--enable-deletion",
        action="store_true",
        help="lift the safety hold for apply/recover (needs --apply)",
    )
    ap.add_argument(
        "--recover", action="store_true", help="resolve stale claims instead of collecting"
    )
    args = ap.parse_args()
    from app.telemetry_db import _get_client

    client = _get_client()
    if client is None:
        raise SystemExit("Canonical evidence store is unavailable")
    if args.recover:
        results = recover_stale_claims(
            client,
            settings.canonical_pdf_storage_dir,
            args.tenant,
            apply=args.apply,
            recovery_enabled=args.enable_deletion,
            grace_s=args.grace_hours * 3600,
            limit=args.batch_size,
        )
    else:
        results = collect_orphans(
            client,
            settings.canonical_pdf_storage_dir,
            args.tenant,
            apply=args.apply,
            grace_s=args.grace_hours * 3600,
            batch_size=args.batch_size,
            deletion_enabled=args.enable_deletion,
            actor="ops:collect_pdf_orphans",
        )
    for r in results:
        print(f"{r.outcome}\t{r.source_sha256}")


if __name__ == "__main__":
    main()
