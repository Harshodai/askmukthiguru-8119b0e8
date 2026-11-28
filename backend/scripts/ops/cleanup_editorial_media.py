"""Operator dry-run and retention reaper for disposable editorial media artifacts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.telemetry_db import _get_client  # noqa: E402
from services.editorial.media_render import EditorialMediaStore, editorial_media_root  # noqa: E402
from services.editorial.media_retention import (  # noqa: E402
    EditorialMediaRetentionPolicy,
    run_editorial_media_retention,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect or clean disposable editorial media artifacts under EDITORIAL_MEDIA_ROOT/artifacts."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Remove eligible artifacts when EDITORIAL_MEDIA_RETENTION_ENABLED=true (default is dry-run).",
    )
    args = parser.parse_args(argv)

    policy = EditorialMediaRetentionPolicy.from_settings()
    report = run_editorial_media_retention(
        EditorialMediaStore(_get_client()),
        editorial_media_root(),
        policy=policy,
        dry_run=not args.apply,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
