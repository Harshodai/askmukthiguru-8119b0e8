"""OKF Compiler — build a single compiled index from OKF markdown entries.

Walks memory/okf/, validates frontmatter, computes embeddings, and writes
memory/okf/compiled.json for fast runtime loading.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePath
from typing import Any

logger = logging.getLogger(__name__)
_lifecycle_lock = threading.local()

# parents[3] resolved to `/memory/okf` inside the image (backend/ IS /app there, so
# the fourth parent is `/`), so POST /admin/okf/compile wrote where retrieval never
# reads. okf_store owns the one resolver that handles both layouts.
from services.memory.okf_store import _OFFSET_FIELDS, _extract_key_teachings, _optional_offset
from services.memory.okf_store import OKF_DIR as _OKF_DIR

_COMPILED_PATH = _OKF_DIR / "compiled.json"

# --- compile-time dedup (OKF quality audit 2026-10-04) ------------------------
# The OKF tree holds bulk-extracted entries at the repo root AND graduated
# copies under the teacher subdirs (shared/, sri-preethaji/, sri-krishnaji/).
# The store walk reads both, so 32 titles compiled twice and ~57% of entries
# had a >=0.9-Jaccard near-twin. The stages below collapse each redundant
# group to its single best-provenance copy BEFORE embedding (saves compute
# and stops duplicated doctrine from out-voting itself at retrieval).
_HEADING_RE = re.compile(
    r"#{1,6}\s*(summary|key teachings|quotes|related concepts|source context)\b"
)
_JACCARD_THRESHOLD = 0.9
# A graduated (subdir) copy wins a redundant group unless its body is shorter
# than this fraction of the longest root copy — graduation is a review
# signal, but not worth losing substantive content over.
_GRADUATED_LENGTH_GUARD = 0.7
_GRADUATED_DIRS = frozenset({"shared", "sri-preethaji", "sri-krishnaji"})
_VIDEO_ID_RE = re.compile(r"[?&]v=([A-Za-z0-9_-]{6,})")


def _normalize_body(body: str) -> str:
    """Lowercase + whitespace-collapsed body for content hashing."""
    return re.sub(r"\s+", " ", (body or "").lower()).strip()


def _content_hash(body: str) -> str:
    return hashlib.sha256(_normalize_body(body).encode("utf-8")).hexdigest()


def _body_word_set(body: str) -> set[str]:
    """Template-stripped word set so shared section headings don't inflate overlap."""
    text = _HEADING_RE.sub(" ", (body or "").lower())
    return set(re.findall(r"[a-z0-9]+", text))


def _is_graduated(entry: dict[str, Any]) -> bool:
    """True when the entry was compiled from a canonical teacher subdir."""
    parts = PurePath(str(entry.get("path", ""))).parts
    return any(part in _GRADUATED_DIRS for part in parts)


def _has_video_id(entry: dict[str, Any]) -> bool:
    return bool(_VIDEO_ID_RE.search(str(entry.get("source", ""))))


def _provenance_rank(entry: dict[str, Any]) -> tuple:
    """Higher wins: graduated copy, video provenance, longer body, more teachings.

    Trailing (path, title) keys make the order TOTAL: without them, ties fall
    back to input (filesystem glob) order, so two compiles of the same bundle
    can pick different twin survivors (2026-10-04: 431 vs 427 with title-set
    drift). Deterministic builds are required for the bundle cross-check test.
    """
    return (
        _is_graduated(entry),
        _has_video_id(entry),
        len(str(entry.get("body") or "")),
        len(entry.get("key_teachings") or []),
        str(entry.get("path", "")),
        str(entry.get("title", "")),
    )


def _pick_best(group: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep one copy per redundant group.

    The graduated (teacher-subdir) copy wins as the reviewed canonical entry,
    unless it is substantially shorter than the root copy — then the longer
    root copy wins so content is not lost to a thinner graduation.
    """
    graduated = [e for e in group if _is_graduated(e)]
    roots = [e for e in group if not _is_graduated(e)]
    if graduated and roots:
        best_sub = max(graduated, key=_provenance_rank)
        best_root = max(roots, key=_provenance_rank)
        if len(str(best_sub.get("body") or "")) >= _GRADUATED_LENGTH_GUARD * max(
            1, len(str(best_root.get("body") or ""))
        ):
            return best_sub
        return best_root
    return max(group, key=_provenance_rank)


def dedupe_okf_entries(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Collapse redundant OKF entries, keeping the best-provenance copy.

    Stages: same filename (root-vs-subdir doubles) → exact title →
    exact content-hash → greedy Jaccard>=0.9 on template-stripped word sets
    (best-ranked entry survives; every >=0.9 neighbor of a survivor is dropped).
    Returns (deduped_entries, stats).
    """
    from collections import defaultdict

    stats: dict[str, int] = {"n_before": len(entries)}

    by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        by_file[PurePath(str(e.get("path", ""))).name].append(e)
    stats["filename_groups"] = sum(1 for g in by_file.values() if len(g) > 1)
    kept = [_pick_best(g) if len(g) > 1 else g[0] for g in by_file.values()]
    stats["n_after_filename"] = len(kept)

    by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in kept:
        by_title[str(e.get("title", "")).strip().lower()].append(e)
    stats["exact_title_groups"] = sum(1 for g in by_title.values() if len(g) > 1)
    kept = [_pick_best(g) if len(g) > 1 else g[0] for g in by_title.values()]
    stats["n_after_exact_title"] = len(kept)

    by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in kept:
        by_hash[_content_hash(str(e.get("body") or ""))].append(e)
    stats["content_hash_groups"] = sum(1 for g in by_hash.values() if len(g) > 1)
    kept = [_pick_best(g) if len(g) > 1 else g[0] for g in by_hash.values()]
    stats["n_after_content_hash"] = len(kept)

    word_sets = {id(e): _body_word_set(str(e.get("body") or "")) for e in kept}
    ordered = sorted(kept, key=_provenance_rank, reverse=True)
    alive: list[dict[str, Any]] = []
    alive_sets: list[set[str]] = []
    for e in ordered:
        words = word_sets[id(e)]
        is_twin = False
        for known in alive_sets:
            union = words | known
            if union and len(words & known) / len(union) >= _JACCARD_THRESHOLD:
                is_twin = True
                break
        if not is_twin:
            alive.append(e)
            alive_sets.append(words)
    stats["jaccard_dropped"] = len(kept) - len(alive)
    stats["n_after"] = len(alive)
    return alive, stats


def _load_okf_entries() -> list[dict[str, Any]]:
    from services.memory.okf_store import OKFStore

    store = OKFStore()
    return [
        {
            "path": str(e.path),
            "type": e.type,
            "title": e.title,
            "description": e.description,
            "embed_text": e.embed_text,
            "tags": e.tags,
            "source": e.source,
            "resource": e.resource,
            "teacher": e.teacher,
            "updated": e.updated,
            "body": e.body,
            "status": e.status,
            "generated": e.generated,
            "verified": e.verified,
            "sources": e.sources,
            **{
                k: e.meta.get(k)
                for k in (
                    "tenant_id",
                    "corpus_id",
                    "source_id",
                    "rights_status",
                    "domain_rights_status",
                    "lifecycle_state",
                )
                if e.meta.get(k) is not None
            },
            **{k: getattr(e, k) for k in _OFFSET_FIELDS if getattr(e, k) is not None},
        }
        for e in store.list_entries()
    ]


_EMBED_BATCH_SIZE = 16


def _embed_texts(texts: list[str]) -> list[list[float]]:
    """Return dense embeddings in bounded batches to prevent OOM in Celery/API containers."""
    if not texts:
        return []
    import gc

    from services.embedding_service import get_embedding_service

    svc = get_embedding_service()
    if len(texts) <= _EMBED_BATCH_SIZE:
        return svc.encode(texts)
    out: list[list[float]] = []
    for start in range(0, len(texts), _EMBED_BATCH_SIZE):
        out.extend(svc.encode(texts[start : start + _EMBED_BATCH_SIZE]))
        gc.collect()
    return out


def apply_updated_defaults(
    entries: list[dict[str, Any]], build_date: str
) -> tuple[list[dict[str, Any]], int]:
    """Backfill the ``updated`` freshness flag (R4 curation loop).

    Entries carrying an explicit frontmatter ``updated:`` keep it
    (``updated_source=frontmatter``); entries without one default to the
    compile build date (``updated_source=build_default``) so every compiled
    entry carries a freshness value the SLA staleness report can consume.
    Returns (entries, n_defaulted). Pure function — unit-testable.
    """
    n_defaulted = 0
    for e in entries:
        if str(e.get("updated") or "").strip():
            e["updated"] = str(e["updated"]).strip()
            e["updated_source"] = "frontmatter"
        else:
            e["updated"] = build_date
            e["updated_source"] = "build_default"
            n_defaulted += 1
    return entries, n_defaulted


def _write_compiled_index(data: dict[str, Any]) -> None:
    """Publish a complete compiled index atomically in the destination directory."""
    _COMPILED_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _COMPILED_PATH.with_name(f".{_COMPILED_PATH.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, _COMPILED_PATH)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to remove temporary compiled OKF index %s", temp_path.name)


@contextmanager
def lock_okf_lifecycle() -> Iterator[None]:
    """Serialize writers sharing the compiled index directory across processes."""
    if getattr(_lifecycle_lock, "held", False):
        yield
        return

    lock_path = _COMPILED_PATH.with_name(f".{_COMPILED_PATH.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        _lifecycle_lock.held = True
        try:
            yield
        finally:
            _lifecycle_lock.held = False


def compile_okf() -> Path:
    """Compile and atomically publish the OKF index under the lifecycle lock."""
    with lock_okf_lifecycle():
        path = _compile_okf_unlocked()
        from services.memory.okf_store import invalidate_compiled_index_cache

        invalidate_compiled_index_cache()
        return path


def _compile_okf_unlocked() -> Path:
    """Compile OKF entries into compiled.json. Returns the output path."""
    entries = _load_okf_entries()
    if not entries:
        logger.warning("No OKF entries found in %s", _OKF_DIR)
        _write_compiled_index({})
        return _COMPILED_PATH

    entries, dedup_stats = dedupe_okf_entries(entries)
    logger.info(
        "OKF dedup: %d -> %d entries "
        "(filename_groups=%d exact_title_groups=%d content_hash_groups=%d "
        "jaccard_dropped=%d)",
        dedup_stats["n_before"],
        dedup_stats["n_after"],
        dedup_stats["filename_groups"],
        dedup_stats["exact_title_groups"],
        dedup_stats["content_hash_groups"],
        dedup_stats["jaccard_dropped"],
    )
    logger.info("Compiling %d OKF entries", len(entries))
    # Embed title + description, not the bare title. A seeker asks "why do I keep
    # suffering?"; matching that against the string "Inner Truth" is close to noise.
    # Fall back to the title when a producer supplies neither (OKF: description is
    # recommended, not required).
    embeddings = _embed_texts([e.get("embed_text") or e["title"] for e in entries])

    # ponytail: guard against silent EmbeddingService failure —
    # compiled.json had empty embeddings despite this code looking correct.
    embed_ok = bool(embeddings) and any(
        isinstance(e, (list, tuple)) and len(e) > 0 and any(e) for e in embeddings
    )
    if not embed_ok:
        logger.warning(
            "OKF embeddings are empty or all-zero — EmbeddingService may be "
            "unavailable. Compiled index will lack semantic search capability."
        )

    compiled: list[dict[str, Any]] = []
    try:
        from datetime import UTC, datetime
    except ImportError:
        from datetime import datetime

        UTC = UTC

    build_date = datetime.now(UTC).date().isoformat()
    entries, n_updated_defaulted = apply_updated_defaults(entries, build_date)
    logger.info(
        "OKF freshness: %d/%d entries defaulted `updated` to build date %s",
        n_updated_defaulted,
        len(entries),
        build_date,
    )
    for idx, emb in enumerate(embeddings):
        e = entries[idx]
        item: dict[str, Any] = {
            "path": e["path"],
            "type": e["type"],
            "title": e["title"],
            "description": e.get("description", ""),
            "tags": e["tags"],
            "source": e["source"],
            "resource": e.get("resource", e["source"]),
            "teacher": e.get("teacher", "both"),
            "body": e["body"][:2000],
            "key_teachings": _extract_key_teachings(e),
            "embedding": emb if embed_ok else [],
            "status": e.get("status", "stable"),
            "generated": e.get("generated"),
            "verified": e.get("verified"),
            "sources": e.get("sources", []),
            "updated": e.get("updated", ""),
            "updated_source": e.get("updated_source", "build_default"),
        }
        for key in (
            "tenant_id",
            "corpus_id",
            "source_id",
            "rights_status",
            "domain_rights_status",
            "lifecycle_state",
        ):
            if e.get(key) is not None:
                item[key] = e[key]
        for key in _OFFSET_FIELDS:
            offset_val = _optional_offset(e.get(key))
            if offset_val is not None:
                item[key] = offset_val
        compiled.append(item)

    output = {"version": 2, "entries": compiled}
    _write_compiled_index(output)
    logger.info("OKF compiled → %s", _COMPILED_PATH)
    return _COMPILED_PATH


def score_staged_entry(entry: dict[str, Any]) -> float:
    """Score a staged OKF entry for quality (0.0-1.0).

    Scoring criteria:
    - Has non-empty title (+0.1)
    - Has non-empty description (+0.2)
    - Has non-empty body (+0.2)
    - Has source URL (+0.15)
    - Has teacher attribution (+0.1)
    - No extraction artifacts (+0.15)
    - Body > 100 chars (+0.1)
    """
    score = 0.0

    title = (entry.get("title") or "").strip()
    description = (entry.get("description") or "").strip()
    body = (entry.get("body") or "").strip()
    source = (entry.get("source") or "").strip()
    teacher = (entry.get("teacher") or "").strip()

    if title:
        score += 0.1
    if description:
        score += 0.2
    if body:
        score += 0.2
    if source:
        from urllib.parse import urlparse

        parsed = urlparse(source)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            score += 0.15
    if teacher:
        score += 0.1
    if len(body) > 100:
        score += 0.1

    # Check for extraction artifacts
    artifacts = ["RAPTOR Level:", "_(Source:", "extract", "prompt"]
    has_artifacts = any(artifact.lower() in body.lower() for artifact in artifacts)
    if not has_artifacts:
        score += 0.15

    return min(1.0, score)


async def get_compiled_okf() -> list[dict[str, Any]]:
    """Return compiled OKF entries from disk (or empty list)."""
    if not _COMPILED_PATH.exists():
        return []
    try:
        data = json.loads(_COMPILED_PATH.read_text(encoding="utf-8"))
        return data.get("entries", [])
    except Exception as e:
        logger.warning("Failed to load compiled OKF: %s", e)
        return []


if __name__ == "__main__":  # ponytail: runnable self-check
    path = compile_okf()
    print(f"Compiled OKF → {path}")
    entries = asyncio.run(get_compiled_okf())
    print(f"Loaded {len(entries)} compiled entries")
    print("compiler OK")
