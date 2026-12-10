"""Production export renderers for approved editorial scripts (spec 9.4)."""

from __future__ import annotations

import csv
import io
from typing import Any

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def _format_mm_ss(seconds: float | int | None) -> str:
    if seconds is None:
        return "--:--"
    total = max(0, int(round(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def render_teleprompter(exported: dict[str, Any]) -> str:
    """Render an approved script export into a speaker-labelled teleprompter script."""
    citations = {c["evidence_id"]: c for c in exported.get("citations", []) if c.get("evidence_id")}
    lines: list[str] = [
        f"TITLE: {exported.get('title', '')}",
        f"SCRIPT ID: {exported.get('script_id', '')} | APPROVED BY: {exported.get('approved_by', '')}",
        "",
    ]
    for block in exported.get("blocks", []):
        btype = str(block.get("block_type") or "").replace("_", " ").upper()
        teacher = block.get("teacher_attributed")
        eids = block.get("evidence_ids") or []
        time_spans = []
        for eid in eids:
            cit = citations.get(eid)
            if cit and cit.get("start_time") is not None:
                start = _format_mm_ss(cit.get("start_time"))
                end = _format_mm_ss(cit.get("end_time"))
                time_spans.append(f"{start}-{end}")
        header_parts = [f"[{btype}]"]
        if teacher:
            header_parts.append(f"Speaker: {teacher}")
        if time_spans:
            header_parts.append(f"Time: {', '.join(time_spans)}")
        lines.append(" | ".join(header_parts))
        lines.append(str(block.get("text") or ""))
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def render_shot_list_csv(exported: dict[str, Any]) -> str:
    """Render an approved script export into a formula-safe CSV shot list."""
    citations = {c["evidence_id"]: c for c in exported.get("citations", []) if c.get("evidence_id")}
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=[
            "block_id",
            "block_type",
            "teacher_attributed",
            "evidence_ids",
            "source_url",
            "start_time",
            "end_time",
            "text",
        ],
    )
    writer.writeheader()
    for block in exported.get("blocks", []):
        eids = block.get("evidence_ids") or []
        first = citations.get(eids[0], {}) if eids else {}
        writer.writerow(
            {
                "block_id": _safe_csv_cell(block.get("block_id", "")),
                "block_type": _safe_csv_cell(block.get("block_type", "")),
                "teacher_attributed": _safe_csv_cell(block.get("teacher_attributed") or ""),
                "evidence_ids": _safe_csv_cell(";".join(str(e) for e in eids)),
                "source_url": _safe_csv_cell(first.get("source_url") or ""),
                "start_time": _safe_csv_cell(
                    first.get("start_time") if first.get("start_time") is not None else ""
                ),
                "end_time": _safe_csv_cell(
                    first.get("end_time") if first.get("end_time") is not None else ""
                ),
                "text": _safe_csv_cell(block.get("text", "")),
            }
        )
    return buf.getvalue()
