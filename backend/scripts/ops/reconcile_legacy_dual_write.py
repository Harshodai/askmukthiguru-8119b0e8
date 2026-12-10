#!/usr/bin/env python3
"""Read-only reconciler: sources in Qdrant but missing from Memgraph and/or OKF.

Why this exists: ingest/pipeline.py (optional ontology write) saves the checkpoint
even when the graph write fails, so Qdrant can hold a source the graph never got and
nothing retries it. This reports those gaps. It never writes to any store.

Identity: Qdrant payload ``source_url``; graph ``base`` nodes' ``source_doc_id``
(ingest/ontology_writer.py stores the same URL); OKF entry ``source`` in
memory/okf/compiled.json. All are normalised to a YouTube video id when one is
present, otherwise the stripped string, so URL spelling differences do not
create false gaps.

--apply: no safe re-projection path exists for an already-checkpointed source
(re-ingest is the only fix and it rewrites Qdrant), so --apply only EMITS the repair
plan as JSON. Inventing graph/OKF writes here is deliberately out of scope.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

Reader = Callable[[], set[str]]

# Same formats as ingest.youtube_loader.extract_video_id (copied: that module pulls
# heavy deps and this tool must stay import-light and read-only).
_VID = re.compile(r"(?:v=|youtu\.be/|embed/|shorts/)([0-9A-Za-z_-]{11})(?:[?&/]|$)")


def normalize(source: str) -> str:
    s = (source or "").strip()
    m = _VID.search(s)
    return m.group(1) if m else s


@dataclass(frozen=True)
class Report:
    qdrant_total: int
    missing_from_graph: set[str]
    missing_from_okf: set[str]

    @property
    def missing_from_both(self) -> set[str]:
        return self.missing_from_graph & self.missing_from_okf


def _norm_set(raw: set[str]) -> set[str]:
    return {n for n in (normalize(x) for x in raw) if n}


def reconcile(qdrant: Reader, graph: Reader, okf: Reader) -> Report:
    q = _norm_set(qdrant())
    return Report(len(q), q - _norm_set(graph()), q - _norm_set(okf()))


def _emit_plan(plan: dict[str, list[str]]) -> None:
    print(json.dumps(plan, indent=2))


def run(
    qdrant: Reader,
    graph: Reader,
    okf: Reader,
    *,
    apply: bool = False,
    repair: Callable[[dict[str, list[str]]], None] = _emit_plan,
) -> Report:
    rep = reconcile(qdrant, graph, okf)
    if apply:  # dry-run (default) must never reach repair
        repair({"graph": sorted(rep.missing_from_graph), "okf": sorted(rep.missing_from_okf)})
    return rep


# ---- real readers (CLI only; all read-only) ---------------------------------


def qdrant_reader(collection: str) -> Reader:
    def read() -> set[str]:
        from qdrant_client import QdrantClient

        from app.config import settings

        c = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
        out: set[str] = set()
        offset = None
        while True:  # page to exhaustion: a truncated read would fake "missing" gaps
            pts, offset = c.scroll(
                collection,
                limit=2048,
                offset=offset,
                with_payload=["source_url"],
                with_vectors=False,
            )
            out.update(
                p.payload["source_url"] for p in pts if p.payload and p.payload.get("source_url")
            )
            if offset is None:
                return out

    return read


def graph_reader() -> Reader:
    def read() -> set[str]:
        import os

        from neo4j import GraphDatabase

        from app.config import settings

        auth = (settings.neo4j_user, os.getenv("NEO4J_PASSWORD", ""))
        with GraphDatabase.driver(settings.neo4j_uri, auth=auth) as d, d.session() as s:
            res = s.run(
                "MATCH (n:base) WHERE n.source_doc_id IS NOT NULL RETURN DISTINCT n.source_doc_id AS id"
            )
            return {r["id"] for r in res}

    return read


def okf_reader(path: Path) -> Reader:
    # ponytail: compiled.json only; staged/draft manifests are excluded by design
    # (OKFStore treats staging as the review gate), so they are not "present".
    def read() -> set[str]:
        entries = json.loads(path.read_text())["entries"]
        return {e["source"] for e in entries if e.get("source")}

    return read


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--collection", default="spiritual_wisdom_contextual")
    ap.add_argument(
        "--okf", type=Path, default=Path(__file__).resolve().parents[3] / "memory/okf/compiled.json"
    )
    ap.add_argument("--apply", action="store_true", help="emit repair plan (no store is written)")
    a = ap.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    rep = run(qdrant_reader(a.collection), graph_reader(), okf_reader(a.okf), apply=a.apply)
    print(
        f"qdrant={rep.qdrant_total} missing_graph={len(rep.missing_from_graph)} "
        f"missing_okf={len(rep.missing_from_okf)} missing_both={len(rep.missing_from_both)}",
        file=sys.stderr,
    )
    return 1 if rep.missing_from_graph or rep.missing_from_okf else 0


if __name__ == "__main__":
    raise SystemExit(main())
