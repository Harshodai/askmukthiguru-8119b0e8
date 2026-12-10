"""Source-provided publication dates (ED-12). Normalises only; never guesses or defaults."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

_YT_DLP = re.compile(r"^(\d{4})(\d{2})(\d{2})$")  # yt-dlp upload_date, e.g. 20230330
DATE_FIELDS = ("published_at", "upload_date", "recorded_at")


def normalize_published_at(raw: Any) -> str | None:
    """Return an ISO date/datetime string for a source-provided value, else None.

    Accepts yt-dlp ``YYYYMMDD`` and ISO 8601. Anything unparseable is dropped (absent beats wrong).
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    m = _YT_DLP.match(s)
    try:
        if m:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        return datetime.fromisoformat(s.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def date_provenance(payload: dict[str, Any]) -> dict[str, str]:
    """Provenance entries for whichever date fields the payload carries; empty when none."""
    out: dict[str, str] = {}
    for field in DATE_FIELDS:
        iso = normalize_published_at(payload.get(field))
        if iso:
            out[field] = iso
    return out
