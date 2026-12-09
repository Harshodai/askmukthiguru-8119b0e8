"""Corpus Takedown Engine (PROD-DATA-01, DATA-07, MEM-010, T3-06).

Provides an atomic, fail-closed cross-store takedown operation across:
1. Qdrant (quarantines matching points across active aliases & configured/governed collections).
2. Redis (invalidates exact query caches and seen-clip sets with readback verification).
3. Supabase / Postgres (marks paged, scope-filtered message_citations as withdrawn_by_source).
4. Durable Audit Trail (governance_audit_ledger row, readback verified; JSONL only if a path is given).
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

from services import governance_ledger
from services.tenant_context import TenantScopeError

logger = logging.getLogger(__name__)

DEFAULT_COLLECTIONS = ("first_person_v10", "chat_search")
_LOOKUP_FIELDS = ("video_id", "source_url", "source_identity", "url")
_QDRANT_SCROLL_PAGE = 256
_QDRANT_WRITE_BATCH = 500
_DB_PAGE_SIZE = 500
_DB_WRITE_BATCH = 200
_REDIS_BATCH = 500


def _is_valid_point_id(value: str) -> bool:
    if value.isdigit():
        return True
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _batched(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class CorpusTakedownEngine:
    """Orchestrates fail-closed legal and content revocations across all datastores."""

    def __init__(
        self,
        qdrant_client: QdrantClient | None = None,
        redis_client: Any | None = None,
        supabase_client: Any | None = None,
        audit_log_path: Path | None = None,
        ledger_client: Any | None = None,
        memgraph_driver: Any | None = None,
        okf_dir: Path | None = None,
    ) -> None:
        self._qdrant = qdrant_client
        self._redis = redis_client
        self._supabase = supabase_client
        # Receipt store (decision 2026-12-08): the durable Supabase governance_audit_ledger by
        # default, since Railway wipes local disk on redeploy. A local JSONL file only when a
        # caller passes audit_log_path explicitly (tests, offline drills).
        self._audit_log_path = audit_log_path
        self._ledger_client = ledger_client
        self._memgraph = memgraph_driver
        self._okf_dir = okf_dir

    def _get_qdrant(self) -> QdrantClient | None:
        if self._qdrant is not None:
            return self._qdrant
        try:
            from services.qdrant.client import QdrantClientManager

            self._qdrant = QdrantClientManager().client
            return self._qdrant
        except Exception as exc:
            logger.warning(f"Could not initialize QdrantClientManager: {exc}")
            return None

    def _get_redis(self) -> Any | None:
        if self._redis is not None:
            return self._redis
        try:
            import redis

            from app.config import get_settings

            settings = get_settings()
            redis_url = getattr(settings, "redis_url", "redis://localhost:6379/0")
            self._redis = redis.from_url(redis_url, decode_responses=True)
            return self._redis
        except Exception as exc:
            logger.warning(f"Could not initialize Redis client: {exc}")
            return None

    def _get_supabase(self) -> Any | None:
        if self._supabase is not None:
            return self._supabase
        try:
            from app.telemetry_db import _get_client

            self._supabase = _get_client()
            return self._supabase
        except Exception as exc:
            logger.warning(f"Could not initialize Supabase client: {exc}")
            return None

    @staticmethod
    def _validate_scope(
        *,
        tenant_id: str | None,
        corpus_id: str | None,
        require_explicit_scope: bool | None,
        collections: tuple[str, ...] | None,
    ) -> tuple[str | None, str | None, bool]:
        """Validate scope arguments and detect governed/enforced posture."""
        if tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id.strip()):
            raise TenantScopeError("tenant_id must be a non-empty string when provided")
        if corpus_id is not None and (not isinstance(corpus_id, str) or not corpus_id.strip()):
            raise TenantScopeError("corpus_id must be a non-empty string when provided")
        if (tenant_id is None) != (corpus_id is None):
            raise TenantScopeError(
                "Ambiguous scope: both tenant_id and corpus_id must be provided together"
            )

        eff_tenant = tenant_id.strip() if tenant_id else None
        eff_corpus = corpus_id.strip() if corpus_id else None

        from app.config import get_settings
        from services.evidence_adapters.qdrant_projection import governed_collection_name

        settings = get_settings()
        guard_mode = (
            str(getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
        )
        governed_col = governed_collection_name()
        must_scope = bool(
            require_explicit_scope
            or guard_mode == "enforce"
            or bool(governed_col)
            or (
                collections is not None
                and any(
                    col.startswith("governed_evidence_") or (governed_col and col == governed_col)
                    for col in collections
                )
            )
        )
        if must_scope and (eff_tenant is None or eff_corpus is None):
            raise TenantScopeError(
                "Governed/enforced takedown requires explicit tenant_id and corpus_id"
            )
        return eff_tenant, eff_corpus, must_scope

    @staticmethod
    def _is_frozen_legacy(collection: str) -> bool:
        """Same rule as FirstPersonContextStore: frozen P&K collections are scoped by name."""
        from services.first_person_context_store import FirstPersonContextStore

        return FirstPersonContextStore._is_frozen_legacy_pnk_collection(
            SimpleNamespace(_collection=collection)  # type: ignore[arg-type]
        )

    @classmethod
    def _collection_scope(
        cls, collection: str, tenant_id: str | None, corpus_id: str | None
    ) -> tuple[str | None, str | None]:
        """Scope to filter on for one collection.

        Frozen legacy collections carry no tenant_id/corpus_id payload, so a
        payload filter would match 0 points and report a false success. They
        belong to the default tenant/corpus by name: any other requested scope
        is refused (raises), the default scope matches without a payload filter.
        """
        if tenant_id is None or corpus_id is None or not cls._is_frozen_legacy(collection):
            return tenant_id, corpus_id
        from app.config import settings

        default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
        default_corpus = (settings.default_corpus_id or "askmukthiguru").strip()
        if tenant_id.strip().lower() != default_tenant or corpus_id.strip() != default_corpus:
            raise TenantScopeError(
                f"Frozen legacy collection {collection!r} belongs to "
                f"{default_tenant!r}/{default_corpus!r}; got {tenant_id!r}/{corpus_id!r}"
            )
        return None, None

    @staticmethod
    def _resolve_collections(
        qdrant: QdrantClient,
        explicit_collections: tuple[str, ...] | None,
    ) -> tuple[str, ...]:
        """Resolve active collections from Qdrant aliases, governed registry, and config."""
        if explicit_collections is not None:
            deduped: list[str] = []
            for col in explicit_collections:
                if not isinstance(col, str) or not col.strip():
                    raise ValueError("Explicit collections must contain non-empty names")
                clean = col.strip()
                if clean not in deduped:
                    deduped.append(clean)
            if not deduped:
                raise ValueError("Explicit collections must not be empty")
            return tuple(deduped)

        from app.config import get_settings
        from services.evidence_adapters.qdrant_projection import governed_collection_name
        from services.qdrant_aliases import QdrantAliasManager

        settings = get_settings()
        aliases = QdrantAliasManager(qdrant).list_aliases()
        collections_resp = qdrant.get_collections()
        existing = {
            str(c.name)
            for c in getattr(collections_resp, "collections", [])
            if getattr(c, "name", None)
        }

        ordered: list[str] = []

        def _add(name: str | None) -> None:
            clean = (name or "").strip()
            if clean and clean not in ordered:
                ordered.append(clean)

        for target in aliases.values():
            _add(target)

        governed_col = governed_collection_name()
        _add(governed_col)

        for configured in (
            getattr(settings, "first_person_collection", ""),
            getattr(settings, "qdrant_collection", ""),
            *DEFAULT_COLLECTIONS,
        ):
            clean = (configured or "").strip()
            if clean and clean in existing:
                _add(clean)

        if not ordered:
            for fallback in (
                getattr(settings, "first_person_collection", ""),
                getattr(settings, "qdrant_collection", ""),
                *DEFAULT_COLLECTIONS,
            ):
                _add(fallback)

        return tuple(ordered)

    def takedown(
        self,
        source_identity: str,
        reason: str,
        *,
        dry_run: bool = False,
        collections: tuple[str, ...] | None = None,
        tenant_id: str | None = None,
        corpus_id: str | None = None,
        require_explicit_scope: bool | None = None,
        okf_quarantine: bool = False,
    ) -> dict[str, Any]:
        """Execute a fail-closed cross-store takedown for a video_id, source_url, or span_id."""
        if not isinstance(source_identity, str) or not source_identity.strip():
            raise ValueError("source_identity must be a non-empty string")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")

        source_identity = source_identity.strip()
        reason = reason.strip()

        eff_tenant, eff_corpus, _ = self._validate_scope(
            tenant_id=tenant_id,
            corpus_id=corpus_id,
            require_explicit_scope=require_explicit_scope,
            collections=collections,
        )

        now_iso = datetime.now(UTC).isoformat()
        report: dict[str, Any] = {
            "source_identity": source_identity,
            "reason": reason,
            "dry_run": dry_run,
            "scope": (
                {"tenant_id": eff_tenant, "corpus_id": eff_corpus}
                if eff_tenant is not None and eff_corpus is not None
                else None
            ),
            "timestamp": now_iso,
            "qdrant": {
                "matched_points": 0,
                "quarantined_points": 0,
                "collections_checked": [],
                "collections_affected": [],
                "skipped_frozen": [],
            },
            "redis": {"flushed_keys": 0, "keys": []},
            "database": {"marked_withdrawn": 0, "tables_affected": []},
            "memgraph": {"quarantined_nodes": 0, "quarantined_edges": 0},
            "okf": {"quarantined_entries": 0, "files": []},
            "audit_persisted": False,
            "success": True,
        }

        # 1. Qdrant Takedown
        qdrant = self._get_qdrant()
        if qdrant is None:
            report["success"] = False
            report["qdrant"]["error"] = "unavailable"
        else:
            try:
                resolved_collections = self._resolve_collections(qdrant, collections)
                report["qdrant"]["collections_checked"] = list(resolved_collections)

                from services.evidence_adapters.qdrant_projection import governed_collection_name

                governed_col = governed_collection_name()
                if (eff_tenant is None or eff_corpus is None) and any(
                    col.startswith("governed_evidence_") or (governed_col and col == governed_col)
                    for col in resolved_collections
                ):
                    raise TenantScopeError(
                        "Governed Qdrant collections discovered; explicit tenant_id and corpus_id required"
                    )
            except TenantScopeError:
                raise
            except Exception as exc:
                logger.error(f"Error resolving Qdrant collections for takedown: {exc}")
                report["success"] = False
                report["qdrant"]["error"] = type(exc).__name__
                resolved_collections = ()

            for coll in resolved_collections:
                try:
                    try:
                        c_tenant, c_corpus = self._collection_scope(coll, eff_tenant, eff_corpus)
                    except TenantScopeError as scope_exc:
                        if collections is not None:
                            raise  # caller named the frozen collection explicitly: refuse
                        # Auto-resolved frozen collection cannot hold this foreign
                        # scope's data: record the skip, do not fail the run.
                        report["qdrant"]["skipped_frozen"].append(
                            {"collection": coll, "reason": str(scope_exc)}
                        )
                        continue
                    matched_ids = self._find_matching_qdrant_points(
                        qdrant,
                        coll,
                        source_identity,
                        tenant_id=c_tenant,
                        corpus_id=c_corpus,
                    )
                    # Per-collection counts so a silent 0-match is visible in the receipt.
                    report["qdrant"].setdefault("matched_by_collection", {})[coll] = len(
                        matched_ids
                    )
                    if matched_ids:
                        report["qdrant"]["matched_points"] += len(matched_ids)
                        report["qdrant"]["collections_affected"].append(coll)
                        if not dry_run:
                            quarantine_payload = {
                                "quality_status": "quarantined",
                                "quarantine_reason": f"takedown: {reason}",
                                "rights_status": "revoked",
                                "takedown_at": now_iso,
                            }
                            for batch in _batched(matched_ids, _QDRANT_WRITE_BATCH):
                                # fp-write-ok: rights takedown quarantines (payload flag, no deletion), reviewed 2026-12-07
                                qdrant.set_payload(  # fp-write-ok
                                    collection_name=coll,
                                    payload=quarantine_payload,
                                    points=batch,
                                    wait=True,
                                )
                                verified = qdrant.retrieve(
                                    collection_name=coll, ids=batch, with_payload=True
                                )
                                if len(verified) != len(batch) or not all(
                                    (getattr(pt, "payload", None) or {}).get("quality_status")
                                    == "quarantined"
                                    and (getattr(pt, "payload", None) or {}).get("rights_status")
                                    == "revoked"
                                    for pt in verified
                                ):
                                    raise RuntimeError(
                                        f"Qdrant takedown readback verification failed in {coll}"
                                    )
                            report["qdrant"]["quarantined_points"] += len(matched_ids)
                            logger.info(
                                f"Takedown quarantined {len(matched_ids)} points in collection {coll}"
                            )
                except Exception as exc:
                    logger.error(f"Error executing Qdrant takedown in {coll}: {exc}")
                    report["success"] = False
                    report["qdrant"]["error"] = type(exc).__name__

        # 2. Redis Cache Invalidation
        redis_cli = self._get_redis()
        if redis_cli is None:
            report["success"] = False
            report["redis"]["error"] = "unavailable"
        else:
            try:
                flushed = self._flush_redis_caches(
                    redis_cli,
                    source_identity,
                    dry_run=dry_run,
                    tenant_id=eff_tenant,
                )
                report["redis"]["flushed_keys"] = len(flushed)
                report["redis"]["keys"] = flushed
            except Exception as exc:
                logger.error(f"Error invalidating Redis cache for takedown: {exc}")
                report["success"] = False
                report["redis"]["error"] = type(exc).__name__

        # 3. Supabase / Postgres Citations Withdrawal
        supabase = self._get_supabase()
        if supabase is None:
            report["success"] = False
            report["database"]["error"] = "unavailable"
        else:
            try:
                db_affected = self._mark_db_withdrawn(
                    supabase,
                    source_identity,
                    dry_run=dry_run,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                )
                report["database"]["marked_withdrawn"] = db_affected.get("count", 0)
                report["database"]["tables_affected"] = db_affected.get("tables", [])
            except Exception as exc:
                # Surfaced, not swallowed: a failed DB mark must show in the
                # receipt (success=False) so the operator retries it.
                logger.error(f"Error marking DB records withdrawn: {exc}")
                report["success"] = False
                report["database"]["error"] = type(exc).__name__

        # 3b. Memgraph Graph Quarantine (when driver supplied)
        if self._memgraph is not None:
            try:
                mg_res = self._quarantine_memgraph(
                    self._memgraph,
                    source_identity,
                    reason=reason,
                    now_iso=now_iso,
                    dry_run=dry_run,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                )
                report["memgraph"].update(mg_res)
            except Exception as exc:
                logger.error("Error executing Memgraph takedown: %s", exc)
                report["success"] = False
                report["memgraph"]["error"] = type(exc).__name__

        # 3c. OKF Quarantine (when a directory is supplied, or explicitly requested)
        okf_target_dir = self._okf_dir
        if okf_target_dir is None and okf_quarantine:
            from services.memory.okf_store import OKF_DIR

            okf_target_dir = OKF_DIR
        if okf_target_dir is not None:
            try:
                okf_res = self._quarantine_okf(
                    okf_target_dir,
                    source_identity,
                    reason=reason,
                    now_iso=now_iso,
                    dry_run=dry_run,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                )
                report["okf"].update(okf_res)
            except Exception as exc:
                logger.error("Error executing OKF takedown: %s", exc)
                report["success"] = False
                report["okf"]["error"] = type(exc).__name__

        # 4. Immutable Audit Trail (fsync + readback verified)
        if not dry_run:
            try:
                self._persist_audit_entry(report)
                report["audit_persisted"] = True
            except Exception as exc:
                logger.error(f"Error writing takedown audit log: {exc}")
                report["audit_persisted"] = False
                report["success"] = False
                report["audit_error"] = type(exc).__name__

        return report

    def _find_matching_qdrant_points(
        self,
        client: QdrantClient,
        collection: str,
        source_identity: str,
        *,
        tenant_id: str | None = None,
        corpus_id: str | None = None,
    ) -> list[str]:
        """Find all point IDs in Qdrant matching source_identity (paged across all fields)."""
        matched: set[str] = set()
        scope_conditions: list[qmodels.FieldCondition] = []
        if tenant_id is not None and corpus_id is not None:
            scope_conditions = [
                qmodels.FieldCondition(key="tenant_id", match=qmodels.MatchValue(value=tenant_id)),
                qmodels.FieldCondition(key="corpus_id", match=qmodels.MatchValue(value=corpus_id)),
            ]

        # Direct point ID lookup when source_identity is a valid UUID or integer ID.
        if _is_valid_point_id(source_identity):
            lookup_id: str | int = (
                int(source_identity) if source_identity.isdigit() else source_identity
            )
            res = client.retrieve(collection, ids=[lookup_id], with_payload=True)
            for point in res or ():
                payload = getattr(point, "payload", None) or {}
                if tenant_id is not None and corpus_id is not None:
                    if (
                        payload.get("tenant_id") != tenant_id
                        or payload.get("corpus_id") != corpus_id
                    ):
                        continue
                matched.add(str(point.id))

        for field in _LOOKUP_FIELDS:
            offset: Any = None
            scroll_filter = qmodels.Filter(
                must=[
                    qmodels.FieldCondition(
                        key=field, match=qmodels.MatchValue(value=source_identity)
                    ),
                    *scope_conditions,
                ]
            )
            while True:
                batch, offset = client.scroll(
                    collection_name=collection,
                    scroll_filter=scroll_filter,
                    limit=_QDRANT_SCROLL_PAGE,
                    offset=offset,
                    with_payload=False,
                    with_vectors=False,
                )
                for point in batch:
                    matched.add(str(point.id))
                if offset is None or not batch:
                    break

        return sorted(matched)

    def _flush_redis_caches(
        self,
        redis_cli: Any,
        source_identity: str,
        dry_run: bool = False,
        tenant_id: str | None = None,
    ) -> list[str]:
        """Scan, remove, and readback-verify Redis cache and seen-set entries."""
        plain_keys: list[str] = []
        seen_plain: set[str] = set()
        srem_targets: list[tuple[str, str]] = []
        reported: list[str] = []

        # 1. Pattern scan for exact / semantic cache keys
        cursor = 0
        while True:
            cursor, keys = redis_cli.scan(cursor=cursor, match="*cache*", count=100)
            for key in keys:
                key_str = (
                    key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
                )
                if key_str in seen_plain:
                    continue
                val = redis_cli.get(key)
                if val is not None and source_identity in str(val):
                    seen_plain.add(key_str)
                    plain_keys.append(key_str)
                    reported.append(key_str)
            if cursor == 0:
                break

        # 2. Scan seen-clip sets (*seen_clips* and fp_seen:*)
        seen_patterns = (
            (f"*seen_clips:{tenant_id}:*", f"fp_seen:{tenant_id}:*")
            if tenant_id is not None
            else ("*seen_clips*", "fp_seen:*")
        )
        seen_set_keys: set[str] = set()
        for pattern in seen_patterns:
            cursor = 0
            while True:
                cursor, keys = redis_cli.scan(cursor=cursor, match=pattern, count=100)
                for key in keys:
                    key_str = (
                        key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
                    )
                    if key_str in seen_set_keys:
                        continue
                    seen_set_keys.add(key_str)
                    if redis_cli.sismember(key, source_identity):
                        srem_targets.append((key_str, source_identity))
                        reported.append(f"{key_str} (srem: {source_identity})")
                        if not dry_run:
                            redis_cli.srem(key, source_identity)
                if cursor == 0:
                    break

        if not dry_run:
            for batch in _batched(plain_keys, _REDIS_BATCH):
                # Redis cache keys, not Qdrant points.
                redis_cli.delete(*batch)  # fp-write-ok
            for batch in _batched(plain_keys, _REDIS_BATCH):
                if int(redis_cli.exists(*batch)) != 0:
                    raise RuntimeError("Redis cache key deletion readback verification failed")
            for key_str, member in srem_targets:
                if redis_cli.sismember(key_str, member):
                    raise RuntimeError("Redis seen-set removal readback verification failed")

        return reported

    def _filter_citation_rows_by_scope(
        self,
        supabase: Any,
        rows: list[dict[str, Any]],
        *,
        tenant_id: str,
        corpus_id: str,
    ) -> list[dict[str, Any]]:
        """Keep only message_citations rows anchored to (tenant_id, corpus_id)."""
        if not rows:
            return []

        msg_ids = sorted({str(r["message_id"]) for r in rows if r.get("message_id")})
        msg_tenants: dict[str, str] = {}
        for batch in _batched(msg_ids, _DB_WRITE_BATCH):
            msg_res = (
                supabase.table("chat_messages")
                .select("id,conversation_id")
                .in_("id", batch)
                .execute()
            )
            msg_rows = getattr(msg_res, "data", None)
            if not isinstance(msg_rows, list):
                raise RuntimeError("chat_messages scope lookup returned malformed response")
            conv_ids = sorted(
                {str(m["conversation_id"]) for m in msg_rows if m.get("conversation_id")}
            )
            conv_tenants: dict[str, str] = {}
            for c_batch in _batched(conv_ids, _DB_WRITE_BATCH):
                conv_res = (
                    supabase.table("conversations")
                    .select("id,tenant_id")
                    .in_("id", c_batch)
                    .execute()
                )
                conv_rows = getattr(conv_res, "data", None)
                if not isinstance(conv_rows, list):
                    raise RuntimeError("conversations scope lookup returned malformed response")
                for c in conv_rows:
                    if c.get("id") and c.get("tenant_id"):
                        conv_tenants[str(c["id"])] = str(c["tenant_id"])
            for m in msg_rows:
                tid = conv_tenants.get(str(m.get("conversation_id")))
                if m.get("id") and tid:
                    msg_tenants[str(m["id"])] = tid

        span_ids = sorted({str(r["span_id"]) for r in rows if r.get("span_id")})
        span_scopes: dict[str, tuple[str | None, str | None]] = {}
        for batch in _batched(span_ids, _DB_WRITE_BATCH):
            ev_res = (
                supabase.table("canonical_evidence")
                .select("evidence_id,tenant_id,release_id")
                .in_("evidence_id", batch)
                .execute()
            )
            ev_rows = getattr(ev_res, "data", None)
            if not isinstance(ev_rows, list):
                raise RuntimeError("canonical_evidence scope lookup returned malformed response")
            rel_ids = sorted({str(e["release_id"]) for e in ev_rows if e.get("release_id")})
            rel_corpora: dict[str, str] = {}
            for r_batch in _batched(rel_ids, _DB_WRITE_BATCH):
                rel_res = (
                    supabase.table("source_releases")
                    .select("id,corpus_id")
                    .in_("id", r_batch)
                    .execute()
                )
                rel_rows = getattr(rel_res, "data", None)
                if not isinstance(rel_rows, list):
                    raise RuntimeError("source_releases scope lookup returned malformed response")
                for rel in rel_rows:
                    if rel.get("id") and rel.get("corpus_id"):
                        rel_corpora[str(rel["id"])] = str(rel["corpus_id"])
            for ev in ev_rows:
                if ev.get("evidence_id"):
                    span_scopes[str(ev["evidence_id"])] = (
                        ev.get("tenant_id"),
                        rel_corpora.get(str(ev.get("release_id"))),
                    )

        scoped_rows: list[dict[str, Any]] = []
        for row in rows:
            msg_tid = msg_tenants.get(str(row.get("message_id")))
            span_scope = span_scopes.get(str(row.get("span_id"))) if row.get("span_id") else None
            if msg_tid is not None and msg_tid != tenant_id:
                continue
            if span_scope is not None and span_scope != (tenant_id, corpus_id):
                continue
            # Unknown scope (legacy FP span ids, anonymous chats) is withdrawn too:
            # withdrawal is the safe direction, silently keeping a revoked
            # citation visible is not. Only a KNOWN other scope is skipped.
            scoped_rows.append(row)
        return scoped_rows

    def _mark_db_withdrawn(
        self,
        supabase: Any,
        source_identity: str,
        dry_run: bool = False,
        *,
        tenant_id: str | None = None,
        corpus_id: str | None = None,
    ) -> dict[str, Any]:
        """Flag ``message_citations`` rows for the source as withdrawn (paged + verified)."""
        ids = [source_identity]
        if "v=" in source_identity:  # a watch URL: also match its bare video id
            from urllib.parse import parse_qs, urlsplit

            vid = (parse_qs(urlsplit(source_identity).query).get("v") or [""])[0]
            if vid and vid not in ids:
                ids.append(vid)

        all_rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            res = (
                supabase.table("message_citations")
                .select("id,message_id,span_id,video_id,withdrawn_by_source")
                .in_("video_id", ids)
                .order("id")
                .range(offset, offset + _DB_PAGE_SIZE - 1)
                .execute()
            )
            page = getattr(res, "data", None)
            if not isinstance(page, list):
                raise RuntimeError("message_citations lookup returned malformed response")
            all_rows.extend(page)
            if len(page) < _DB_PAGE_SIZE:
                break
            offset += _DB_PAGE_SIZE

        if tenant_id is not None and corpus_id is not None:
            all_rows = self._filter_citation_rows_by_scope(
                supabase, all_rows, tenant_id=tenant_id, corpus_id=corpus_id
            )

        row_ids = [row["id"] for row in all_rows]
        if row_ids and not dry_run:
            for batch in _batched(row_ids, _DB_WRITE_BATCH):
                supabase.table("message_citations").update({"withdrawn_by_source": True}).in_(
                    "id", batch
                ).execute()
                verify_res = (
                    supabase.table("message_citations")
                    .select("id,withdrawn_by_source")
                    .in_("id", batch)
                    .execute()
                )
                verified = getattr(verify_res, "data", None)
                if not isinstance(verified, list) or len(verified) != len(batch):
                    raise RuntimeError("message_citations takedown readback count mismatch")
                if not all(row.get("withdrawn_by_source") is True for row in verified):
                    raise RuntimeError("message_citations takedown readback verification failed")

        return {"count": len(row_ids), "tables": ["message_citations"] if row_ids else []}

    def _persist_audit_entry(self, report: dict[str, Any]) -> None:
        """Append the takedown receipt durably and verify it by readback.

        Default: one row in governance_audit_ledger (insert + readback by id). With an explicit
        audit_log_path: a local JSONL line with fsync + readback.
        """
        persisted_record = {**report, "audit_persisted": True}
        if self._audit_log_path is None:
            client = self._ledger_client or governance_ledger.default_client()
            # JSON round-trip so the readback comparison sees exactly what the store keeps.
            payload_obj = json.loads(json.dumps(persisted_record, ensure_ascii=False))
            governance_ledger.append(
                client, "corpus_takedown", str(report["source_identity"]), payload_obj
            )
            return
        self._audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(persisted_record, ensure_ascii=False)
        with open(self._audit_log_path, "a", encoding="utf-8") as f:
            f.write(payload + "\n")
            f.flush()
            os.fsync(f.fileno())
        dir_fd = os.open(self._audit_log_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

        lines = self._audit_log_path.read_text(encoding="utf-8").splitlines()
        if not lines or json.loads(lines[-1]) != persisted_record:
            raise RuntimeError("Takedown audit log readback verification failed")

    @staticmethod
    def _candidate_source_ids(source_identity: str) -> list[str]:
        ids = [source_identity]
        if "v=" in source_identity:
            from urllib.parse import parse_qs, urlsplit

            vid = (parse_qs(urlsplit(source_identity).query).get("v") or [""])[0]
            if vid and vid not in ids:
                ids.append(vid)
        return ids

    @classmethod
    def _quarantine_memgraph(
        cls,
        driver: Any,
        source_identity: str,
        *,
        reason: str,
        now_iso: str,
        dry_run: bool,
        tenant_id: str | None,
        corpus_id: str | None,
    ) -> dict[str, int]:
        """Quarantine matching nodes and edges in Memgraph with readback verification."""
        ids = cls._candidate_source_ids(source_identity)
        scope_n = (
            "AND n.tenant_id = $tenant_id AND n.corpus_id = $corpus_id"
            if tenant_id is not None and corpus_id is not None
            else ""
        )
        scope_r = (
            "AND r.tenant_id = $tenant_id AND r.corpus_id = $corpus_id"
            if tenant_id is not None and corpus_id is not None
            else ""
        )
        match_n = (
            "MATCH (n) WHERE (n.video_id IN $ids OR n.source_id IN $ids "
            "OR n.source_doc_id IN $ids OR n.evidence_id IN $ids OR n.span_id IN $ids) "
            f"{scope_n}"
        )
        match_r = (
            "MATCH ()-[r]->() WHERE (r.video_id IN $ids OR r.source_id IN $ids "
            "OR r.source_doc_id IN $ids) "
            f"{scope_r}"
        )
        params: dict[str, Any] = {
            "ids": ids,
            "reason": reason,
            "takedown_at": now_iso,
            "tenant_id": tenant_id,
            "corpus_id": corpus_id,
        }
        with driver.session() as session:
            if dry_run:
                n_row = session.run(f"{match_n} RETURN count(n) AS cnt", **params).single()
                r_row = session.run(f"{match_r} RETURN count(r) AS cnt", **params).single()
                return {
                    "quarantined_nodes": int((n_row or {}).get("cnt") or 0),
                    "quarantined_edges": int((r_row or {}).get("cnt") or 0),
                }
            n_row = session.run(
                f"{match_n} SET n:Quarantined, n.rights_status = 'revoked', "
                "n.release_status = 'withdrawn', n.takedown_at = $takedown_at, "
                "n.takedown_reason = $reason RETURN count(n) AS cnt",
                **params,
            ).single()
            r_row = session.run(
                f"{match_r} SET r.rights_status = 'revoked', r.release_status = 'withdrawn', "
                "r.takedown_at = $takedown_at, r.takedown_reason = $reason RETURN count(r) AS cnt",
                **params,
            ).single()
            verify_n = session.run(
                f"{match_n} AND (NOT n:Quarantined OR coalesce(n.rights_status, '') <> 'revoked') "
                "RETURN count(n) AS remaining",
                **params,
            ).single()
            if int((verify_n or {}).get("remaining") or 0) != 0:
                raise RuntimeError("Memgraph takedown readback verification failed")
            return {
                "quarantined_nodes": int((n_row or {}).get("cnt") or 0),
                "quarantined_edges": int((r_row or {}).get("cnt") or 0),
            }

    @classmethod
    def _quarantine_okf(
        cls,
        okf_dir: Path,
        source_identity: str,
        *,
        reason: str,
        now_iso: str,
        dry_run: bool,
        tenant_id: str | None,
        corpus_id: str | None,
    ) -> dict[str, Any]:
        """Move matching live OKF markdown entries to staging/_revoked and clear compiled index."""
        import yaml

        from services.memory.okf_store import (
            NON_CONCEPT_FILENAMES,
            RESERVED_FILENAMES,
            _parse_frontmatter,
            _video_id_from_source,
            invalidate_compiled_index_cache,
        )

        ids = set(cls._candidate_source_ids(source_identity))
        excluded = frozenset({"staging", "_scripts"})
        matched_paths: list[Path] = []
        if okf_dir.exists():
            for p in sorted(okf_dir.rglob("*.md")):
                if any(part in p.parts for part in excluded):
                    continue
                if p.name in RESERVED_FILENAMES or p.name in NON_CONCEPT_FILENAMES:
                    continue
                meta, _body = _parse_frontmatter(p.read_text(encoding="utf-8"))
                if tenant_id and meta.get("tenant_id") and str(meta.get("tenant_id")) != tenant_id:
                    continue
                if corpus_id and meta.get("corpus_id") and str(meta.get("corpus_id")) != corpus_id:
                    continue
                src_vals = {
                    str(meta.get("source") or "").strip(),
                    str(meta.get("resource") or "").strip(),
                    str(meta.get("video_id") or "").strip(),
                    str(meta.get("source_id") or "").strip(),
                    str(meta.get("source_span_id") or "").strip(),
                    str(_video_id_from_source(str(meta.get("source") or "")) or "").strip(),
                    str(_video_id_from_source(str(meta.get("resource") or "")) or "").strip(),
                }
                if ids & {v for v in src_vals if v}:
                    matched_paths.append(p)

        if dry_run or not matched_paths:
            return {
                "quarantined_entries": len(matched_paths),
                "files": [p.name for p in matched_paths],
            }

        revoked_dir = okf_dir / "staging" / "_revoked"
        revoked_dir.mkdir(parents=True, exist_ok=True)
        revoked_titles: set[str] = set()
        for p in matched_paths:
            meta, body = _parse_frontmatter(p.read_text(encoding="utf-8"))
            meta["lifecycle_state"] = "revoked"
            meta["status"] = "revoked"
            meta["rights_status"] = "revoked"
            meta["takedown_reason"] = reason
            meta["takedown_at"] = now_iso
            meta["original_relative_path"] = str(p.relative_to(okf_dir))
            target = revoked_dir / p.name
            target.write_text(
                "---\n" + yaml.safe_dump(meta, default_flow_style=False) + "---\n\n" + body + "\n",
                encoding="utf-8",
            )
            p.unlink()
            if str(meta.get("title") or "").strip():
                revoked_titles.add(str(meta["title"]).strip())

        # memory/okf/compiled.json is a tracked runtime artifact (AGENTS.md X3): never
        # unlink it. Rewrite it without the revoked entries and leave a `.revoked`
        # marker beside it so the takedown stays visible and auditable.
        compiled_path = okf_dir / "compiled.json"
        revoked_filenames = {p.name for p in matched_paths}
        if compiled_path.exists():
            try:
                raw = json.loads(compiled_path.read_text(encoding="utf-8"))
                container = raw if isinstance(raw, dict) else None
                entries = container.get("entries") if container is not None else raw
                if isinstance(entries, list):
                    kept = [
                        e
                        for e in entries
                        if not (
                            isinstance(e, dict)
                            and (
                                str(e.get("title") or "").strip() in revoked_titles
                                or Path(str(e.get("path") or "")).name in revoked_filenames
                            )
                        )
                    ]
                    payload: Any = {**container, "entries": kept} if container is not None else kept
                    temp_path = compiled_path.with_name(
                        f".{compiled_path.name}.{uuid.uuid4().hex}.tmp"
                    )
                    temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    os.replace(temp_path, compiled_path)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Could not rewrite compiled OKF index %s: %s", compiled_path, exc)

        marker_path = compiled_path.with_name(f"{compiled_path.name}.revoked")
        marker_path.write_text(
            json.dumps(
                {
                    "revoked_at": now_iso,
                    "reason": reason,
                    "source_identity": source_identity,
                    "tenant_id": tenant_id,
                    "corpus_id": corpus_id,
                    "files": sorted(revoked_filenames),
                    "titles": sorted(revoked_titles),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        invalidate_compiled_index_cache()
        return {
            "quarantined_entries": len(matched_paths),
            "files": [p.name for p in matched_paths],
        }
