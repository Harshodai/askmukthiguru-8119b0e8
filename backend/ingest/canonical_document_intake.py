"""Register exact document spans for later rights and content review."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from domain.evidence_contract import make_source_id


def _span_coordinates(text: str) -> list[tuple[int, int]]:
    coordinates: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        end = min(start + 1_200, len(text))
        if end < len(text):
            separator = text.rfind("\n", start + 600, end)
            if separator >= 0:
                end = separator + 1
        if text[start:end].strip():
            first = 0 if not coordinates else coordinates[-1][1]
            coordinates.append((first, end))
        start = end
    if coordinates:
        coordinates[-1] = coordinates[-1][0], len(text)
    return coordinates


def register_document(
    client: Any,
    *,
    tenant_id: str,
    corpus_id: str,
    source_identity: str,
    source_url: str,
    title: str,
    text: str,
    tags: list[str],
) -> tuple[str, int]:
    url = urlsplit(source_url)
    if url.scheme not in {"https", "http"} or not url.hostname or url.username is not None:
        raise ValueError("Document intake requires a public source URL")
    if not tenant_id or not text.strip() or "\0" in text:
        raise ValueError("Document intake requires a tenant and nonempty source text")
    coordinates = _span_coordinates(text)
    release = (
        client.rpc(
            "register_evidence_document",
            {
                "p_corpus_id": corpus_id,
                "p_tenant_id": tenant_id,
                "p_source_url": source_url,
                "p_source_identity": source_identity,
                "p_source_id": make_source_id(source_url),
                "p_title": title,
                "p_text": text,
                "p_ranges": [list(pair) for pair in coordinates],
                "p_tags": sorted({tag.strip() for tag in tags if tag.strip()}),
            },
        )
        .execute()
        .data
    )
    return str(UUID(release)), len(coordinates)
