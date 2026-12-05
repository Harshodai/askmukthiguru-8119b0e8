#!/usr/bin/env python3
"""Build and verify an isolated governed Qdrant shadow collection.

Writes only to a new ``governed_evidence_disposable_*`` collection on a literal
loopback Qdrant endpoint. The active collection, outbox, Redis and aliases are
never changed. Each point is fenced with its latest real completed Qdrant
delivery ID so a later real leased correction/withdrawal can supersede it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
OPS = Path(__file__).resolve().parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
if str(OPS) not in sys.path:
    sys.path.insert(0, str(OPS))

from collection_fingerprint import fingerprint_from_points  # noqa: E402
from plan_governed_qdrant_release import (  # noqa: E402
    ReleasePlanError,
    _local_pg_params,
    _local_qdrant_endpoint,
    _sha256_json,
    _valid_chunker_version,
    inspect_qdrant,
    projection_point_id,
)


def _source_fingerprint(rows: list[dict[str, Any]]) -> str:
    return _sha256_json(
        [
            {
                "canonical_state": {
                    key: str(row.get(key) or "")
                    for key in (
                        "evidence_id",
                        "source_id",
                        "tenant_id",
                        "corpus_id",
                        "release_id",
                        "source_version",
                        "release_checksum",
                        "chunker_version",
                        "content_hash",
                        "computed_content_hash",
                        "qdrant_outbox_watermark",
                        "rights_status",
                        "rights_basis_ref",
                        "approved_by",
                        "approved_at",
                        "speaker_verified",
                        "teacher_id",
                        "reviewer_id",
                        "evidence_ref",
                        "reviewed_at",
                        "latest_delivery_id",
                    )
                },
                # Include every field persisted in the candidate payload so a
                # metadata-only source change invalidates resume and verification.
                "projected_payload": worker_payload(row, collection=""),
            }
            for row in rows
        ]
    )


def _validate_rows(rows: list[dict[str, Any]], tenant: str, corpus: str) -> None:
    if not rows:
        raise ReleasePlanError("no eligible canonical evidence for the requested scope")
    seen: set[str] = set()
    for row in rows:
        if row["tenant_id"] != tenant or row["corpus_id"] != corpus:
            raise ReleasePlanError("canonical snapshot crossed tenant/corpus scope")
        if not _valid_chunker_version(str(row.get("chunker_version") or "")):
            raise ReleasePlanError(
                "canonical row has an invalid chunker version; declared algorithms or unknown_legacy are allowed"
            )
        if type(row.get("speaker_verified")) is not bool:
            raise ReleasePlanError("canonical speaker verification state must be a boolean")
        if (
            row["status"] != "active"
            or row["withdrawn_at"] is not None
            or row["rights_status"] != "licensed"
            or not row["rights_basis_ref"]
            or not row["approved_by"]
            or not row["approved_at"]
            or row["release_checksum"] != row["content_checksum"]
            or row["source_version"] != str(row["release_version"])
            or row["canonical_uri"] != row["source_url"]
            or row["content_hash"] != row["computed_content_hash"]
            or row["verification_status"] in {"quarantined", "revoked"}
        ):
            raise ReleasePlanError("canonical row failed active release eligibility checks")
        if not row["latest_delivery_id"] or row["latest_delivery_status"] != "completed":
            raise ReleasePlanError(
                "every baseline point needs a real completed Qdrant delivery fence"
            )
        if row["evidence_id"] in seen:
            raise ReleasePlanError("duplicate evidence id in canonical snapshot")
        seen.add(row["evidence_id"])


def load_build_snapshot(dsn: str, tenant: str, corpus: str) -> list[dict[str, Any]]:
    """Read source text and real delivery fences from a consistent local DB snapshot."""
    try:
        import psycopg
    except ImportError as exc:
        raise ReleasePlanError(
            "PostgreSQL driver is unavailable; install the repository's planner/builder tools extra"
        ) from exc

    query = """
        SELECT e.evidence_id, e.source_id, e.tenant_id, e.source_version, e.source_type,
               e.source_title, e.original_text, e.start_time_ms, e.end_time_ms,
               e.page_number, e.chapter, e.language, e.content_hash, e.release_checksum,
               e.release_id, e.canonical_uri, e.verification_status, e.chunker_version,
               encode(sha256(convert_to(e.original_text,'UTF8')),'hex') AS computed_content_hash,
               r.corpus_id, r.source_identity, r.source_url, r.release_version,
               r.content_checksum, r.status, r.rights_status, r.rights_basis_ref,
               r.withdrawn_at, r.approved_by, r.approved_at,
               s.teacher_id, s.reviewer_id, s.evidence_ref, s.reviewed_at,
               (s.evidence_id IS NOT NULL) AS speaker_verified,
               d.id AS latest_delivery_id, d.status AS latest_delivery_status
               ,(
                   SELECT COALESCE(MAX(w.id),0)
                   FROM public.corpus_sync_outbox AS w
                   JOIN public.canonical_evidence AS we
                     ON we.evidence_id=w.evidence_id AND we.release_id=w.release_id
                   JOIN public.source_releases AS wr ON wr.id=w.release_id
                   WHERE w.target_store='qdrant' AND we.tenant_id=%s AND wr.corpus_id=%s
               ) AS qdrant_outbox_watermark
        FROM public.canonical_evidence AS e
        JOIN public.source_releases AS r ON r.id=e.release_id
        LEFT JOIN public.evidence_speaker_reviews AS s ON s.evidence_id=e.evidence_id
        LEFT JOIN LATERAL (
            SELECT id, status FROM public.corpus_sync_outbox
            WHERE target_store='qdrant' AND evidence_id=e.evidence_id AND release_id=e.release_id
            ORDER BY id DESC LIMIT 1
        ) AS d ON TRUE
        WHERE e.tenant_id=%s AND r.corpus_id=%s
          AND r.status='active' AND r.withdrawn_at IS NULL AND r.rights_status='licensed'
          AND NULLIF(trim(r.rights_basis_ref),'') IS NOT NULL
          AND r.approved_by IS NOT NULL AND r.approved_at IS NOT NULL
          AND e.release_checksum=r.content_checksum
          AND e.source_version=r.release_version::text AND e.canonical_uri=r.source_url
          AND e.content_hash=encode(sha256(convert_to(e.original_text,'UTF8')),'hex')
          AND e.verification_status NOT IN ('quarantined','revoked')
          AND d.status='completed'
        ORDER BY e.source_id,e.evidence_id
    """
    params = _local_pg_params(dsn)
    with psycopg.connect(**params) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute(query, (tenant, corpus, tenant, corpus))
            names = [col.name for col in cur.description]
            rows = [dict(zip(names, values, strict=True)) for values in cur.fetchall()]
    _validate_rows(rows, tenant, corpus)
    return rows


def worker_payload(row: dict[str, Any], collection: str) -> dict[str, Any]:
    """Build payload with the same fields and real delivery fence as worker projection."""
    return {
        "tenant_id": row["tenant_id"],
        "corpus_id": row["corpus_id"],
        "evidence_id": row["evidence_id"],
        "release_id": str(row["release_id"]),
        "projection_delivery_id": row["latest_delivery_id"],
        "source_id": row["source_id"],
        "source_type": row["source_type"],
        "source_title": row["source_title"] or "",
        "source_url": row["source_url"],
        "source_release_version": str(row["source_version"]),
        "source_release_checksum": row["release_checksum"],
        "source_text_hash": row["content_hash"],
        "domain_rights_status": row["rights_status"],
        "speaker_verified": row["speaker_verified"],
        "guru_id": row["teacher_id"],
        "verbatim_text": row["original_text"],
        "start_ms": row["start_time_ms"],
        "end_ms": row["end_time_ms"],
        "page_number": row["page_number"],
        "chapter": row["chapter"],
        "language": row["language"] or "en",
        "chunker_version": row["chunker_version"],
    }


def validate_checkpoint(
    checkpoint: dict[str, Any],
    rows: list[dict[str, Any]],
    target: str,
    dimension: int | None = None,
) -> None:
    """Bind execution to the reviewed planner artifact and its exact eligible ID set."""
    if checkpoint.get("mode") != "read_only_candidate_build_checkpoint":
        raise ReleasePlanError("checkpoint has an unsupported mode")
    if checkpoint.get("target_collection") != target:
        raise ReleasePlanError("target collection does not match planner checkpoint")
    if dimension is not None:
        schema = checkpoint.get("qdrant_schema_plan")
        vectors = schema.get("vectors") if isinstance(schema, dict) else None
        dense = vectors.get("passage_dense") if isinstance(vectors, dict) else None
        if not isinstance(dense, dict) or dense.get("size") != dimension:
            raise ReleasePlanError("embedding dimension differs from planner checkpoint")
    if (
        checkpoint.get("tenant_id") != rows[0]["tenant_id"]
        or checkpoint.get("corpus_id") != rows[0]["corpus_id"]
    ):
        raise ReleasePlanError("checkpoint tenant/corpus does not match canonical snapshot")
    if int(checkpoint.get("qdrant_outbox_watermark", -1)) != int(
        rows[0].get("qdrant_outbox_watermark", -2)
    ):
        raise ReleasePlanError("Qdrant outbox watermark differs from planner checkpoint")
    planned = checkpoint.get("expected_points")
    if not isinstance(planned, list):
        raise ReleasePlanError("checkpoint has no expected point inventory")
    expected = {
        (
            str(row["point_id"]),
            str(row["evidence_id"]),
            str(row["release_id"]),
            str(row["source_id"]),
            str(row["source_version"]),
            str(row["release_checksum"]),
            str(row["content_hash"]),
            str(row["chunker_version"]),
            row["speaker_verified"],
            str(row["speaker_review_fingerprint"]),
            str(row["release_decision_fingerprint"]),
        )
        for row in planned
    }
    actual = {
        (
            projection_point_id(row),
            str(row["evidence_id"]),
            str(row["release_id"]),
            str(row["source_id"]),
            str(row["source_version"]),
            str(row["release_checksum"]),
            str(row["content_hash"]),
            str(row["chunker_version"]),
            row["speaker_verified"],
            _speaker_review_fingerprint_for_build_row(row),
            _release_decision_fingerprint(row),
        )
        for row in rows
    }
    if expected != actual or len(planned) != len(rows):
        raise ReleasePlanError("canonical snapshot differs from planner checkpoint")


def _speaker_review_fingerprint_for_build_row(row: dict[str, Any]) -> str:
    from plan_governed_qdrant_release import _speaker_review_fingerprint

    return _speaker_review_fingerprint(row)


def _release_decision_fingerprint(row: dict[str, Any]) -> str:
    return _sha256_json(
        {
            key: str(row.get(key) or "")
            for key in ("approved_by", "approved_at", "rights_status", "rights_basis_ref")
        }
    )


def _normalize_embedding(value: Any, dimension: int) -> list[float]:
    try:
        vector = [float(component) for component in value]
    except (TypeError, ValueError) as exc:
        raise ReleasePlanError("embedding must be a numeric vector") from exc
    if len(vector) != dimension:
        raise ReleasePlanError("embedding dimension does not match target schema")
    if not all(math.isfinite(component) for component in vector):
        raise ReleasePlanError("embedding contains a non-finite component")
    norm = math.sqrt(sum(component * component for component in vector))
    if norm <= 0.0:
        raise ReleasePlanError("embedding vector must have non-zero norm")
    return vector


@contextmanager
def _exclusive_local_build_lock(target: str):
    """Serialize local builders for a target without modifying serving state."""
    import fcntl

    lock_path = Path(tempfile.gettempdir()) / f"askmukthi-qdrant-build-{target}.lock"
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReleasePlanError("another local builder owns this target") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"target": target, "pid": os.getpid()}))
        handle.flush()
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _without_proxy_environment():
    names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    saved = {name: os.environ.pop(name) for name in names if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def _build_manifest_identity(
    checkpoint: dict[str, Any], rows: list[dict[str, Any]], target: str
) -> dict[str, str]:
    return {
        "target_collection": target,
        "tenant_id": str(rows[0]["tenant_id"]),
        "corpus_id": str(rows[0]["corpus_id"]),
        "checkpoint_sha256": _sha256_json(checkpoint),
        "source_snapshot_sha256": _source_fingerprint(rows),
    }


def _validate_effective_index_contract(
    checkpoint: dict[str, Any], observed_contract: dict[str, Any]
) -> None:
    if checkpoint.get("index_contract") != observed_contract:
        raise ReleasePlanError("effective embedding/index configuration differs from checkpoint")
    if _sha256_json(observed_contract) != checkpoint.get("index_contract_sha256"):
        raise ReleasePlanError("checkpoint embedding/index contract hash is invalid")


def _claim_build_manifest(checkpoint_path: Path, identity: dict[str, str], *, resume: bool) -> None:
    """Persist the only identity allowed to own/resume a target collection."""
    marker = checkpoint_path.with_name(
        f"{checkpoint_path.name}.{identity['target_collection']}.build-manifest.json"
    )
    if marker.exists():
        try:
            existing = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReleasePlanError("persisted build manifest is unreadable") from exc
        if not resume:
            raise ReleasePlanError(
                "build manifest already exists; use --resume with the same checkpoint"
            )
        if existing != identity:
            raise ReleasePlanError("--resume does not match persisted target build manifest")
        return
    if resume:
        raise ReleasePlanError(
            "--resume requires a persisted build manifest from an earlier attempt"
        )
    try:
        with marker.open("x", encoding="utf-8") as handle:
            json.dump(identity, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise ReleasePlanError("another invocation claimed this target build manifest") from exc


def _vector_params(collection_info: Any) -> dict[str, Any]:
    collection_config = getattr(collection_info, "config", None)
    params = getattr(collection_config, "params", None)
    vectors = getattr(params, "vectors", None)
    if not isinstance(vectors, dict):
        raise ReleasePlanError("target collection has an unsupported vector schema")
    return vectors


def _verify_collection_schema(
    info: Any,
    *,
    dimension: int,
    expected_indexes: dict[str, Any],
    manifest_identity: dict[str, str],
) -> set[str]:
    if getattr(getattr(info, "config", None), "metadata", None) != manifest_identity:
        raise ReleasePlanError("existing target is not owned by this persisted build manifest")
    vectors = _vector_params(info)
    if set(vectors) != {"passage_dense"}:
        raise ReleasePlanError("target vector names differ from the planner schema")
    dense = vectors["passage_dense"]
    size = getattr(dense, "size", None)
    distance = getattr(getattr(dense, "distance", None), "value", None)
    if size != dimension or distance != "Cosine":
        raise ReleasePlanError("existing collection vector schema differs from planner schema")
    payload_schema = getattr(info, "payload_schema", {}) or {}
    if not isinstance(payload_schema, dict):
        raise ReleasePlanError("target payload index schema is malformed")
    present: set[str] = set()
    for field, value in payload_schema.items():
        expected = expected_indexes.get(field)
        data_type = getattr(getattr(value, "data_type", None), "value", None)
        if expected is None or data_type != expected:
            raise ReleasePlanError("target has an unexpected payload index schema")
        present.add(field)
    return present


def _stored_vector_matches(stored: Any, expected: list[float], dimension: int) -> bool:
    vector = stored.vector
    vector = vector.get("passage_dense") if isinstance(vector, dict) else vector
    if not isinstance(vector, list) or len(vector) != dimension:
        return False
    try:
        values = [float(value) for value in vector]
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(value) for value in values):
        return False
    norm = math.sqrt(sum(component * component for component in expected))
    if norm <= 0:
        return False
    normalized = [component / norm for component in expected]
    return all(
        abs(value - expected_value) <= 1e-5 for value, expected_value in zip(values, normalized)
    )


def build_shadow(
    *,
    rows: list[dict[str, Any]],
    qdrant: Any,
    collection: str,
    dimension: int,
    embed: Any,
    checkpoint: dict[str, Any],
    resume: bool = False,
    manifest_identity: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create a new disposable shadow and verify source snapshot and indexed IDs."""
    if not re.fullmatch(r"governed_evidence_disposable_[a-z0-9][a-z0-9_-]{0,120}", collection):
        raise ReleasePlanError("writes require a governed_evidence_disposable_* target")
    _validate_rows(rows, rows[0]["tenant_id"], rows[0]["corpus_id"])
    validate_checkpoint(checkpoint, rows, collection, dimension)
    before = _source_fingerprint(rows)
    if manifest_identity != _build_manifest_identity(checkpoint, rows, collection):
        raise ReleasePlanError("target build lacks the persisted checkpoint manifest identity")
    from qdrant_client import models

    existing_collections = (
        qdrant.get_collections().collections if hasattr(qdrant, "get_collections") else []
    )
    exists = any(getattr(item, "name", None) == collection for item in existing_collections)
    if exists and not resume:
        raise ReleasePlanError("target exists; use manifest-bound --resume to continue")
    if not exists:
        qdrant.create_collection(
            collection_name=collection,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=dimension, distance=models.Distance.COSINE
                )
            },
            metadata=manifest_identity,
        )
    index_types = {
        "tenant_id": models.PayloadSchemaType.KEYWORD,
        "corpus_id": models.PayloadSchemaType.KEYWORD,
        "evidence_id": models.PayloadSchemaType.KEYWORD,
        "release_id": models.PayloadSchemaType.KEYWORD,
        "source_id": models.PayloadSchemaType.KEYWORD,
        "source_type": models.PayloadSchemaType.KEYWORD,
        "domain_rights_status": models.PayloadSchemaType.KEYWORD,
        "speaker_verified": models.PayloadSchemaType.BOOL,
        "guru_id": models.PayloadSchemaType.KEYWORD,
    }

    info = qdrant.get_collection(collection_name=collection)
    existing_indexes = _verify_collection_schema(
        info,
        dimension=dimension,
        expected_indexes={field: kind.value for field, kind in index_types.items()},
        manifest_identity=manifest_identity,
    )

    points = []
    for row in rows:
        vector = _normalize_embedding(embed(row["original_text"]), dimension)
        points.append(
            models.PointStruct(
                id=projection_point_id(row),
                vector={"passage_dense": vector},
                payload=worker_payload(row, collection),
            )
        )
    existing_count = qdrant.count(collection_name=collection, exact=True).count
    if existing_count > len(points):
        raise ReleasePlanError("existing target contains IDs outside the checkpoint inventory")
    existing, next_offset = (
        qdrant.scroll(
            collection_name=collection,
            limit=max(len(points), 1),
            with_payload=True,
            with_vectors=True,
        )
        if exists
        else ([], None)
    )
    if next_offset is not None:
        raise ReleasePlanError("existing target inventory exceeds the bounded manifest size")
    expected_by_id = {str(point.id): point for point in points}
    for stored in existing:
        expected = expected_by_id.get(str(stored.id))
        if (
            expected is None
            or stored.payload != expected.payload
            or not _stored_vector_matches(stored, expected.vector["passage_dense"], dimension)
        ):
            raise ReleasePlanError("existing target points do not match checkpoint manifest")
    present_ids = {str(point.id) for point in existing}
    pending = [point for point in points if str(point.id) not in present_ids]
    for field, kind in index_types.items():
        if field not in existing_indexes:
            qdrant.create_payload_index(
                collection_name=collection, field_name=field, field_schema=kind
            )
    if pending:
        # A delivery may have written a newer point after the inventory read.
        qdrant.upsert(
            collection_name=collection,
            points=pending,
            wait=True,
            update_mode=models.UpdateMode.INSERT_ONLY,
        )
    actual_count = qdrant.count(collection_name=collection, exact=True).count
    if actual_count != len(points):
        raise ReleasePlanError("shadow point count does not match canonical snapshot")
    actual, _ = qdrant.scroll(
        collection_name=collection, limit=len(points), with_payload=True, with_vectors=True
    )
    actual_ids = {str(point.id) for point in actual}
    expected_ids = {str(point.id) for point in points}
    if actual_ids != expected_ids:
        raise ReleasePlanError("shadow point IDs differ from canonical snapshot")
    for stored in actual:
        expected = expected_by_id[str(stored.id)]
        expected_vector = expected.vector["passage_dense"]
        if stored.payload != expected.payload or not _stored_vector_matches(
            stored, expected_vector, dimension
        ):
            raise ReleasePlanError("shadow payload/vector differs from worker-compatible build")
    return {
        "status": "shadow_built_and_verified",
        "collection": collection,
        "tenant_id": rows[0]["tenant_id"],
        "corpus_id": rows[0]["corpus_id"],
        "collection_fingerprint": {"collection": collection, **fingerprint_from_points(actual)},
        "points": actual_count,
        "sources": len({row["source_id"] for row in rows}),
        "source_snapshot_sha256": before,
        "point_ids_sha256": hashlib.sha256("\n".join(sorted(expected_ids)).encode()).hexdigest(),
        "speaker_unverified_points": sum(not bool(row["speaker_verified"]) for row in rows),
        "active_collection_changed": False,
        "outbox_written": False,
        "redis_written": False,
        "cutover_performed": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--corpus", required=True)
    parser.add_argument("--target-collection", required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--dimension", required=True, type=int)
    parser.add_argument(
        "--resume", action="store_true", help="resume only from the exact planner checkpoint"
    )
    args = parser.parse_args(argv)
    dsn = os.environ.get("LOCAL_CANONICAL_EVIDENCE_DSN", "")
    url = os.environ.get("LOCAL_QDRANT_URL", "http://127.0.0.1:6333")
    try:
        if not dsn.strip():
            raise ReleasePlanError("LOCAL_CANONICAL_EVIDENCE_DSN must be provided explicitly")
        if not re.fullmatch(
            r"governed_evidence_disposable_[a-z0-9][a-z0-9_-]{0,120}",
            args.target_collection,
        ):
            raise ReleasePlanError("target must use the governed_evidence_disposable_* namespace")
        _local_qdrant_endpoint(url)
        from app.config import settings
        from app.index_fingerprint import build_index_fingerprint

        active_collections = {
            settings.canonical_evidence_collection,
            settings.qdrant_collection,
            settings.first_person_context_collection,
            settings.first_person_collection,
            settings.first_person_active_collection,
        } - {""}
        if args.target_collection in active_collections:
            raise ReleasePlanError("target is configured for serving")
        from qdrant_client import QdrantClient

        from services.embedding_service import get_embedding_service

        host, port = _local_qdrant_endpoint(url)
        with _exclusive_local_build_lock(args.target_collection), _without_proxy_environment():
            checkpoint = json.loads(args.checkpoint.read_text(encoding="utf-8"))
            effective_index = build_index_fingerprint(
                settings,
                collection=args.target_collection,
                corpus_version=f"{args.corpus}:candidate",
            )
            _validate_effective_index_contract(checkpoint, effective_index.published_payload())
            rows = load_build_snapshot(dsn, args.tenant, args.corpus)
            validate_checkpoint(checkpoint, rows, args.target_collection, args.dimension)
            manifest_identity = _build_manifest_identity(checkpoint, rows, args.target_collection)
            local_key = os.environ.get("LOCAL_QDRANT_API_KEY", "")
            previous_read_key = os.environ.pop("QDRANT_READ_ONLY_API_KEY", None)
            try:
                if local_key:
                    os.environ["QDRANT_READ_ONLY_API_KEY"] = local_key
                collections, aliases = inspect_qdrant(url, args.target_collection)
            finally:
                os.environ.pop("QDRANT_READ_ONLY_API_KEY", None)
                if previous_read_key is not None:
                    os.environ["QDRANT_READ_ONLY_API_KEY"] = previous_read_key
            if args.target_collection in aliases:
                raise ReleasePlanError("disposable target is a Qdrant alias")
            if args.target_collection in collections and not args.resume:
                raise ReleasePlanError("target exists; use manifest-bound --resume to continue")
            _claim_build_manifest(args.checkpoint, manifest_identity, resume=args.resume)
            client = QdrantClient(
                host=host, port=port, api_key=os.environ.get("LOCAL_QDRANT_API_KEY")
            )
            try:
                result = build_shadow(
                    rows=rows,
                    qdrant=client,
                    collection=args.target_collection,
                    dimension=args.dimension,
                    embed=get_embedding_service().encode_single,
                    checkpoint=checkpoint,
                    resume=args.resume,
                    manifest_identity=manifest_identity,
                )
                latest_rows = load_build_snapshot(dsn, args.tenant, args.corpus)
                if _source_fingerprint(latest_rows) != result["source_snapshot_sha256"]:
                    raise ReleasePlanError(
                        "canonical source changed while shadow collection was building"
                    )
            finally:
                client.close()
        print(json.dumps(result, sort_keys=True))
        return 0
    except ReleasePlanError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"REFUSED: shadow build failed ({type(exc).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
