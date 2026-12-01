#!/usr/bin/env python3
"""Create a read-only preflight/checkpoint for a governed Qdrant collection build.

This command reads a local PostgreSQL canonical registry and local Qdrant
metadata. It never creates or changes a Qdrant collection, drains the outbox,
changes application configuration, writes Redis, or promotes a release. The
output is a new local JSON checkpoint containing eligible evidence identities
and deterministic point IDs, but no source text.

Required environment:
  LOCAL_CANONICAL_EVIDENCE_DSN  local PostgreSQL DSN (loopback host only)
Optional environment:
  LOCAL_QDRANT_URL               local Qdrant URL (default localhost:6333)
  QDRANT_READ_ONLY_API_KEY       Qdrant read key, if configured

Example:
  python scripts/ops/plan_governed_qdrant_release.py \
      --tenant example-tenant --corpus example-corpus \
      --target-collection governed_evidence_example_corpus_r2 \
      --output /private/tmp/governed-evidence-r2-plan.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, uuid5

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import settings  # noqa: E402
from app.index_fingerprint import build_index_fingerprint  # noqa: E402

_TARGET_RE = re.compile(r"^governed_evidence_[a-z0-9][a-z0-9_-]{0,120}$")
_LOOPBACKS = {"localhost", "127.0.0.1", "::1"}
_PAYLOAD_INDEXES = {
    "tenant_id": "keyword",
    "corpus_id": "keyword",
    "evidence_id": "keyword",
    "release_id": "keyword",
    "source_id": "keyword",
    "source_type": "keyword",
    "domain_rights_status": "keyword",
    "speaker_verified": "bool",
    "guru_id": "keyword",
}


class ReleasePlanError(ValueError):
    """Input cannot safely describe a governed candidate release."""


def projection_point_id(row: dict[str, Any]) -> str:
    """Match GovernedQdrantProjection's stable tenant/corpus/evidence/release ID."""
    scope = {
        "tenant_id": row["tenant_id"],
        "corpus_id": row["corpus_id"],
        "evidence_id": row["evidence_id"],
        "release_id": str(row["release_id"]),
    }
    # Keep byte-for-byte parity with GovernedQdrantProjection's json.dumps.
    encoded = json.dumps(scope, sort_keys=True)
    return str(uuid5(NAMESPACE_URL, "governed-evidence:" + encoded))


def _sha256_json(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_chunker_version(value: str) -> bool:
    """Accept declared real chunkers and honest historical unknowns only."""
    if value in {"adaptive_v1", "semantic_v1", "unknown_legacy"}:
        return True
    return any(
        value.startswith(prefix) and len(value) > len(prefix)
        for prefix in ("boundary_v1:", "recursive_v1:")
    )


def _speaker_review_fingerprint(row: dict[str, Any]) -> str:
    """Bind review identity and decision state without copying reviewer data."""
    return _sha256_json(
        {
            "evidence_id": row.get("evidence_id"),
            "teacher_id": row.get("teacher_id"),
            "reviewer_id": str(row.get("reviewer_id")) if row.get("reviewer_id") else None,
            "evidence_ref": row.get("evidence_ref"),
            "reviewed_at": str(row.get("reviewed_at")) if row.get("reviewed_at") else None,
        }
    )


def validate_target(
    *, target: str, active_collection: str, collections: set[str], aliases: set[str]
) -> None:
    if not _TARGET_RE.fullmatch(target):
        raise ReleasePlanError("target must be a dedicated governed_evidence_* physical collection")
    if target == active_collection:
        raise ReleasePlanError("candidate target must differ from the current read/write collection")
    if target in collections:
        raise ReleasePlanError("candidate target already exists; refusing to reuse a collection")
    if target in aliases:
        raise ReleasePlanError("candidate target is an alias; a physical collection is required")


def build_checkpoint(
    *,
    rows: list[dict[str, Any]],
    tenant: str,
    corpus: str,
    target: str,
    active_collection: str,
    collections: set[str],
    aliases: set[str],
    dense_dimension: int,
    index_contract: dict[str, Any],
    outbox_watermark: int,
) -> dict[str, Any]:
    """Build deterministic candidate identities from a read-only registry snapshot."""
    validate_target(
        target=target,
        active_collection=active_collection,
        collections=collections,
        aliases=aliases,
    )
    if not tenant.strip() or not corpus.strip():
        raise ReleasePlanError("explicit tenant and corpus are required")
    if dense_dimension <= 0:
        raise ReleasePlanError("embedding dimension must be positive")
    if not rows:
        raise ReleasePlanError("no canonical evidence rows found for the requested scope")

    rejected: Counter[str] = Counter()
    eligible: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if row.get("tenant_id") != tenant or row.get("corpus_id") != corpus:
            rejected["scope_mismatch"] += 1
            continue
        if row.get("status") != "active" or row.get("withdrawn_at") is not None:
            rejected["release_not_active"] += 1
            continue
        if row.get("rights_status") != "licensed" or not str(
            row.get("rights_basis_ref") or ""
        ).strip():
            rejected["rights_not_licensed_or_unreferenced"] += 1
            continue
        if not row.get("approved_by") or not row.get("approved_at"):
            rejected["release_approval_missing"] += 1
            continue
        if (
            not row.get("evidence_id")
            or not row.get("source_id")
            or not row.get("release_id")
            or not row.get("content_hash")
            or row.get("content_hash") != row.get("computed_content_hash", row.get("content_hash"))
            or row.get("canonical_uri") != row.get("source_url")
            or row.get("release_checksum") != row.get("content_checksum")
            or str(row.get("source_version")) != str(row.get("release_version"))
            or row.get("verification_status") in {"quarantined", "revoked"}
            or not _valid_chunker_version(str(row.get("chunker_version") or ""))
        ):
            rejected["source_version_or_checksum_mismatch"] += 1
            continue
        eid = str(row["evidence_id"])
        if eid in seen:
            raise ReleasePlanError(f"duplicate canonical evidence id in scope: {eid}")
        seen.add(eid)
        eligible.append(row)

    if not eligible:
        raise ReleasePlanError("no active, licensed, approved, integrity-valid evidence to plan")

    planned: list[dict[str, Any]] = []
    for row in sorted(eligible, key=lambda item: (str(item["source_id"]), str(item["evidence_id"]))):
        planned.append(
            {
                "point_id": projection_point_id(row),
                "evidence_id": str(row["evidence_id"]),
                "source_id": str(row["source_id"]),
                "release_id": str(row["release_id"]),
                "source_version": str(row["source_version"]),
                "release_checksum": str(row["release_checksum"]),
                "content_hash": str(row["content_hash"]),
                "chunker_version": str(row["chunker_version"]),
                "speaker_verified": bool(row.get("speaker_verified", False)),
                "speaker_review_fingerprint": _speaker_review_fingerprint(row),
            }
        )
    point_ids = [row["point_id"] for row in planned]
    if len(point_ids) != len(set(point_ids)):
        raise ReleasePlanError("stable projection point ID collision")

    source_snapshot = [
        {
            "evidence_id": row["evidence_id"],
            "release_id": row["release_id"],
            "source_id": row["source_id"],
            "source_version": row["source_version"],
            "release_checksum": row["release_checksum"],
            "content_hash": row["content_hash"],
                "chunker_version": row["chunker_version"],
                "speaker_verified": bool(row.get("speaker_verified", False)),
                "speaker_review_fingerprint": _speaker_review_fingerprint(row),
            }
        for row in planned
    ]
    return {
        "schema_version": 1,
        "mode": "read_only_candidate_build_checkpoint",
        "tenant_id": tenant,
        "corpus_id": corpus,
        "target_collection": target,
        "active_collection_at_preflight": active_collection,
        "active_collection_changed": False,
        "qdrant_mutated": False,
        "outbox_drained": False,
        "redis_written": False,
        "cutover_performed": False,
        "build_status": "not_started",
        "source_rows_seen": len(rows),
        "eligible_points": len(planned),
        "distinct_sources": len({row["source_id"] for row in planned}),
        "speaker_verified_points": sum(row["speaker_verified"] for row in planned),
        "speaker_unverified_points": sum(not row["speaker_verified"] for row in planned),
        "excluded_rows_by_reason": dict(sorted(rejected.items())),
        "expected_point_ids_sha256": _sha256_json(sorted(point_ids)),
        "canonical_snapshot_sha256": _sha256_json(source_snapshot),
        "speaker_review_state_sha256": _sha256_json(
            sorted(row["speaker_review_fingerprint"] for row in planned)
        ),
        "qdrant_outbox_watermark": outbox_watermark,
        "index_contract": index_contract,
        "index_contract_sha256": _sha256_json(index_contract),
        "qdrant_schema_plan": {
            "vectors": {
                "passage_dense": {"size": dense_dimension, "distance": "Cosine"}
            },
            "payload_indexes": _PAYLOAD_INDEXES,
        },
        "expected_points": planned,
        "next_gate": "provision_and_build_candidate_in_disposable_or_approved_staging_qdrant",
    }


def _require_loopback(value: str, label: str) -> None:
    parsed = urlparse(value if "://" in value else "postgresql://" + value)
    if parsed.hostname not in _LOOPBACKS:
        raise ReleasePlanError(f"{label} must resolve to loopback; hosted endpoints are refused")


def load_registry_rows(dsn: str, tenant: str, corpus: str) -> list[dict[str, Any]]:
    """Read the current canonical rows in a PostgreSQL read-only transaction."""
    import psycopg

    _require_loopback(dsn, "PostgreSQL DSN")
    query = """
        SELECT e.evidence_id, e.source_id, e.tenant_id, e.source_version,
               e.content_hash, e.release_checksum, e.release_id, e.chunker_version,
               e.canonical_uri, e.verification_status,
               encode(sha256(convert_to(e.original_text,'UTF8')),'hex') AS computed_content_hash,
               r.corpus_id, r.source_identity, r.source_url, r.release_version,
               r.content_checksum, r.status, r.rights_status, r.rights_basis_ref,
               r.withdrawn_at, r.approved_by, r.approved_at,
               s.teacher_id, s.reviewer_id, s.evidence_ref, s.reviewed_at,
               (s.evidence_id IS NOT NULL) AS speaker_verified
        FROM public.canonical_evidence AS e
        JOIN public.source_releases AS r ON r.id = e.release_id
        LEFT JOIN public.evidence_speaker_reviews AS s ON s.evidence_id = e.evidence_id
        WHERE e.tenant_id = %s AND r.corpus_id = %s
          AND r.status = 'active' AND r.withdrawn_at IS NULL
          AND r.rights_status = 'licensed'
          AND e.release_checksum = r.content_checksum
          AND e.source_version = r.release_version::text
          AND e.canonical_uri = r.source_url
          AND e.content_hash = encode(sha256(convert_to(e.original_text,'UTF8')),'hex')
          AND e.verification_status NOT IN ('quarantined','revoked')
        ORDER BY e.source_id, e.evidence_id
    """
    with psycopg.connect(dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(query, (tenant, corpus))
            names = [column.name for column in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def load_outbox_watermark(dsn: str, tenant: str, corpus: str) -> int:
    """Return the Qdrant delivery high-water mark for this governed scope."""
    import psycopg

    _require_loopback(dsn, "PostgreSQL DSN")
    query = """
        SELECT COALESCE(MAX(d.id), 0)
        FROM public.corpus_sync_outbox AS d
        JOIN public.canonical_evidence AS e
          ON e.evidence_id = d.evidence_id AND e.release_id = d.release_id
        JOIN public.source_releases AS r ON r.id = d.release_id
        WHERE d.target_store = 'qdrant' AND e.tenant_id = %s AND r.corpus_id = %s
    """
    with psycopg.connect(dsn) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(query, (tenant, corpus))
            return int(cursor.fetchone()[0])


def inspect_qdrant(url: str, target: str) -> tuple[set[str], set[str]]:
    """Read collection/alias metadata only; reject remote URLs before connecting."""
    _require_loopback(url, "Qdrant URL")
    from qdrant_client import QdrantClient

    client = QdrantClient(
        url=url,
        api_key=os.environ.get("QDRANT_READ_ONLY_API_KEY") or None,
        timeout=5,
    )
    try:
        collections = {entry.name for entry in client.get_collections().collections}
        aliases = {entry.alias_name for entry in client.get_aliases().aliases}
        return collections, aliases
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--corpus", required=True)
    parser.add_argument("--target-collection", required=True)
    parser.add_argument("--output", type=Path, required=True, help="New local checkpoint JSON")
    args = parser.parse_args(argv)

    dsn = os.environ.get("LOCAL_CANONICAL_EVIDENCE_DSN", "").strip()
    if not dsn:
        parser.error("LOCAL_CANONICAL_EVIDENCE_DSN is required; hosted DSNs are refused")
    qdrant_url = os.environ.get("LOCAL_QDRANT_URL", "http://127.0.0.1:6333")
    if args.output.exists() or not args.output.parent.is_dir():
        parser.error("--output must name a new file in an existing local directory")

    active = (settings.canonical_evidence_collection or "").strip()
    legacy_active = (settings.first_person_context_collection or settings.first_person_collection).strip()
    try:
        rows = load_registry_rows(dsn, args.tenant, args.corpus)
        outbox_watermark = load_outbox_watermark(dsn, args.tenant, args.corpus)
        collections, aliases = inspect_qdrant(qdrant_url, args.target_collection)
        if args.target_collection == legacy_active:
            raise ReleasePlanError("candidate must differ from active first-person serving collection")
        validate_target(
            target=args.target_collection,
            active_collection=active,
            collections=collections,
            aliases=aliases,
        )
        index = build_index_fingerprint(
            settings,
            collection=args.target_collection,
            corpus_version=f"{args.corpus}:candidate",
        )
        checkpoint = build_checkpoint(
            rows=rows,
            tenant=args.tenant,
            corpus=args.corpus,
            target=args.target_collection,
            active_collection=active,
            collections=collections,
            aliases=aliases,
            dense_dimension=index.dense_dimension,
            index_contract=index.published_payload(),
            outbox_watermark=outbox_watermark,
        )
        with args.output.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(checkpoint, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception as exc:
        # Do not forward driver error text: some clients include authenticated URLs.
        print(f"REFUSED: candidate checkpoint failed ({type(exc).__name__})", file=sys.stderr)
        return 2

    print(
        json.dumps(
            {
                "status": "candidate_checkpoint_created_no_qdrant_write",
                "output": str(args.output),
                "eligible_points": checkpoint["eligible_points"],
                "distinct_sources": checkpoint["distinct_sources"],
                "speaker_unverified_points": checkpoint["speaker_unverified_points"],
                "expected_point_ids_sha256": checkpoint["expected_point_ids_sha256"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
