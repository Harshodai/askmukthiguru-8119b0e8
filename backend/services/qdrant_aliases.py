"""
Mukthi Guru — Qdrant Alias & Blue-Green Collection Management

Provides atomic collection alias operations and blue-green shadow collection
lifecycle management for zero-downtime corpus updates and safe rollbacks.
Follows Delta Lake / Apache Iceberg snapshot isolation principles:
  1. Ingest/re-index into a fresh timestamped shadow collection (e.g. spiritual_wisdom_v20260925_120000).
  2. Execute post-ingestion verification gates (NDCG, tamper audit, point count check).
  3. Atomically swap the alias pointer using Qdrant's `update_collection_aliases`.
  4. Preserve previous collections for instant rollback.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http import models

from services import governance_ledger
from services.qdrant.client import QdrantClientManager

logger = logging.getLogger(__name__)

_LEDGER_KIND = "qdrant_alias_swap"


_FINGERPRINT_KEYS = ("points", "ids_sha256", "points_sha256")


def _extract_fingerprint(fp: Any, collection: str) -> dict[str, Any] | None:
    """Validate and normalize a collection fingerprint for ledger storage/comparison."""
    if not isinstance(fp, dict):
        return None
    if fp.get("collection") not in (None, collection):
        return None
    points = fp.get("points")
    if isinstance(points, bool) or not isinstance(points, int) or points < 0:
        return None
    normalized: dict[str, Any] = {"collection": collection, "points": points}
    for key in ("ids_sha256", "points_sha256"):
        val = fp.get(key)
        if (
            not isinstance(val, str)
            or len(val) != 64
            or any(c not in "0123456789abcdef" for c in val)
        ):
            return None
        normalized[key] = val
    return normalized


class QdrantAliasError(Exception):
    """Base exception for Qdrant alias management errors."""

    pass


# Payload index types Qdrant accepts in create_payload_index(field_schema=...).
# Anything outside this set is skipped (with a warning) rather than sent to
# the server, so a future index kind can never break shadow creation.
_SHADOW_INDEX_TYPES = frozenset({"keyword", "integer", "float", "bool", "text", "datetime", "uuid"})


def _shadow_payload_indexes(col_info: Any) -> list[tuple[str, str]]:
    """Index list for a shadow collection, derived from the SOURCE
    collection's live payload_schema (not a hardcoded list).

    Returns [(field_name, schema_type), ...]. Falls back to
    QdrantClientManager._PAYLOAD_INDEXES when the source exposes no usable
    schema. Keeps shadow == source by construction — the parity invariant
    asserted in backend/tests/test_fp_shadow_index_parity.py.
    """
    schema = getattr(col_info, "payload_schema", None) or {}
    derived: list[tuple[str, str]] = []
    for field_name, index_info in schema.items():
        data_type = str(getattr(index_info, "data_type", "") or "").lower()
        if data_type in _SHADOW_INDEX_TYPES:
            derived.append((field_name, data_type))
        else:
            logger.warning(
                f"[QdrantAliasManager] Skipping shadow index on {field_name!r}: "
                f"unsupported data_type {data_type!r}"
            )
    if derived:
        return derived
    logger.warning(
        "[QdrantAliasManager] Source collection exposes no payload_schema; "
        "falling back to QdrantClientManager._PAYLOAD_INDEXES"
    )
    return list(QdrantClientManager._PAYLOAD_INDEXES)


class QdrantAliasManager:
    """
    Manages Qdrant collection aliases and blue-green shadow deployments.
    """

    def __init__(
        self,
        client: QdrantClient | None = None,
        ledger_path: str | None = None,
        ledger_client: Any = None,
    ) -> None:
        if client is not None:
            self._client = client
        else:
            self._client = QdrantClientManager().client
        # Durable ledger (decision 2026-12-08): Supabase governance_audit_ledger by default, because
        # Railway wipes local disk on redeploy and a rollback is bound to the ledger head. A local
        # file is used only when a caller passes ledger_path explicitly (tests, offline drills).
        self._ledger_path = Path(ledger_path) if ledger_path else None
        self._ledger_client = ledger_client

    @property
    def client(self) -> QdrantClient:
        return self._client

    def _ledger_db(self) -> Any:
        """Supabase client for the durable ledger; raises when unreachable (no disk fallback)."""
        if self._ledger_client is None:
            self._ledger_client = governance_ledger.default_client()
        return self._ledger_client

    def _read_ledger_entries(self) -> list[dict[str, Any]]:
        if self._ledger_path is None:
            rows = governance_ledger.entries(self._ledger_db(), _LEDGER_KIND)
            return [row["payload"] for row in rows]
        if not self._ledger_path.exists():
            return []
        try:
            data = json.loads(self._ledger_path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"[QdrantAliasManager] Ledger unreadable: {e}")
            return []
        return data if isinstance(data, list) else []

    def _append_ledger_entry(
        self,
        alias: str,
        from_collection: str | None,
        to_collection: str,
        *,
        from_fingerprint: dict[str, Any] | None = None,
        to_fingerprint: dict[str, Any] | None = None,
    ) -> None:
        """Record a completed alias swap and collection fingerprints in the ledger."""
        entry = {
            "alias": alias,
            "from": from_collection,
            "to": to_collection,
            "at": datetime.now(UTC).isoformat(),
            "from_fingerprint": (
                _extract_fingerprint(from_fingerprint, from_collection) if from_collection else None
            ),
            "to_fingerprint": _extract_fingerprint(to_fingerprint, to_collection),
        }
        if self._ledger_path is None:
            # JSON round-trip so the readback comparison sees exactly what the store keeps.
            stored = json.loads(json.dumps(entry))
            governance_ledger.append(self._ledger_db(), _LEDGER_KIND, alias, stored)
            return
        entries = self._read_ledger_entries()
        entries.append(entry)
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self._ledger_path.write_text(json.dumps(entries, indent=2))

    def import_legacy_ledger_file(self, path: str) -> int:
        """One-off: copy swaps from the old local ledger file into the durable table.

        Without it the first rollback after this change finds no predecessor (it fails closed).
        Entries already present (same alias, from, to, at) are skipped, so a rerun is harmless.
        """
        data = json.loads(Path(path).read_text())
        if not isinstance(data, list):
            raise ValueError("legacy ledger file is not a JSON list")
        client = self._ledger_db()
        seen = {
            (e.get("alias"), e.get("from"), e.get("to"), e.get("at"))
            for e in (r["payload"] for r in governance_ledger.entries(client, _LEDGER_KIND))
        }
        added = 0
        for entry in data:
            if not isinstance(entry, dict) or not isinstance(entry.get("alias"), str):
                raise ValueError(f"malformed legacy ledger entry: {entry!r}")
            key = (entry["alias"], entry.get("from"), entry.get("to"), entry.get("at"))
            if key in seen:
                continue
            governance_ledger.append(client, _LEDGER_KIND, entry["alias"], entry)
            seen.add(key)
            added += 1
        return added

    def _last_ledger_entry(self, alias: str) -> dict[str, Any] | None:
        for entry in reversed(self._read_ledger_entries()):
            if entry.get("alias") == alias:
                return entry
        return None

    def _find_ledger_predecessor_entry(self, alias: str, predecessor: str) -> dict[str, Any] | None:
        for entry in reversed(self._read_ledger_entries()):
            if entry.get("alias") == alias and entry.get("from") == predecessor:
                return entry
        return None

    def list_aliases(self) -> dict[str, str]:
        """
        Return a mapping of alias_name -> collection_name for all existing aliases.
        """
        try:
            resp = self._client.get_aliases()
            return {item.alias_name: item.collection_name for item in resp.aliases}
        except Exception as e:
            logger.error(f"[QdrantAliasManager] Failed to list aliases: {e}")
            raise QdrantAliasError(f"Failed to list aliases: {e}") from e

    def get_alias_target(self, alias_name: str) -> str | None:
        """
        Get the collection name currently pointed to by alias_name, or None if not found.
        """
        aliases = self.list_aliases()
        return aliases.get(alias_name)

    def get_aliases_for_collection(self, collection_name: str) -> list[str]:
        """
        Return all alias names that point to the specified collection.
        """
        try:
            resp = self._client.get_collection_aliases(collection_name)
            return [item.alias_name for item in resp.aliases]
        except Exception as e:
            logger.error(f"[QdrantAliasManager] Failed to get aliases for {collection_name}: {e}")
            raise QdrantAliasError(f"Failed to get aliases for {collection_name}: {e}") from e

    def create_shadow_collection(
        self,
        base_collection_or_alias: str,
        suffix: str | None = None,
    ) -> str:
        """
        Create a new timestamped shadow collection inheriting schema, vector configs,
        and payload indexes from base_collection_or_alias.

        Returns the newly created collection name.
        """
        # Resolve target collection if base is an alias
        target_name = self.get_alias_target(base_collection_or_alias) or base_collection_or_alias

        try:
            col_info = self._client.get_collection(target_name)
        except Exception as e:
            logger.error(f"[QdrantAliasManager] Base collection {target_name} not found: {e}")
            raise QdrantAliasError(f"Base collection {target_name} does not exist: {e}") from e

        # Determine shadow collection name
        if not suffix:
            now_str = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            suffix = f"v{now_str}"

        # Clean base name (strip existing _v<timestamp> if present to prevent stacking)
        base_clean = re.sub(r"_v\d{8}(?:_\d{6})?$", "", base_collection_or_alias)
        shadow_name = f"{base_clean}_{suffix}"

        # Extract vector and configuration from existing collection
        params = col_info.config.params
        vectors_config = params.vectors
        sparse_config = params.sparse_vectors
        quantization_config = col_info.config.quantization_config

        # Convert read-side config models to their create-side Diff equivalents.
        # create_collection() expects HnswConfigDiff / OptimizersConfigDiff / WalConfigDiff;
        # passing the raw read models raises a validation error at runtime.
        _hnsw = col_info.config.hnsw_config
        hnsw_config_diff: models.HnswConfigDiff | None = (
            models.HnswConfigDiff(
                m=_hnsw.m,
                ef_construct=_hnsw.ef_construct,
                full_scan_threshold=_hnsw.full_scan_threshold,
                max_indexing_threads=_hnsw.max_indexing_threads,
                on_disk=_hnsw.on_disk,
                payload_m=_hnsw.payload_m,
            )
            if _hnsw is not None
            else None
        )

        _opt = col_info.config.optimizer_config
        optimizer_config_diff: models.OptimizersConfigDiff | None = (
            models.OptimizersConfigDiff(
                deleted_threshold=_opt.deleted_threshold,
                vacuum_min_vector_number=_opt.vacuum_min_vector_number,
                default_segment_number=_opt.default_segment_number,
                max_segment_size=_opt.max_segment_size,
                memmap_threshold=_opt.memmap_threshold,
                indexing_threshold=_opt.indexing_threshold,
                flush_interval_sec=_opt.flush_interval_sec,
                max_optimization_threads=_opt.max_optimization_threads,
            )
            if _opt is not None
            else None
        )

        _wal = col_info.config.wal_config
        wal_config_diff: models.WalConfigDiff | None = (
            models.WalConfigDiff(
                wal_capacity_mb=_wal.wal_capacity_mb,
                wal_segments_ahead=_wal.wal_segments_ahead,
            )
            if _wal is not None
            else None
        )

        logger.info(
            f"[QdrantAliasManager] Creating shadow collection {shadow_name} matching {target_name}"
        )

        try:
            self._client.create_collection(
                collection_name=shadow_name,
                vectors_config=vectors_config,
                sparse_vectors_config=sparse_config,
                quantization_config=quantization_config,
                hnsw_config=hnsw_config_diff,
                optimizers_config=optimizer_config_diff,
                wal_config=wal_config_diff,
            )
        except Exception as e:
            logger.error(
                f"[QdrantAliasManager] Failed to create shadow collection {shadow_name}: {e}"
            )
            raise QdrantAliasError(f"Failed to create collection {shadow_name}: {e}") from e

        # Replicate payload indexes from the SOURCE collection's live schema
        # (Q-rec#1 parity fix 2026-10-04: the old code replicated
        # QdrantClientManager._PAYLOAD_INDEXES — the main-corpus list — which
        # silently dropped every FP-only index on shadow rebuilds
        # (start_ms/end_ms/transcript_hash/group_id/provenance_kind/
        # quality_status/first_person_eligible/is_verbatim/rights_cleared/
        # verbatim_text/question_text) and added main-corpus-only ones
        # (raptor_level/source_type/language/tags/text/topic/content_type/
        # title/tenant_id/corpus_id/parent_id/domain_rights_status).
        # Source-schema replication keeps shadow == source for ANY collection.
        # Falls back to the main-corpus list only when the source exposes no
        # schema (old servers / mocked info) to preserve prior behavior.
        for field_name, schema_type in _shadow_payload_indexes(col_info):
            try:
                self._client.create_payload_index(
                    collection_name=shadow_name,
                    field_name=field_name,
                    field_schema=schema_type,
                )
            except Exception as e:
                logger.warning(
                    f"[QdrantAliasManager] Failed to create payload index on {shadow_name}.{field_name}: {e}"
                )

        logger.info(f"[QdrantAliasManager] Successfully created shadow collection {shadow_name}")
        return shadow_name

    def _target_fingerprint(self, collection: str) -> dict[str, Any]:
        """Fresh content fingerprint of the collection about to serve.

        ponytail: scrolls every point with vectors into memory; fine at the current
        ~5k points, switch to a streaming digest if the corpus grows by 100x.
        """
        from scripts.ops.collection_fingerprint import fingerprint_from_points

        points: list[Any] = []
        offset = None
        while True:
            batch, offset = self._client.scroll(
                collection, limit=256, offset=offset, with_payload=True, with_vectors=True
            )
            points.extend(batch)
            if offset is None:
                break
        return {"collection": collection, **fingerprint_from_points(points)}

    def atomic_alias_swap(
        self,
        alias_name: str,
        new_target_collection: str,
        *,
        promotion_packet: str | Path,
    ) -> dict[str, Any]:
        """Promote: verify the review packet against the target's fresh fingerprint, then swap.

        Row 26.8.7: the only public way to move an alias forward, so no caller can
        skip the quality gate. Only rollback_alias bypasses it (restoring a
        previously-served collection must stay possible when the packet is the problem).
        """
        from services.first_person_release import verify_promotion_packet

        try:
            self._client.get_collection(new_target_collection)
        except Exception as e:
            raise ValueError(
                f"Target collection '{new_target_collection}' does not exist: {e}"
            ) from e
        to_fingerprint = self._target_fingerprint(new_target_collection)
        verify_promotion_packet(promotion_packet, to_fingerprint)
        return self._swap_alias_unchecked(
            alias_name, new_target_collection, to_fingerprint=to_fingerprint
        )

    def _swap_alias_unchecked(
        self,
        alias_name: str,
        new_target_collection: str,
        *,
        from_fingerprint: dict[str, Any] | None = None,
        to_fingerprint: dict[str, Any] | None = None,
        expected_current: str | None = None,
        check_expected_current: bool = False,
    ) -> dict[str, Any]:
        """
        Atomically points alias_name to new_target_collection.
        Private: callers must have verified a promotion packet or the ledger-bound
        rollback rules. ``check_expected_current`` makes it compare-and-swap.
        If alias_name already points to an existing collection, the delete and create
        operations are executed in a single atomic transaction.
        """
        # Validate that the target collection exists
        try:
            self._client.get_collection(new_target_collection)
        except Exception as e:
            raise ValueError(
                f"Target collection '{new_target_collection}' does not exist: {e}"
            ) from e

        current_target = self.get_alias_target(alias_name)
        # CAS: the alias must still be where the caller validated it (Qdrant has no
        # server-side CAS; this re-read immediately before the update is the tightest
        # window available. ponytail: residual race is microseconds, not zero).
        if check_expected_current and current_target != expected_current:
            raise QdrantAliasError(
                f"Alias '{alias_name}' moved: expected {expected_current!r}, found {current_target!r}"
            )
        if current_target == new_target_collection:
            logger.info(
                f"[QdrantAliasManager] Alias '{alias_name}' already points to '{new_target_collection}'. No-op."
            )
            return {
                "status": "unchanged",
                "alias_name": alias_name,
                "collection_name": new_target_collection,
                "previous_collection": current_target,
            }

        if current_target and from_fingerprint is None:
            from_fingerprint = self._target_fingerprint(current_target)
        if to_fingerprint is None:
            to_fingerprint = self._target_fingerprint(new_target_collection)

        # Fail before moving the alias if the ledger cannot record it: an unrecorded swap would
        # leave rollback with no bound predecessor.
        if self._ledger_path is None:
            # A read, not just a client: proves the table exists (migration applied) and is
            # readable before the alias moves.
            governance_ledger.entries(self._ledger_db(), _LEDGER_KIND, alias_name)

        operations: list[models.ChangeAliasesOperation] = []
        if current_target:
            operations.append(
                models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=alias_name))
            )

        operations.append(
            models.CreateAliasOperation(
                create_alias=models.CreateAlias(
                    collection_name=new_target_collection,
                    alias_name=alias_name,
                )
            )
        )

        logger.info(
            f"[QdrantAliasManager] Swapping alias '{alias_name}': {current_target} -> {new_target_collection}"
        )

        try:
            res = self._client.update_collection_aliases(change_aliases_operations=operations)
            if not res:
                raise QdrantAliasError(f"update_collection_aliases returned false for {alias_name}")
        except Exception as e:
            logger.error(f"[QdrantAliasManager] Failed atomic alias swap for {alias_name}: {e}")
            raise QdrantAliasError(f"Atomic alias swap failed: {e}") from e

        # Post-condition verification
        verified_target = self.get_alias_target(alias_name)
        if verified_target != new_target_collection:
            raise QdrantAliasError(
                f"Alias swap verification failed! Expected '{new_target_collection}', got '{verified_target}'"
            )

        try:
            self._append_ledger_entry(
                alias_name,
                current_target,
                new_target_collection,
                from_fingerprint=from_fingerprint,
                to_fingerprint=to_fingerprint,
            )
        except Exception as e:
            raise QdrantAliasError(
                f"Alias '{alias_name}' now points to '{new_target_collection}' but the ledger "
                f"write failed ({type(e).__name__}); record it before any rollback"
            ) from e

        return {
            "status": "success",
            "alias_name": alias_name,
            "collection_name": new_target_collection,
            "previous_collection": current_target,
            "swapped_at": datetime.now(UTC).isoformat(),
        }

    def _can_rollback_without_packet(
        self,
        *,
        alias_name: str,
        previous_collection: str,
        current_target: str | None,
        last_entry: dict[str, Any] | None,
        live_fp: dict[str, Any],
    ) -> tuple[bool, str]:
        if last_entry is None:
            return False, "no ledger entry for alias"
        if not current_target or current_target != last_entry.get("to"):
            return (
                False,
                f"alias '{alias_name}' points to {current_target!r}, not ledger head {last_entry.get('to')!r}",
            )
        # Only the *immediately* previous served collection is exempt; any older
        # predecessor must come with a verified packet like a promotion.
        if last_entry.get("from") != previous_collection:
            return (
                False,
                f"{previous_collection!r} is not the immediate predecessor "
                f"{last_entry.get('from')!r} of '{alias_name}'",
            )
        pred_entry = last_entry if last_entry.get("from_fingerprint") else None
        if pred_entry is None:
            return (
                False,
                f"{previous_collection!r} is not a recorded predecessor for '{alias_name}'",
            )
        recorded_fp = _extract_fingerprint(pred_entry.get("from_fingerprint"), previous_collection)
        if recorded_fp is None:
            return False, f"predecessor {previous_collection!r} has no recorded fingerprint"
        live_norm = _extract_fingerprint(live_fp, previous_collection)
        if live_norm is None or live_norm != recorded_fp:
            return False, f"live fingerprint of {previous_collection!r} drifted from ledger"
        return True, ""

    def rollback_alias(
        self,
        alias_name: str,
        previous_collection: str | None = None,
        *,
        promotion_packet: str | Path | None = None,
    ) -> dict[str, Any]:
        """
        Roll back alias_name to previous_collection atomically.

        Packet exemption is bound strictly to the ledger: the live alias must
        match the ledger's latest ``to`` target, ``previous_collection`` must be
        a fingerprinted predecessor for this exact alias, and its live content
        fingerprint must match the ledger record. Otherwise a verified
        ``promotion_packet`` is required.
        """
        from services.first_person_release import FirstPersonReleaseError, verify_promotion_packet

        last_entry = self._last_ledger_entry(alias_name)
        if previous_collection is None:
            if not last_entry or not last_entry.get("from"):
                raise QdrantAliasError(
                    f"No ledger entry with a previous collection found for alias "
                    f"'{alias_name}'; pass previous_collection explicitly."
                )
            previous_collection = last_entry["from"]

        try:
            self._client.get_collection(previous_collection)
        except Exception as e:
            raise ValueError(
                f"Target collection '{previous_collection}' does not exist: {e}"
            ) from e

        live_fp = self._target_fingerprint(previous_collection)
        current_target = self.get_alias_target(alias_name)
        exempt, refusal_reason = self._can_rollback_without_packet(
            alias_name=alias_name,
            previous_collection=previous_collection,
            current_target=current_target,
            last_entry=last_entry,
            live_fp=live_fp,
        )
        if not exempt:
            if promotion_packet is None or (
                isinstance(promotion_packet, str) and not promotion_packet.strip()
            ):
                raise FirstPersonReleaseError(
                    f"Rollback to {previous_collection!r} requires a valid promotion_packet: {refusal_reason}"
                )
            verify_promotion_packet(promotion_packet, live_fp)

        logger.warning(
            f"[QdrantAliasManager] Executing ROLLBACK for alias '{alias_name}' to '{previous_collection}'"
        )
        return self._swap_alias_unchecked(
            alias_name=alias_name,
            new_target_collection=previous_collection,
            to_fingerprint=live_fp,
            expected_current=current_target,
            check_expected_current=True,
        )

    def cleanup_old_collections(
        self,
        alias_name: str,
        prefix: str | None = None,
        keep_last_n: int = 3,
        dry_run: bool = True,
    ) -> list[str]:
        """
        List or delete historical shadow collections matching the prefix.

        SAFETY INVARIANT:
        The collection currently pointed to by alias_name is strictly protected
        and will never be deleted, even if keep_last_n is 0.
        """
        if keep_last_n < 1:
            raise ValueError("keep_last_n must be >= 1 to ensure rollback safety.")

        all_cols = [c.name for c in self._client.get_collections().collections]

        match_prefix = prefix or f"{alias_name}_v"
        matching_cols = [c for c in all_cols if c.startswith(match_prefix)]
        # Sort lexicographically by version timestamp
        matching_cols.sort()

        if len(matching_cols) <= keep_last_n:
            return []

        # Candidate collections to remove (oldest first)
        candidates = matching_cols[:-keep_last_n]
        # Guarantee any collection that ANY alias currently points to is
        # never deleted, not just this alias_name's own current target.
        protected_targets = set(self.list_aliases().values())
        candidates = [c for c in candidates if c not in protected_targets]

        deleted: list[str] = []
        for col_name in candidates:
            if dry_run:
                logger.info(
                    f"[QdrantAliasManager] [DRY RUN] Would delete stale collection: {col_name}"
                )
                deleted.append(col_name)
            else:
                logger.warning(f"[QdrantAliasManager] Deleting stale shadow collection: {col_name}")
                try:
                    self._client.delete_collection(col_name)
                    deleted.append(col_name)
                except Exception as e:
                    logger.error(f"[QdrantAliasManager] Failed to delete {col_name}: {e}")

        return deleted
