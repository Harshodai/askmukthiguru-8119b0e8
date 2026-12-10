#!/usr/bin/env python3
"""Release + rollback drill for the approved release corpus (26.1.10). DISPOSABLE Qdrant only.

Reads vectors+payloads of the manifest's *included* (owner-approved) points from the local source
Qdrant (read-only), builds a release collection in a throwaway Qdrant, verifies count and digest
against the manifest, promotes an alias to it, rolls the alias back to the previous collection and
verifies again. Run via backend/tests/integration/run_release_corpus_disposable.sh.

Usage: release_corpus_drill.py --disposable URL [--source URL] [--manifest PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_release_corpus_manifest as bm  # noqa: E402

from services.first_person_serving_contract import compute_collection_digest  # noqa: E402

PREV, RELEASE, ALIAS = "fp_release_prev", "fp_release_v1", "first_person_serving"
BATCH = 200
SOURCE_DRIFT_EXIT = 77


def call(base: str, method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        base + path,
        json.dumps(body).encode() if body is not None else None,
        {"Content-Type": "application/json"},
        method=method,
    )
    return json.load(urllib.request.urlopen(req, timeout=120))["result"]  # noqa: S310


def digest_of(base: str, name: str) -> tuple[int, str]:
    # why: compute_collection_digest hashes point id + text hash only, so a match proves the right
    # set of spans landed; it does not prove vectors or the rest of the payload were copied intact.
    pts = bm.scroll_all(base, name)
    return len(pts), compute_collection_digest(pts)


def create(base: str, name: str, points: list[dict]) -> None:
    call(
        base,
        "PUT",
        f"/collections/{name}",
        {
            "vectors": {"passage_dense": {"size": 1024, "distance": "Cosine"}},
            "sparse_vectors": {"passage_sparse": {}},
        },
    )
    for i in range(0, len(points), BATCH):
        call(
            base, "PUT", f"/collections/{name}/points?wait=true", {"points": points[i : i + BATCH]}
        )


def alias_to(base: str, name: str, first: bool = False) -> None:
    # why: delete+create in ONE request is Qdrant's atomic alias switch (no window with no alias).
    acts = ([] if first else [{"delete_alias": {"alias_name": ALIAS}}]) + [
        {"create_alias": {"collection_name": name, "alias_name": ALIAS}}
    ]
    call(base, "POST", "/collections/aliases", {"actions": acts})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--disposable", required=True)
    ap.add_argument("--source", default="http://localhost:6333")
    ap.add_argument("--manifest", type=Path, default=bm.OUT_DIR / "manifest.json")
    a = ap.parse_args()
    # why: string checks were bypassable ("http://127.0.0.1:6333/", any remote host). Parse the URL,
    # require loopback on a non-6333 port, and prove the instance is throwaway: it must be empty.
    u = urllib.parse.urlsplit(a.disposable)
    if u.hostname != "127.0.0.1" or u.port in (None, 6333):
        raise SystemExit("refusing: --disposable must be http://127.0.0.1:<port other than 6333>")
    if call(a.disposable, "GET", "/collections")["collections"]:
        raise SystemExit("refusing: --disposable Qdrant is not empty, so it is not throwaway")
    m = json.loads(a.manifest.read_text())
    body = {k: v for k, v in m.items() if k != "manifest_sha256"}
    assert (
        hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        == m["manifest_sha256"]
    ), "manifest sha mismatch"
    inc = {r["point_id"] for r in m["points"] if r["included"]}
    exc = {r["point_id"] for r in m["points"] if not r["included"]}
    src = [
        p for p in bm.scroll_all(a.source, bm.COLLECTION, with_vector=True) if str(p["id"]) in inc
    ]
    if len(src) != m["totals"]["included"]:
        # why: the manifest is a dated snapshot and the live source collection keeps changing, so a
        # count gap means the source drifted (not that the drill logic is wrong). Exit 77 lets the
        # caller report "skipped: rebuild the manifest" instead of a false failure.
        print(
            f"SOURCE DRIFT: live has {len(src)} of {m['totals']['included']} manifest-included points"
        )
        return SOURCE_DRIFT_EXIT
    # why: sparse vectors may come back as {indices, values}; Qdrant accepts the same shape on upsert.
    pts = [
        {"id": p["id"], "vector": p["vector"], "payload": p["payload"]}
        for p in sorted(src, key=lambda x: str(x["id"]))
    ]
    prev_pts = pts[:1000]

    create(a.disposable, PREV, prev_pts)
    alias_to(a.disposable, PREV, first=True)
    prev_n, prev_d = digest_of(a.disposable, ALIAS)
    assert (prev_n, prev_d) == (1000, compute_collection_digest(prev_pts)), (
        "previous collection digest"
    )
    print(f"previous  alias->{PREV}: count={prev_n} digest={prev_d[:16]}")

    create(a.disposable, RELEASE, pts)
    n, d = digest_of(a.disposable, RELEASE)
    assert n == m["totals"]["included"], f"count {n} != manifest {m['totals']['included']}"
    assert d == m["collection_digest_included_points"], "release digest != manifest included digest"
    ids = {str(p["id"]) for p in bm.scroll_all(a.disposable, RELEASE)}
    assert not ids & exc, "an undecided/not-in-register point reached the release collection"
    print(f"release   {RELEASE}: count={n} digest={d[:16]} == manifest, 0 excluded ids present")

    alias_to(a.disposable, RELEASE)
    assert digest_of(a.disposable, ALIAS) == (n, d), "promotion"
    print(f"promoted  alias->{RELEASE}: verified")

    alias_to(a.disposable, PREV)
    assert digest_of(a.disposable, ALIAS) == (prev_n, prev_d), "rollback"
    assert digest_of(a.disposable, RELEASE) == (n, d), "release collection damaged by rollback"
    print(f"rolled back alias->{PREV}: verified; {RELEASE} intact for roll-forward")
    print("DRILL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
