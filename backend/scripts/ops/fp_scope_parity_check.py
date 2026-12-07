#!/usr/bin/env python3
"""Read-only parity check for the ADR G8 first-person scope filter (OPEN-ENG-14).

Question answered: on the REAL Qdrant collections, does the scoped read
(``FirstPersonContextStore.retrieve`` after commit 5e9e3d98a, which adds
``should=[IsEmpty(tenant_id), tenant_id==default]`` and the same for corpus) return
exactly the same parents, in the same order, as the unscoped read it replaced?

How the baseline is built: the SAME store code runs twice. For the "unscoped" run a
thin client wrapper strips the two scope conditions from every filter before it
reaches Qdrant, and ``span_in_scope`` is stubbed to True so the post-hydration check
cannot hide a difference. Everything else (record_type/rights/guru filters, RRF,
grouping, hydration, dedupe) is the production code path. This isolates exactly the
delta the commit introduced instead of re-implementing the old query by hand.

Real vs fixture: real collections, real BGE-M3 query vectors (embedded HOST-SIDE,
invariant 18: run with backend/.venv/bin/python3, never inside the container). The
questions are the repo's gold_set_v1 file, which is AI-authored/synthetic (its own
header says so) — they exercise retrieval, they are not real seeker traffic.

Read-only: only ``query_points_groups``/``retrieve``/``count``/``scroll``-style calls.
No upsert, delete or payload-index creation. The Qdrant key is read by ``Settings``;
it is never printed or written.

Run (from backend/):
    QDRANT_URL=http://localhost:6333 .venv/bin/python3 scripts/ops/fp_scope_parity_check.py
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))

from qdrant_client.http.exceptions import ResponseHandlingException  # noqa: E402
from qdrant_client.models import (  # noqa: E402
    FieldCondition,
    Filter,
    IsEmptyCondition,
    SearchParams,
)

SCOPE_KEYS = {"tenant_id", "corpus_id"}


def _is_scope_condition(cond: Any) -> bool:
    """True for the two conditions the G8 commit appended (frozen: Filter(should=[IsEmpty, exact]))."""
    if isinstance(cond, FieldCondition):
        return cond.key in SCOPE_KEYS
    if isinstance(cond, Filter) and cond.should:
        return any(
            isinstance(s, IsEmptyCondition) and s.is_empty.key in SCOPE_KEYS for s in cond.should
        )
    return False


def _strip(flt: Filter | None) -> Filter | None:
    if flt is None or not flt.must:
        return flt
    must = [c for c in flt.must if not _is_scope_condition(c)]
    return Filter(must=must, must_not=flt.must_not, should=flt.should)


class _Recorder:
    """Wraps a QdrantClient: optionally strips scope filters, records raw group ids."""

    def __init__(self, client: Any, *, strip_scope: bool, exact: bool = False) -> None:
        self._c = client
        self._strip = strip_scope
        # --exact: brute-force search on both sides. HNSW walks a different graph path when a
        # filter is present, so ANN results can differ even for a filter that admits every
        # point; exact search removes that, leaving only what the filter itself changes.
        self._exact = exact
        self.raw_groups: list[list[str]] = []

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._c, name)
        if not callable(attr):
            return attr

        def _with_retry(*a: Any, **k: Any) -> Any:
            # Every read (retrieve/scroll/count), not only the group query, can hit a
            # keep-alive socket the local Qdrant already closed: the 2026-12-07 run died
            # in fetch_parent_context's retrieve. Transport blips are not parity results,
            # so retry up to 3 times; a 4th failure is re-raised and the run fails.
            for attempt in range(4):
                try:
                    return attr(*a, **k)
                except ResponseHandlingException:
                    if attempt == 3:
                        # Name the call so a deterministic failure can be reproduced.
                        print(f"read failed 4x: {name} ids={k.get('ids')}", file=sys.stderr)
                        raise
                    # The same read succeeds seconds later (checked by hand on
                    # 2026-12-07): the Docker Desktop port forwarder drops new
                    # connections in bursts, so back off instead of retrying instantly.
                    time.sleep(2**attempt)
            raise AssertionError("unreachable")

        return _with_retry

    def query_points_groups(self, **kw: Any) -> Any:
        if self._strip:
            if kw.get("prefetch"):
                for p in kw["prefetch"]:
                    p.filter = _strip(p.filter)
            if kw.get("query_filter") is not None:
                kw["query_filter"] = _strip(kw["query_filter"])
        if self._exact:
            for p in kw.get("prefetch") or []:
                p.params = SearchParams(exact=True)
            kw["search_params"] = SearchParams(exact=True)
        try:
            resp = self._c.query_points_groups(**kw)
        except ResponseHandlingException:
            # Real Qdrant drops idle keep-alive sockets (the pipeline retries once too);
            # a transport blip is not a parity result, so retry once and otherwise raise.
            resp = self._c.query_points_groups(**kw)
        self.raw_groups.append([str(g.id) for g in resp.groups])
        return resp


def load_questions(path: Path) -> list[dict[str, str]]:
    rows = []
    for line in path.read_text().splitlines():
        row = json.loads(line)
        if row.get("_header"):
            continue
        rows.append({"id": row["id"], "type": row.get("type", ""), "text": row["text"]})
    return rows


def tenant_counts(client: Any, collection: str, default_tenant: str) -> dict[str, int]:
    """Exact counts by tenant_id presence (read-only ``count`` with filters)."""

    def n(flt: Filter | None) -> int:
        return client.count(collection_name=collection, count_filter=flt, exact=True).count

    empty_t = Filter(must=[IsEmptyCondition(is_empty={"key": "tenant_id"})])
    empty_c = Filter(must=[IsEmptyCondition(is_empty={"key": "corpus_id"})])
    return {
        "total": n(None),
        "tenant_id_empty": n(empty_t),
        "tenant_id_set": n(None) - n(empty_t),
        "tenant_id_default": n(
            Filter(must=[FieldCondition(key="tenant_id", match={"value": default_tenant})])
        ),
        "corpus_id_empty": n(empty_c),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--collections", nargs="+", default=["first_person_v13_shadow", "first_person_v12_shadow"]
    )
    ap.add_argument(
        "--questions", type=Path, default=BACKEND.parent / "evals/gold_set_v1/questions.jsonl"
    )
    ap.add_argument("--limit-parents", type=int, default=16)
    ap.add_argument(
        "--out", type=Path, default=BACKEND.parent / "evals/results/fp_scope_parity_2026-12-06"
    )
    ap.add_argument("--control", action="store_true", help="unscoped vs unscoped (noise floor)")
    ap.add_argument("--exact", action="store_true", help="exact (brute-force) search on both sides")
    args = ap.parse_args()

    from app.config import settings
    from services import first_person_context_store as fcs
    from services.embedding_service import get_embedding_service
    from services.first_person_scope import default_scope
    from services.qdrant.client import QdrantClientManager

    client = QdrantClientManager().client
    emb = get_embedding_service()
    questions = load_questions(args.questions)
    default_tenant, _ = default_scope()

    # Embed once; both runs reuse identical vectors so any diff is the filter, not the model.
    vecs: list[tuple[list[float], dict[str, Any] | None]] = []
    for q in questions:
        enc = emb.encode_single_full(q["text"])
        sp = enc.get("sparse") or {}
        vecs.append(
            (
                enc["dense"],
                {"indices": [int(k) for k in sp], "values": [float(v) for v in sp.values()]}
                if sp
                else None,
            )
        )

    real_span_in_scope = fcs.span_in_scope
    report: dict[str, Any] = {
        "questions": len(questions),
        "limit_parents": args.limit_parents,
        "collections": {},
    }
    for coll in args.collections:
        rec_s = _Recorder(client, strip_scope=False, exact=args.exact)
        # --control strips the scope on BOTH sides: any mismatch left is run-to-run
        # nondeterminism (fusion/group ties), not the filter.
        rec_u = _Recorder(client, strip_scope=True, exact=args.exact)
        if args.control:
            rec_s = _Recorder(client, strip_scope=True, exact=args.exact)
        store_s = fcs.FirstPersonContextStore(rec_s, coll)  # type: ignore[arg-type]
        store_u = fcs.FirstPersonContextStore(rec_u, coll)  # type: ignore[arg-type]
        diffs, nonempty, raw_diffs = [], 0, 0
        for q, (dense, sparse) in zip(questions, vecs, strict=True):
            fcs.span_in_scope = real_span_in_scope
            scoped = store_s.retrieve(dense, query_sparse=sparse, limit_parents=args.limit_parents)
            fcs.span_in_scope = lambda *a, **k: True  # baseline: no post-hydration scope check
            try:
                unscoped = store_u.retrieve(
                    dense, query_sparse=sparse, limit_parents=args.limit_parents
                )
            finally:
                fcs.span_in_scope = real_span_in_scope
            key = lambda ctxs: [(c.parent.parent_unit_id, list(c.hit_span_ids)) for c in ctxs]  # noqa: E731
            a, b = key(scoped), key(unscoped)
            nonempty += bool(a)
            if rec_s.raw_groups[-1:] != rec_u.raw_groups[-1:]:
                raw_diffs += 1
            if a != b:
                diffs.append({"id": q["id"], "scoped": a, "unscoped": b})
        report["collections"][coll] = {
            "frozen_legacy": store_s._is_frozen_legacy_pnk_collection(),
            "questions_with_results": nonempty,
            "hydrated_result_mismatches": len(diffs),
            "raw_qdrant_group_mismatches": raw_diffs,
            "mismatch_examples": diffs[:5],
            "tenant_counts": tenant_counts(client, coll, default_tenant),
        }

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    lines = [
        "# First-person scope parity (real Qdrant, read-only)",
        "",
        f"{len(questions)} questions from gold_set_v1 (synthetic), top {args.limit_parents} parents, "
        "scoped vs scope-filter-stripped, same code path.",
        "",
        "| collection | frozen | q with results | hydrated mismatches | raw group mismatches | total | tenant empty | tenant set |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c, r in report["collections"].items():
        t = r["tenant_counts"]
        lines.append(
            f"| {c} | {r['frozen_legacy']} | {r['questions_with_results']} | "
            f"{r['hydrated_result_mismatches']} | {r['raw_qdrant_group_mismatches']} | "
            f"{t['total']} | {t['tenant_id_empty']} | {t['tenant_id_set']} |"
        )
    (args.out / "result.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    _ = settings  # Settings import validates env/key loading; the key is never echoed.
    return (
        1
        if any(
            r["hydrated_result_mismatches"] or r["raw_qdrant_group_mismatches"]
            for r in report["collections"].values()
        )
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())
