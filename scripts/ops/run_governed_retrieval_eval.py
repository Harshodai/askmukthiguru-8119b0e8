#!/usr/bin/env python3
"""Run a read-only canonical retrieval evaluation and create a new report."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
from dataclasses import asdict
from pathlib import Path

from build_retrieval_review_packet import build_packet
from collection_fingerprint import fingerprint_from_points

ROOT = Path(__file__).resolve().parents[2]


def collection_fingerprint(vector_store, collection: str, tenant: str, corpus: str) -> dict:
    """Bind the evaluation to its scoped point IDs, payloads and vector values."""
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    condition = Filter(
        must=[
            FieldCondition(key="tenant_id", match=MatchValue(value=tenant)),
            FieldCondition(key="corpus_id", match=MatchValue(value=corpus)),
        ]
    )

    def scoped_points():
        offset = None
        while True:
            points, next_offset = vector_store.scroll(
                collection,
                scroll_filter=condition,
                limit=128,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            yield from points
            if next_offset is None:
                return
            if not points or next_offset == offset:
                raise ValueError("Governed collection scroll did not advance")
            offset = next_offset

    return {"collection": collection, **fingerprint_from_points(scoped_points())}


def implementation_digest(scope: dict) -> str:
    """Capture relevant working-tree sources even when they are uncommitted."""
    directories = (
        ROOT / "backend/evaluation",
        ROOT / "backend/domain",
        ROOT / "backend/services/evidence_adapters",
        ROOT / "supabase/migrations",
    )
    paths = [
        path
        for directory in directories
        for path in directory.iterdir()
        if path.suffix in {".py", ".sql"} and path.is_file()
    ]
    paths.extend(
        ROOT / path
        for path in (
            "scripts/ops/run_governed_retrieval_eval.py",
            "scripts/ops/build_retrieval_review_packet.py",
            "scripts/ops/collection_fingerprint.py",
            "backend/services/unified_evidence_harness.py",
            "backend/services/evidence_governance.py",
            "backend/services/semantic_understanding.py",
            "backend/services/embedding_service.py",
            "backend/app/config.py",
        )
    )
    manifest = {
        "scope": scope,
        "files": {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(paths)
        },
    }
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def run(args: argparse.Namespace) -> dict:
    sys.path.insert(0, str(ROOT / "backend"))
    from neo4j import GraphDatabase
    from qdrant_client import QdrantClient

    from app.config import settings
    from app.telemetry_db import _get_client
    from evaluation.governed_retrieval import (
        evaluate_candidates,
        evaluate_vector_vs_graph_ablation,
        evidence_fingerprint,
    )
    from services.embedding_service import EmbeddingService, get_embedding_service
    from services.evidence_adapters import MemgraphEvidenceAdapter, QdrantEvidenceAdapter
    from services.evidence_adapters.okf_projection import GovernedOKFEvidenceAdapter
    from services.evidence_governance import EvidenceGovernanceStore
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    database = _get_client()
    if database is None:
        raise RuntimeError("Configured canonical database is unavailable")
    store = EvidenceGovernanceStore(database)
    config = HarnessConfig(require_licensed=True, require_speaker_verified=True)
    embedding = {
        "model": settings.embedding_model,
        "configured_revision": settings.embedding_model_revision,
        "backend": settings.embedding_backend,
        "dimension": settings.embedding_dimension,
        "revision": None,
    }
    if settings.embedding_backend == "onnx_int8":
        embedding.update(
            model=EmbeddingService._ONNX_CANDIDATE,
            revision=EmbeddingService.onnx_encoder_revision(),
            tokenizer_fallback_revision=EmbeddingService._ONNX_TOKENIZER_REVISION,
        )
    scope = {
        "collection": args.collection,
        "tenant_id": args.tenant,
        "corpus_id": args.corpus,
        "harness": asdict(config),
        "embedding": embedding,
    }

    key = settings.qdrant_read_only_api_key or None
    raw_dataset = args.dataset.read_bytes()
    items = [json.loads(line) for line in raw_dataset.splitlines() if line.strip()]
    digest = implementation_digest(scope)
    vector_store = QdrantClient(url=args.qdrant_url, api_key=key, timeout=5)
    graph = GraphDatabase.driver(
        args.memgraph_url,
        auth=(settings.neo4j_user, settings.neo4j_password) if settings.neo4j_user else None,
        connection_timeout=5,
    )
    try:
        fingerprint = collection_fingerprint(
            vector_store, args.collection, args.tenant, args.corpus
        )
        if not fingerprint["points"]:
            raise ValueError("The requested tenant and corpus have no collection points")
        build_report_path = getattr(args, "shadow_build_report", None)
        if build_report_path:
            build = json.loads(build_report_path.read_text(encoding="utf-8"))
            if (
                build.get("status") != "shadow_built_and_verified"
                or build.get("tenant_id") != args.tenant
                or build.get("corpus_id") != args.corpus
                or build.get("collection_fingerprint") != fingerprint
            ):
                raise ValueError("Governed collection differs from the verified shadow build")
        harness = UnifiedEvidenceHarness(
            qdrant_adapter=QdrantEvidenceAdapter(
                vector_store, args.collection, tenant_id=args.tenant, corpus_id=args.corpus
            ),
            # Graph discovery must share the run's corpus scope: without it, log mode spends
            # discovery limits on cross-corpus hits before canonical rejection (biasing arms)
            # and enforce mode refuses to construct the adapter.
            memgraph_adapter=MemgraphEvidenceAdapter(
                graph, tenant_id=args.tenant, corpus_id=args.corpus
            ),
            okf_adapter=GovernedOKFEvidenceAdapter(
                database, tenant_id=args.tenant, corpus_id=args.corpus
            ),
            resolve_candidates=lambda ids: store.resolve(
                ids, tenant_id=args.tenant, corpus_id=args.corpus
            ),
            config=config,
        )
        encode_fn = get_embedding_service().encode_single
        if getattr(args, "ablation", False):
            ablation = evaluate_vector_vs_graph_ablation(
                items, encode_fn, harness, research_mode=True
            )
            report = _ablation_report(ablation)
        else:
            report = evaluate_candidates(items, encode_fn, harness, research_mode=True)
        final_fingerprint = collection_fingerprint(
            vector_store, args.collection, args.tenant, args.corpus
        )
    finally:
        graph.close()
        vector_store.close()

    if final_fingerprint != fingerprint:
        report["mechanical_failures"].append({"reason": "collection_points_changed"})
    if implementation_digest(scope) != digest:
        report["mechanical_failures"].append({"reason": "implementation_changed"})
    observed: dict[str, set[str]] = {}
    all_observations = list(report["observations"])
    for arm in report.get("graph_ablation", {}).get("arm_reports", {}).values():
        all_observations.extend(arm["observations"])
    for item in all_observations:
        for evidence_id, revision in item["evidence_fingerprints"].items():
            observed.setdefault(evidence_id, set()).add(revision)
    observed_ids = list(observed)
    for offset in range(0, len(observed_ids), 100):
        batch = observed_ids[offset : offset + 100]
        current = store.resolve(batch, tenant_id=args.tenant, corpus_id=args.corpus)
        if any(
            eid not in current or observed[eid] != {evidence_fingerprint(current[eid])}
            for eid in batch
        ):
            report["mechanical_failures"].append({"reason": "selected_evidence_changed"})
            break
    report["mechanical_passed"] = not report["mechanical_failures"]
    report.update(
        corpus_fingerprint=fingerprint,
        dataset_sha256=hashlib.sha256(raw_dataset).hexdigest(),
        implementation_sha256=digest,
        scope=scope,
    )
    return report


def _ablation_report(ablation: dict) -> dict:
    report = ablation["combined_report"]
    summary = ablation["summary"]
    report["graph_ablation"] = {
        "summary": summary,
        "per_item": ablation["per_item"],
        "vector_only_observations": ablation["vector_only_observations"],
        "arm_reports": copy.deepcopy(ablation["arm_reports"]),
        "arm_comparisons": ablation["arm_comparisons"],
        "replay_status": ablation["replay_status"],
    }
    if any(
        comparison["comparable_cases"] != summary["total_cases"]
        for comparison in ablation["arm_comparisons"].values()
    ):
        report["mechanical_failures"].append({"reason": "incomplete_ablation"})
    if any(not result["stable"] for result in ablation["replay_status"].values()):
        report["mechanical_failures"].append({"reason": "ablation_replay_changed"})
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True, help="JSONL cases with id and query")
    parser.add_argument("--collection", required=True)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--corpus", required=True)
    parser.add_argument("--qdrant-url", required=True)
    parser.add_argument("--memgraph-url", required=True)
    parser.add_argument("--output", type=Path, required=True, help="New JSON output file")
    parser.add_argument("--packet-dir", type=Path, help="New directory for independent review")
    parser.add_argument(
        "--shadow-build-report", type=Path, help="Require an exact match to the verified build"
    )
    parser.add_argument(
        "--ablation",
        action="store_true",
        help="Compare vector, vector+graph, vector+OKF and combined retrieval",
    )
    args = parser.parse_args()
    if not args.collection.startswith("governed_evidence_"):
        parser.error("--collection must identify a governed evidence collection")
    if args.output.exists() or (args.packet_dir and args.packet_dir.exists()):
        parser.error("Report and packet destinations must be new")
    try:
        report = run(args)
        with args.output.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        if report["mechanical_passed"] and args.packet_dir:
            build_packet(report, args.packet_dir)
    except Exception as exc:
        # Some drivers include authenticated endpoint URLs in exception messages.
        parser.exit(2, f"Governed evaluation could not finish ({type(exc).__name__})\n")
    return 0 if report["mechanical_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
