#!/usr/bin/env python3
"""Reindex batch job script (DE-1.5).

Orchestrates blue-green corpus reindexing:
  1. Plan: determines target collection, index contract, and validation gates
  2. Build corpus_vN: creates shadow collection with schema indexes
  3. Validate: checks point counts, contract fingerprint, and sample retrieval
  4. Alias swap: atomically switches the collection alias to the new collection

Supports:
  --plan-only: inspect the plan without modifying collections or points
  --dry-run: run build and validation stages, but skip the alias swap

Usage:
    python -m scripts.ops.reindex_corpus --alias spiritual_wisdom_contextual --plan-only
    python -m scripts.ops.reindex_corpus --alias spiritual_wisdom_contextual --dry-run
    python -m scripts.ops.reindex_corpus --alias spiritual_wisdom_contextual --version 2
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve()
if (_HERE.parents[2] / "backend").is_dir():
    _BACKEND = _HERE.parents[2] / "backend"
else:
    _BACKEND = _HERE.parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.config import settings
from app.index_fingerprint import build_index_fingerprint
from services.qdrant.client import QdrantClientManager
from services.qdrant.indexer import get_chunker_version, get_parent_id_scheme
from services.qdrant_aliases import QdrantAliasManager

logger = logging.getLogger(__name__)


def plan_reindex(
    alias: str,
    target_collection: str | None = None,
    target_version: int = 1,
    client: Any = None,
) -> dict[str, Any]:
    """Generate the execution plan for reindexing."""
    if client is None:
        client = QdrantClientManager().client
    alias_mgr = QdrantAliasManager(client=client)

    current_target = alias_mgr.get_alias_target(alias) or alias
    if target_collection:
        new_collection = target_collection
    else:
        new_collection = f"{alias}_v{target_version}"

    fingerprint = build_index_fingerprint(
        settings, collection=new_collection, corpus_version=target_version
    )

    required_indexes = [name for name, _ in QdrantClientManager._PAYLOAD_INDEXES]

    return {
        "alias": alias,
        "current_target": current_target,
        "new_collection": new_collection,
        "target_version": target_version,
        "expected_fingerprint": fingerprint.digest,
        "contract": fingerprint.payload(),
        "required_indexes": required_indexes,
        "created_at": datetime.now(UTC).isoformat(),
    }


def build_collection(
    plan: dict[str, Any],
    client: Any = None,
) -> str:
    """Ensure the target collection exists with all required payload indexes."""
    new_col = plan["new_collection"]
    if client is None:
        client = QdrantClientManager().client

    client_mgr = QdrantClientManager(collection=new_col, client=client)
    try:
        client.get_collection(new_col)
    except Exception:
        client_mgr.init_collection()

    # Ensure all required payload indexes exist
    for field_name, field_type in QdrantClientManager._PAYLOAD_INDEXES:
        try:
            client.create_payload_index(
                collection_name=new_col,
                field_name=field_name,
                field_schema=field_type,
            )
        except Exception:
            pass

    return new_col


def _validate_vectors(collection_name: str, col_info: Any) -> tuple[bool, str]:
    """Check the built collection really has the named vectors search will use."""
    try:
        params = col_info.config.params
    except AttributeError as exc:
        return False, f"collection config unreadable: {exc}"

    vectors_config = getattr(params, "vectors", None)
    if not isinstance(vectors_config, dict) or "dense" not in vectors_config:
        return False, "missing named 'dense' vector (unnamed collections are unsupported)"

    expected_dim = int(getattr(settings, "embedding_dimension", 0) or 0)
    actual_dim = getattr(vectors_config["dense"], "size", None)
    if expected_dim and actual_dim != expected_dim:
        return (
            False,
            f"dense vector is {actual_dim}-dim, settings.embedding_dimension={expected_dim}",
        )

    require_sparse = bool(getattr(settings, "bm25_retrieval_enabled", False))
    if require_sparse:
        sparse_config = getattr(params, "sparse_vectors", None)
        if not isinstance(sparse_config, dict) or "sparse" not in sparse_config:
            return False, "hybrid search is enabled but the collection has no named 'sparse' vector"

    return True, ""


def _validate_payload_indexes(collection_name: str, col_info: Any) -> tuple[bool, list[str]]:
    """Report required payload indexes missing from the built collection."""
    required = [name for name, _ in QdrantClientManager._PAYLOAD_INDEXES]
    payload_schema = getattr(col_info, "payload_schema", None) or {}
    try:
        present = set(payload_schema.keys())
    except AttributeError:
        present = set()
    missing = [name for name in required if name not in present]
    return (not missing), missing


def _load_plan_checkpoint(
    plan_checkpoint: dict[str, Any] | str | Path | None,
) -> dict[str, Any] | None:
    if plan_checkpoint is None:
        return None
    if isinstance(plan_checkpoint, dict):
        return plan_checkpoint
    raw = json.loads(Path(plan_checkpoint).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("plan_checkpoint JSON must be an object")
    return raw


def _sha256_json(value: Any) -> str:
    """Hash exactly like plan_governed_qdrant_release._sha256_json."""
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)


def _schema_plan_from_collection(col_info: Any) -> dict[str, Any]:
    """Rebuild the physical schema plan from live collection metadata.

    Mirrors the shape `plan_governed_qdrant_release.py` writes into
    `qdrant_schema_plan`, so the live collection can be hashed and compared
    against the plan checkpoint's `qdrant_schema_plan_sha256`.
    """
    params = getattr(getattr(col_info, "config", None), "params", None)
    raw_vectors = getattr(params, "vectors", None)
    vectors: dict[str, Any] = {}
    if isinstance(raw_vectors, dict):
        vectors = {
            str(name): {
                "size": int(getattr(vector_params, "size", 0) or 0),
                "distance": _enum_value(getattr(vector_params, "distance", None)),
            }
            # Not `cfg`: config_lint treats that name as app Settings.
            for name, vector_params in raw_vectors.items()
        }
    payload_schema = getattr(col_info, "payload_schema", None) or {}
    payload_indexes = {
        str(name): _enum_value(getattr(info, "data_type", None))
        for name, info in payload_schema.items()
    }
    return {"vectors": vectors, "payload_indexes": payload_indexes}


_CHUNKER_VERSIONS = {"adaptive_v1", "semantic_v1", "unknown_legacy"}
_CHUNKER_VERSION_PREFIXES = ("boundary_v1:", "recursive_v1:")


def _valid_chunker_version(value: str) -> bool:
    """Accept declared real chunkers and honest historical unknowns only."""
    if value in _CHUNKER_VERSIONS:
        return True
    return any(
        value.startswith(prefix) and len(value) > len(prefix)
        for prefix in _CHUNKER_VERSION_PREFIXES
    )


def _validate_point_payload(record: Any, *, require_licensed: bool) -> list[str]:
    payload = getattr(record, "payload", {}) or {}
    issues: list[str] = []
    chunker_version = get_chunker_version(payload)
    raw_chunker = payload.get("chunker_version")
    if raw_chunker is not None and not str(raw_chunker).strip():
        issues.append(f"Point {record.id} has an empty chunker_version")
    elif chunker_version == "proposition_v1":
        issues.append(f"Point {record.id} uses retired chunker_version=proposition_v1")
    elif not _valid_chunker_version(chunker_version):
        issues.append(f"Point {record.id} has undeclared chunker_version={chunker_version!r}")
    if not payload.get("text"):
        issues.append(f"Point {record.id} missing text payload")
    if str(payload.get("quality_status") or "").strip().lower() == "quarantined":
        issues.append(f"Point {record.id} is quarantined")
    raw_rights = (
        str(payload.get("domain_rights_status") or payload.get("rights_status") or "")
        .strip()
        .lower()
    )
    if raw_rights in {"revoked", "quarantined"}:
        issues.append(f"Point {record.id} has revoked/quarantined rights_status={raw_rights!r}")
    elif require_licensed and raw_rights != "licensed":
        issues.append(f"Point {record.id} is not licensed (rights={raw_rights!r})")
    elif raw_rights and raw_rights not in {"licensed", "unverified"}:
        issues.append(f"Point {record.id} has unexpected rights_status={raw_rights!r}")
    return issues


def validate_collection(
    collection_name: str,
    plan: dict[str, Any],
    client: Any = None,
    min_points: int = 0,
    baseline_points: int = 0,
    plan_checkpoint: dict[str, Any] | str | Path | None = None,
) -> dict[str, Any]:
    """Validate the built collection's *live* state before any alias swap.

    Inspects named-vector shape, payload indexes, point count floor, payload
    integrity (text, rights, quarantine status, chunker version), and—when a
    ``plan_checkpoint`` from ``plan_governed_qdrant_release.py`` is supplied—gates
    on exact point-count and ID-set fingerprint parity.
    """
    from scripts.ops.collection_fingerprint import fingerprint_from_ids, fingerprint_from_points

    if client is None:
        client = QdrantClientManager().client

    try:
        col_info = client.get_collection(collection_name)
        points_count = getattr(col_info, "points_count", 0) or 0
    except Exception as exc:
        return {
            "valid": False,
            "error": f"Collection {collection_name} unreachable: {exc}",
            "points_count": 0,
            "count_valid": False,
            "vectors_valid": False,
            "indexes_valid": False,
            "sample_eval_passed": False,
            "checkpoint_matched": False if plan_checkpoint is not None else None,
        }

    checkpoint = _load_plan_checkpoint(plan_checkpoint)
    floor = max(int(min_points or 0), int(baseline_points or 0))
    if checkpoint is not None:
        floor = max(floor, int(checkpoint.get("eligible_points") or 0))
    count_valid = points_count >= floor

    vectors_valid, vectors_error = _validate_vectors(collection_name, col_info)
    indexes_valid, missing_indexes = _validate_payload_indexes(collection_name, col_info)

    schema_plan_matched: bool | None = None
    schema_plan_error = ""
    checkpoint_schema_sha = (checkpoint or {}).get("qdrant_schema_plan_sha256")
    if checkpoint_schema_sha:
        actual_plan = _schema_plan_from_collection(col_info)
        actual_sha = _sha256_json(actual_plan)
        expected_sha = str(checkpoint_schema_sha)
        schema_plan_matched = actual_sha == expected_sha
        if not schema_plan_matched:
            schema_plan_error = (
                f"collection schema plan sha256 {actual_sha} does not match plan checkpoint "
                f"{expected_sha} (actual plan={json.dumps(actual_plan, sort_keys=True)})"
            )

    current_fp = build_index_fingerprint(
        settings,
        collection=collection_name,
        corpus_version=plan.get("target_version", 1),
    )
    fp_valid = current_fp.digest == plan["expected_fingerprint"]

    sample_eval_passed = True
    sample_issues: list[str] = []
    parent_id_schemes: set[str] = set()
    live_fingerprint: dict[str, Any] | None = None
    checkpoint_matched: bool | None = None if checkpoint is None else False

    if points_count > 0:
        try:
            scrolled: list[Any] = []
            offset: Any = None
            page_limit = 256
            while True:
                batch, offset = client.scroll(
                    collection_name=collection_name,
                    limit=page_limit if checkpoint is not None else min(50, points_count),
                    offset=offset,
                    with_payload=True,
                    with_vectors=checkpoint is not None,
                )
                scrolled.extend(batch)
                if checkpoint is None or offset is None or not batch:
                    break
            for r in scrolled:
                sample_issues.extend(
                    _validate_point_payload(r, require_licensed=checkpoint is not None)
                )
                parent_id_schemes.add(get_parent_id_scheme(getattr(r, "payload", {}) or {}))
            if len(parent_id_schemes) > 1:
                sample_issues.append(
                    f"Collection {collection_name} mixes parent_id_scheme values: "
                    f"{sorted(parent_id_schemes)}"
                )
            if sample_issues:
                sample_eval_passed = False

            if checkpoint is not None:
                if scrolled and all(getattr(r, "vector", None) is not None for r in scrolled):
                    live_fingerprint = fingerprint_from_points(scrolled)
                else:
                    live_fingerprint = fingerprint_from_ids(r.id for r in scrolled)
                checkpoint_matched = live_fingerprint.get("points") == checkpoint.get(
                    "eligible_points"
                ) and live_fingerprint.get("ids_sha256") == checkpoint.get(
                    "expected_point_ids_sha256"
                )
        except Exception as exc:
            sample_issues.append(f"Sample scroll failed: {exc}")
            sample_eval_passed = False
    elif checkpoint is not None:
        checkpoint_matched = False

    is_valid = (
        count_valid
        and vectors_valid
        and indexes_valid
        and sample_eval_passed
        and (checkpoint_matched is not False)
        and (schema_plan_matched is not False)
    )
    return {
        "valid": is_valid,
        "collection": collection_name,
        "points_count": points_count,
        "min_points_required": floor,
        "baseline_points": int(baseline_points or 0),
        "count_valid": count_valid,
        "vectors_valid": vectors_valid,
        "vectors_error": vectors_error,
        "indexes_valid": indexes_valid,
        "missing_indexes": missing_indexes,
        "fingerprint_matched": fp_valid,
        "live_fingerprint": live_fingerprint,
        "checkpoint_matched": checkpoint_matched,
        "schema_plan_matched": schema_plan_matched,
        "schema_plan_error": schema_plan_error,
        "sample_eval_passed": sample_eval_passed,
        "sample_issues": sample_issues,
    }


def swap_alias_target(
    alias: str,
    new_collection: str,
    client: Any = None,
    *,
    packet: str | Path,
) -> dict[str, Any]:
    """Atomically swap the alias to point to new_collection, gated on a verified packet."""
    if client is None:
        client = QdrantClientManager().client
    alias_mgr = QdrantAliasManager(client=client)
    old_target = alias_mgr.get_alias_target(alias)
    # swap_alias never existed (AttributeError); atomic_alias_swap verifies the packet itself.
    alias_mgr.atomic_alias_swap(alias, new_collection, promotion_packet=packet)
    return {
        "alias": alias,
        "old_target": old_target,
        "new_target": new_collection,
        "swapped_at": datetime.now(UTC).isoformat(),
    }


def _collection_point_count(client: Any, collection_name: str) -> int:
    try:
        return int(getattr(client.get_collection(collection_name), "points_count", 0) or 0)
    except Exception:
        return 0


def orchestrate_reindex(
    alias: str,
    target_collection: str | None = None,
    target_version: int = 1,
    min_points: int = 0,
    plan_only: bool = False,
    dry_run: bool = False,
    confirm: bool = False,
    client: Any = None,
    packet: str | Path | None = None,
    plan_checkpoint: dict[str, Any] | str | Path | None = None,
) -> dict[str, Any]:
    """Execute the complete reindex orchestration lifecycle.

    The alias swap is irreversible in effect (serving traffic moves instantly)
    and this script does not populate the target collection — ingestion does.
    Therefore the swap requires `confirm=True` and the target must hold at
    least as many points as the collection currently serving behind the alias.
    """
    if client is None:
        client = QdrantClientManager().client

    plan = plan_reindex(
        alias=alias,
        target_collection=target_collection,
        target_version=target_version,
        client=client,
    )

    if plan_only:
        return {
            "status": "planned",
            "plan_only": True,
            "dry_run": dry_run,
            "plan": plan,
        }

    new_col = plan["new_collection"]
    current_target = plan["current_target"]

    if new_col == current_target:
        return {
            "status": "refused",
            "reason": (
                f"target collection {new_col!r} is the collection currently serving "
                f"alias {alias!r}; pass --target-collection to build a distinct one"
            ),
            "plan": plan,
        }

    baseline_points = _collection_point_count(client, current_target)

    if baseline_points <= 0 and int(min_points or 0) <= 0:
        return {
            "status": "refused",
            "reason": (
                f"collection behind alias {alias!r} ('{current_target}') has no readable "
                "point count, so the safety floor would be zero; pass an explicit "
                "--min-points for a first-time bootstrap"
            ),
            "plan": plan,
        }

    new_col = build_collection(plan, client=client)

    validation = validate_collection(
        collection_name=new_col,
        plan=plan,
        client=client,
        min_points=min_points,
        baseline_points=baseline_points,
        plan_checkpoint=plan_checkpoint,
    )

    if not validation["valid"]:
        return {
            "status": "validation_failed",
            "dry_run": dry_run,
            "plan": plan,
            "validation": validation,
        }

    if dry_run:
        return {
            "status": "dry_run_success",
            "dry_run": True,
            "plan": plan,
            "validation": validation,
            "swapped": False,
        }

    if not confirm:
        return {
            "status": "confirmation_required",
            "reason": (
                "alias swap moves live serving traffic; re-run with --yes once "
                "validation above has been reviewed"
            ),
            "plan": plan,
            "validation": validation,
            "swapped": False,
        }

    if not packet:
        return {
            "status": "packet_required",
            "reason": "alias swap needs --packet <review packet dir> (row 26.8.7)",
            "plan": plan,
            "validation": validation,
            "swapped": False,
        }
    swap_res = swap_alias_target(alias, new_col, client=client, packet=packet)
    return {
        "status": "success",
        "dry_run": False,
        "plan": plan,
        "validation": validation,
        "swap": swap_res,
        "swapped": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Reindex Qdrant corpus batch job (DE-1.5)")
    parser.add_argument(
        "--alias", default=getattr(settings, "qdrant_collection", "spiritual_wisdom_contextual")
    )
    parser.add_argument("--target-collection", default=None)
    parser.add_argument("--version", type=int, default=2)
    parser.add_argument(
        "--min-points",
        type=int,
        default=0,
        help=(
            "absolute floor for the built collection's point count; the effective "
            "floor is always at least the point count of the collection currently "
            "serving behind --alias"
        ),
    )
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--yes",
        action="store_true",
        dest="confirm",
        help="required to perform the alias swap; without it the run stops after validation",
    )
    parser.add_argument(
        "--packet",
        type=Path,
        default=None,
        help="verified retrieval review packet directory; required for the alias swap",
    )
    parser.add_argument(
        "--plan-checkpoint",
        type=Path,
        default=None,
        help="read-only checkpoint JSON from plan_governed_qdrant_release.py to gate validation",
    )
    args = parser.parse_args()

    result = orchestrate_reindex(
        alias=args.alias,
        target_collection=args.target_collection,
        target_version=args.version,
        min_points=args.min_points,
        plan_only=args.plan_only,
        dry_run=args.dry_run,
        confirm=args.confirm,
        packet=args.packet,
        plan_checkpoint=args.plan_checkpoint,
    )
    print(json.dumps(result, indent=2))
    return (
        0
        if result.get("status")
        in ("planned", "dry_run_success", "success", "confirmation_required")
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
