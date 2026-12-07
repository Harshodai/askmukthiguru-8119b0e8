"""
Mukthi Vault — Second Brain service (per-user, owner-blind knowledge graph).

Responsibilities
----------------
1. Provision + manage each user's vault key (DEK), in Mode A or Mode B.
2. Extract personal-knowledge artifacts from conversations (async, LLM).
3. Store them encrypted (AES-256-GCM) in Postgres; embeddings in the shared
   Second-Brain Qdrant collection (vault_index.py), filtered by user_id.
4. Retrieve them at query time, decrypt in memory only, and hand a bounded
   "personal context" block to the generation layer.
5. Honor erasure: per-item forget, full crypto-shredding (drop the DEK),
   and export (GDPR/DSAR) — export happens only in the owner's session.

Non-goals (enforced by design)
------------------------------
* No admin/operator read path. There is deliberately NO service method that
  takes a user_id and returns plaintext without that user's vault being
  unlocked in the same call. Support tooling gets ciphertext + metadata.
* No cross-user reads. Every query is scoped by user_id AND, in Mode B, is
  impossible without the user's passphrase.

Integration points (this codebase)
-----------------------------------
* `embedding_service`: services.embedding_service.EmbeddingService — uses
  its `encode_single_async(text)` method (not `.embed()` — that method
  doesn't exist on this service).
* `supabase_client`: the ServiceContainer's `self.supabase_client`
  (app.dependencies.get_container()), not a module-level `app.db.get_supabase`
  (no such module exists in this codebase).
* `qdrant_client`: a `vault_index.VaultIndex` instance (duck-typed: upsert /
  search / delete_item / delete_all), NOT the raw qdrant_client.QdrantClient
  and NOT services.qdrant_service.QdrantService (that facade is single-
  collection-per-process and has no per-name ensure_collection/upsert/search
  shape). Optional — personal_context() degrades to recency/confidence
  ordering when embedding_service/qdrant_client are falsy.
* `llm_service`: any services.llm.base.LLMProvider implementation (e.g. the
  container's `self.ollama`) — uses its `generate(system_prompt, user_prompt,
  **kwargs)` method (not `.complete()` — that method doesn't exist here).
* Read from `app/orchestrator_utils.py:prepare_user_memory` (context
  injection). Written per turn by `app/pipeline/stages/memory_stage.py`'s
  `_write_vault_turn` ONLY when `feature_memory_write` is on; it defaults to
  False, so on the default config no post-response Second Brain write happens.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

from pydantic import SecretStr

from app.config import settings

try:  # package import (services.second_brain)
    from .crypto import (
        UnlockedVault,
        VaultError,
        VaultIntegrityError,
        VaultLockedError,
        blind_index,
        decrypt_payload,
        derive_kek_from_passphrase,
        derive_server_kek,
        encrypt_payload,
        generate_dek,
        unwrap_dek,
        wrap_dek,
    )
    from .ebbinghaus import score_memory_candidate
except ImportError:  # standalone / test context
    from crypto import (  # type: ignore
        UnlockedVault,
        VaultError,
        VaultIntegrityError,
        VaultLockedError,
        blind_index,
        decrypt_payload,
        derive_kek_from_passphrase,
        derive_server_kek,
        encrypt_payload,
        generate_dek,
        unwrap_dek,
        wrap_dek,
    )
    from ebbinghaus import score_memory_candidate  # type: ignore

logger = logging.getLogger("second_brain")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_MODE_A = "server_wrapped"
_MODE_B = "session_unlock"

_MAX_CONTEXT_ITEMS = 8  # cap personal context injected into prompts
_MAX_TEXT_LEN = 8_000  # per-artifact plaintext cap (chars)
_DEFAULT_WRAP_MODE = _MODE_A
# Export paging: rows per DB fetch, and a hard cap so a runaway table can't loop forever.
_EXPORT_PAGE_SIZE = 500
_EXPORT_ROW_CAP = 10000


def _aad(user_id: str, kind: str, item_id: str) -> bytes:
    return f"{user_id}:{kind}:{item_id}".encode()


def _epoch_seconds(value: Any) -> float:
    """Normalize Postgres timestamptz strings and legacy numeric timestamps."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0.0
        try:
            return float(raw)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return parsed.timestamp()
            except (TypeError, ValueError, OverflowError):
                logger.warning("Invalid Second Brain timestamp encountered; using epoch zero")
    return 0.0


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


@dataclass
class BrainItem:
    id: str
    user_id: str
    kind: str  # reflection | entity | journal | preference | relationship
    text: str
    confidence: float
    created_at: float
    access_count: int = 0
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    is_superseded: bool = False
    superseded_by: Optional[str] = None
    decay: float = 1.0


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class SecondBrainService:
    def __init__(
        self,
        supabase_client=None,
        embedding_service=None,
        llm_service=None,
        qdrant_client=None,
    ) -> None:
        self._db = supabase_client
        self._embed = embedding_service
        self._llm = llm_service
        self._qdrant = qdrant_client  # a vault_index.VaultIndex, or None
        self._server_kek: Optional[bytes] = None
        kek_val = getattr(settings, "brain_kek", None)
        if isinstance(kek_val, SecretStr):
            kek_val = kek_val.get_secret_value()
        if not kek_val:
            kek_val = os.environ.get("BRAIN_KEK")
        if kek_val:
            self._server_kek = derive_server_kek(str(kek_val))

    # ------------------------------------------------------------------
    # Key management
    # ------------------------------------------------------------------

    async def provision_vault(self, user_id: str) -> dict:
        """Idempotently create the user's vault key row (Mode A default)."""
        existing = await self._get_key_row(user_id)
        if existing:
            return {"user_id": user_id, "wrap_mode": existing["wrap_mode"], "created": False}
        if not self._server_kek:
            raise VaultError("BRAIN_KEK not configured; cannot provision Mode-A vault")
        dek = generate_dek()
        row = {
            "user_id": user_id,
            "wrapped_dek": wrap_dek(dek, self._server_kek),
            "wrap_mode": _MODE_A,
            "kdf": None,
            "version": 1,
        }
        try:
            await asyncio.to_thread(self._db.table("user_brain_keys").upsert(row).execute)
        except Exception:
            existing = await self._get_key_row(user_id)
            if existing:
                return {"user_id": user_id, "wrap_mode": existing["wrap_mode"], "created": False}
            raise
        self._audit(user_id, "vault_provisioned", {"wrap_mode": _MODE_A})
        return {"user_id": user_id, "wrap_mode": _MODE_A, "created": True}

    async def enable_session_unlock(self, user_id: str, passphrase: str) -> dict:
        """Upgrade a vault to Mode B (owner-blind).

        Re-wraps the existing DEK (or a new one) under an Argon2id KEK derived
        from the user's passphrase. After this call the server can no longer
        decrypt the brain on its own.
        """
        dek = (
            await self._load_dek_mode_a(user_id)
            if await self._get_key_row(user_id)
            else generate_dek()
        )
        salt = os.urandom(16)
        kdf = {"algo": "argon2id", "salt": salt.hex(), "time": 3, "mem_kib": 65536, "par": 2}
        kek = self._mode_b_kek(passphrase, kdf)
        row = {
            "user_id": user_id,
            "wrapped_dek": wrap_dek(dek, kek),
            "wrap_mode": _MODE_B,
            "kdf": kdf,
            "version": 2,
        }
        await asyncio.to_thread(self._db.table("user_brain_keys").upsert(row).execute)
        self._audit(user_id, "vault_upgraded_session_unlock", {})
        return {"user_id": user_id, "wrap_mode": _MODE_B}

    async def unlock(self, user_id: str, *, passphrase: Optional[str] = None) -> UnlockedVault:
        """Return a request-scoped unlocked vault for this user.

        Mode A: unwraps with the server KEK (passphrase ignored).
        Mode B: requires the passphrase; wrong passphrase → VaultLockedError.
        """
        key_row = await self._get_key_row(user_id)
        if not key_row:
            if not passphrase:
                await self.provision_vault(user_id)
                key_row = await self._get_key_row(user_id)
            else:
                raise VaultLockedError("Vault not provisioned")

        if key_row["wrap_mode"] == _MODE_A:
            if not self._server_kek:
                raise VaultLockedError("Server KEK unavailable")
            dek = unwrap_dek(key_row["wrapped_dek"], self._server_kek)
        else:
            if not passphrase:
                raise VaultLockedError("Passphrase required for session-unlock vault")
            try:
                kek = self._mode_b_kek(passphrase, key_row["kdf"])
                dek = unwrap_dek(key_row["wrapped_dek"], kek)
            except VaultIntegrityError as exc:
                self._audit(user_id, "vault_unlock_failed", {})
                raise VaultLockedError("Wrong passphrase") from exc

        self._audit(user_id, "vault_unlocked", {"wrap_mode": key_row["wrap_mode"]})
        return UnlockedVault.from_dek(dek)

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------

    async def add_item(
        self,
        user_id: str,
        kind: str,
        text: str,
        *,
        vault: UnlockedVault,
        confidence: float = 0.8,
        embed: bool = True,
        valid_from: Optional[str] = None,
        valid_to: Optional[str] = None,
        is_superseded: bool = False,
        superseded_by: Optional[str] = None,
        decay: float = 1.0,
    ) -> str:
        """Encrypt + store one artifact; index its embedding in the shared
        vault collection (user_id-filtered). Returns the item id."""
        text = text.strip()[:_MAX_TEXT_LEN]
        if not text:
            raise ValueError("empty text")
        item_id = uuid.uuid4().hex
        aad = _aad(user_id, kind, item_id)
        blob = encrypt_payload(vault.dek, text.encode(), aad=aad)
        now_iso = datetime.now(UTC).isoformat()
        row = {
            "id": item_id,
            "user_id": user_id,
            "kind": kind,
            "ciphertext": blob,
            "blind": blind_index(vault.dek, text[:64]),
            "confidence": float(confidence),
            "created_at": now_iso,
            "updated_at": now_iso,
            "access_count": 0,
            "decay": float(decay if not is_superseded else 0.05),
        }
        # Bi-temporal columns are not in any supabase/migrations file yet, so
        # PostgREST rejects an insert naming them. Send them only when a caller
        # actually sets one; the default write matches the live schema.
        bitemporal = {
            "valid_from": valid_from,
            "valid_to": valid_to,
            "is_superseded": True if is_superseded else None,
            "superseded_by": superseded_by,
        }
        row.update({k: v for k, v in bitemporal.items() if v is not None})
        await asyncio.to_thread(self._db.table("user_brain_nodes").insert(row).execute)
        if embed and self._embed and self._qdrant:
            await self._index_embedding(user_id, item_id, kind, text)
        return item_id

    async def invalidate_and_supersede(
        self,
        user_id: str,
        old_item_id: str,
        new_item_id: str,
        *,
        vault: UnlockedVault,
        relation: str = "SUPERSEDED_BY",
    ) -> str:
        """Bi-temporally invalidate an older fact when a newer evolution occurs.

        Graphiti (Zep) / HippoRAG bi-temporal pattern:
        When a user's emotional state or situation evolves (e.g. from 'intense grief'
        to 'deep peace during Soul Sync'):
        1. The old fact is NEVER deleted (preserves historical provenance).
        2. valid_to is stamped with now(), is_superseded is set to True,
           decay is reduced to 0.05, and superseded_by points to new_item_id.
        3. A bi-temporal edge (old_item)-[:SUPERSEDED_BY]->(new_item) is created.
        """
        if old_item_id == new_item_id:
            raise ValueError("an item cannot supersede itself")
        # superseded_by is an FK on id alone, so the database would happily
        # accept another user's node id here. Both ends must be this user's.
        owned = {
            r["id"]
            for r in await self._fetch_nodes(
                user_id, ids=[old_item_id, new_item_id], limit=2, active_only=False
            )
        }
        missing = {old_item_id, new_item_id} - owned
        if missing:
            raise KeyError(f"item(s) not found for this user: {sorted(missing)}")
        now_iso = datetime.now(UTC).isoformat()
        update_data = {
            "valid_to": now_iso,
            "is_superseded": True,
            "superseded_by": new_item_id,
            "decay": 0.05,
            "updated_at": now_iso,
        }
        await asyncio.to_thread(
            self._db.table("user_brain_nodes")
            .update(update_data)
            .eq("user_id", user_id)
            .eq("id", old_item_id)
            .execute
        )
        edge_id = await self.add_edge(
            user_id,
            old_item_id,
            new_item_id,
            relation=relation,
            vault=vault,
            weight=0.05,
        )
        return edge_id

    async def add_edge(
        self,
        user_id: str,
        src_id: str,
        dst_id: str,
        relation: str,
        *,
        vault: UnlockedVault,
        weight: float = 1.0,
    ) -> str:
        """Store an encrypted relationship between two of the user's nodes."""
        # The edge table is user-scoped, but its src/dst columns are plain IDs.
        # Validate both endpoints here as well as in the bi-temporal helper so
        # any future caller cannot create a cross-user relationship by guessing
        # another user's node ID.
        owned = {
            r["id"]
            for r in await self._fetch_nodes(
                user_id, ids=[src_id, dst_id], limit=2, active_only=False
            )
        }
        missing = {src_id, dst_id} - owned
        if missing:
            raise KeyError(f"item(s) not found for this user: {sorted(missing)}")
        edge_id = uuid.uuid4().hex
        blob = encrypt_payload(vault.dek, relation.encode(), aad=_aad(user_id, "edge", edge_id))
        row = {
            "id": edge_id,
            "user_id": user_id,
            "src": src_id,
            "dst": dst_id,
            "rel_cipher": blob,
            "weight": float(weight),
        }
        await asyncio.to_thread(self._db.table("user_brain_edges").insert(row).execute)
        return edge_id

    # ------------------------------------------------------------------
    # Extraction (async, called post-response from the chat pipeline)
    # ------------------------------------------------------------------

    async def extract_and_write(
        self, user_id: str, message: str, response: str, *, vault: UnlockedVault
    ) -> int:
        """LLM-driven extraction of durable personal knowledge from one turn.

        Writes only items that clear a confidence bar. Returns count written.
        Runs inside the post-response hook — must never raise into the user
        path; failures are logged and swallowed by the caller.
        """
        if not self._llm:
            return 0
        system_prompt = (
            "You maintain a private, per-user personal knowledge graph for a spiritual "
            "guidance app. From a single conversation turn, extract ONLY durable, "
            "user-specific facts worth remembering long-term: life situations, goals, "
            "struggles, relationships, practices they follow, preferences, milestones. "
            "Do NOT store generic spiritual teachings, do NOT store ephemeral small talk, "
            "do NOT store anything the user would reasonably expect to be forgotten.\n\n"
            'Return strict JSON: {"items":[{"kind":"reflection|entity|preference|relationship|journal",'
            '"text":"<one sentence, third person>", "confidence":0.0-1.0}]}\n'
            'At most 5 items. If nothing is durable, return {"items":[]}. '
            "Return ONLY the JSON object, nothing else."
        )
        user_prompt = f"USER MESSAGE:\n{message[:2000]}\n\nASSISTANT RESPONSE:\n{response[:2000]}"
        try:
            # ponytail: this repo's LLMProvider contract is generate(system_prompt,
            # user_prompt, **kwargs) (services/llm/base.py) — not the pack's .complete().
            raw = await self._llm.generate(
                system_prompt, user_prompt, temperature=0.1, max_tokens=600
            )
            items = json.loads(_strip_code_fence(raw)).get("items", [])
        except Exception as exc:  # never break the chat path
            logger.warning("second-brain extraction failed: %s", exc)
            return 0

        written = 0
        for it in items[:5]:
            try:
                if float(it.get("confidence", 0)) < 0.6:
                    continue
                kind = str(it.get("kind", "reflection"))
                if kind not in {"reflection", "entity", "preference", "relationship", "journal"}:
                    kind = "reflection"
                await self.add_item(
                    user_id, kind, str(it["text"]), vault=vault, confidence=float(it["confidence"])
                )
                written += 1
            except Exception as exc:
                logger.warning("second-brain write skipped: %s", exc)
        return written

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    async def personal_context(
        self,
        user_id: str,
        query: str,
        *,
        vault: UnlockedVault,
        limit: int = _MAX_CONTEXT_ITEMS,
        include_superseded: bool = False,
    ) -> list[BrainItem]:
        """Semantic recall over the user's OWN brain. Returns decrypted items,
        most relevant first. This is the only read that feeds generation.

        Bi-temporal filtering:
        By default (`include_superseded=False`), invalid/superseded facts or facts
        with `valid_to <= now()` are excluded from LLM generation context.
        When included, their ranking is decayed by their bi-temporal `decay` factor (0.05).
        """
        candidate_ids: list[str] = []
        candidate_scores: dict[str, float] = {}
        if self._embed and self._qdrant and query.strip():
            candidate_ids = await self._search_embedding(user_id, query, limit=limit * 2)
            for rank, cid in enumerate(candidate_ids):
                candidate_scores[cid] = 1.0 / (rank + 1)
        # Filter superseded rows in the query, not after the LIMIT, or a run of
        # recent superseded facts crowds the active ones out of the window.
        rows = await self._fetch_nodes(
            user_id,
            ids=candidate_ids or None,
            limit=limit * 2,
            active_only=not include_superseded,
        )
        items: list[BrainItem] = []
        now = time.time()
        for r in rows:
            is_superseded = bool(r.get("is_superseded", False))
            valid_to = r.get("valid_to")
            if not include_superseded:
                # Parse, don't string-compare: timestamptz comes back with
                # varying fractional precision and offsets. Unparseable reads
                # as epoch 0, i.e. expired -- fail closed.
                if is_superseded or (valid_to and _epoch_seconds(valid_to) <= now):
                    continue
            try:
                text = decrypt_payload(
                    vault.dek, r["ciphertext"], aad=_aad(user_id, r["kind"], r["id"])
                ).decode()
            except VaultIntegrityError:
                continue
            items.append(
                BrainItem(
                    id=r["id"],
                    user_id=user_id,
                    kind=r["kind"],
                    text=text,
                    confidence=float(r.get("confidence", 0.8)),
                    created_at=_epoch_seconds(r.get("created_at") or r.get("updated_at") or 0),
                    access_count=int(r.get("access_count", 0)),
                    valid_from=r.get("valid_from"),
                    valid_to=valid_to,
                    is_superseded=is_superseded,
                    superseded_by=r.get("superseded_by"),
                    decay=float(r.get("decay", 0.05 if is_superseded else 1.0)),
                )
            )
        items.sort(
            key=lambda x: (
                score_memory_candidate(
                    similarity=candidate_scores.get(x.id, 1.0 if not candidate_scores else 0.0),
                    created_at_epoch=x.created_at,
                    access_count=x.access_count,
                    is_superseded=x.is_superseded,
                    decay_factor=x.decay,
                ),
                x.confidence * x.decay,
                x.created_at,
            ),
            reverse=True,
        )
        chosen = items[:limit]
        if chosen:
            await self._touch([i.id for i in chosen])
        return chosen

    async def list_items(
        self,
        user_id: str,
        *,
        vault: UnlockedVault,
        kind: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[BrainItem]:
        """Owner-facing listing (the 'My Second Brain' screen)."""
        q = self._db.table("user_brain_nodes").select("*").eq("user_id", user_id)
        if kind:
            q = q.eq("kind", kind)
        q = q.order("created_at", desc=True).range(offset, offset + limit - 1)
        rows = (await asyncio.to_thread(q.execute)).data or []
        out = []
        for r in rows:
            try:
                text = decrypt_payload(
                    vault.dek, r["ciphertext"], aad=_aad(user_id, r["kind"], r["id"])
                ).decode()
                out.append(
                    BrainItem(
                        id=r["id"],
                        user_id=user_id,
                        kind=r["kind"],
                        text=text,
                        confidence=float(r.get("confidence", 0.8)),
                        created_at=_epoch_seconds(r.get("created_at", 0)),
                        access_count=int(r.get("access_count", 0)),
                        valid_from=r.get("valid_from"),
                        valid_to=r.get("valid_to"),
                        is_superseded=bool(r.get("is_superseded", False)),
                        superseded_by=r.get("superseded_by"),
                        decay=float(r.get("decay", 1.0)),
                    )
                )
            except VaultIntegrityError:
                continue
        return out

    # ------------------------------------------------------------------
    # Erasure & export
    # ------------------------------------------------------------------

    async def forget_item(self, user_id: str, item_id: str) -> bool:
        """Delete one item + its vector. User-scoped; idempotent.

        Vector deletion runs BEFORE the Postgres row deletes: if it fails,
        the exception aborts the flow and the plaintext row survives
        (retry-safe). Residual window: a DB-delete failure after a successful
        vector delete leaves the row without its embedding — safe to retry.
        """
        await self._delete_embedding(user_id, item_id)
        await asyncio.to_thread(
            self._db.table("user_brain_nodes")
            .delete()
            .eq("user_id", user_id)
            .eq("id", item_id)
            .execute
        )
        await asyncio.to_thread(
            self._db.table("user_brain_edges")
            .delete()
            .eq("user_id", user_id)
            .or_(f"src.eq.{item_id},dst.eq.{item_id}")
            .execute
        )
        self._audit(user_id, "item_forgotten", {"item_id": item_id})
        return True

    async def crypto_shred(self, user_id: str) -> dict:
        """Irreversible full erasure: delete this user's vectors from the
        shared vault collection, then all rows and the wrapped DEK. Even
        with backups of the ciphertext, nothing can ever be decrypted again.

        Vector wipe runs BEFORE the row/DEK deletes: a vector failure aborts
        the wipe before any plaintext-carrying state is destroyed (fail
        closed — otherwise the vectors would survive and remain semantically
        retrievable, a GDPR right-to-forget failure). Residual window: a
        DB-delete failure after a successful wipe leaves the rows without
        their vectors — safe to retry.
        """
        await self._drop_collection(user_id)  # early-returns if no vault index configured
        await asyncio.to_thread(
            self._db.table("user_brain_nodes").delete().eq("user_id", user_id).execute
        )
        await asyncio.to_thread(
            self._db.table("user_brain_edges").delete().eq("user_id", user_id).execute
        )
        await asyncio.to_thread(
            self._db.table("user_brain_keys").delete().eq("user_id", user_id).execute
        )
        self._audit(user_id, "vault_crypto_shredded", {})
        return {"user_id": user_id, "shredded": True}

    async def export(self, user_id: str, *, vault: UnlockedVault) -> dict:
        """GDPR/DSAR export — only ever callable with the owner's unlocked
        vault in hand (i.e., from the owner's own authenticated session)."""
        page_size, row_cap = _EXPORT_PAGE_SIZE, _EXPORT_ROW_CAP

        async def read_rows(table: str) -> tuple[list[dict], Optional[int], Optional[bool]]:
            def count() -> Optional[int]:
                result = (
                    self._db.table(table)
                    .select("id", count="exact")
                    .eq("user_id", user_id)
                    .limit(1)
                    .execute()
                )
                n = getattr(result, "count", None)
                return n if type(n) is int and n >= 0 else None

            before = await asyncio.to_thread(count)
            rows: list[dict] = []
            cursor = None
            while len(rows) < row_cap:
                q = self._db.table(table).select("*").eq("user_id", user_id)
                if cursor is not None:
                    q = q.gt("id", cursor)
                result = await asyncio.to_thread(
                    q.order("id").limit(min(page_size, row_cap - len(rows))).execute
                )
                page = result.data
                if not isinstance(page, list):
                    raise RuntimeError("Vault export returned invalid rows")
                if not page:
                    break
                for row in page:
                    ident = row.get("id") if isinstance(row, dict) else None
                    if (
                        not isinstance(ident, str)
                        or not ident
                        or (cursor is not None and ident <= cursor)
                    ):
                        raise RuntimeError("Vault export returned invalid row ordering")
                    cursor = ident
                rows.extend(page)
            after = await asyncio.to_thread(count)
            complete = None if before is None or after is None else before == after == len(rows)
            return rows, after, complete

        nodes_raw, node_count, nodes_complete = await read_rows("user_brain_nodes")
        edges_raw, edge_count, edges_complete = await read_rows("user_brain_edges")
        all_items = []
        corrupt_nodes = 0
        for r in nodes_raw:
            try:
                text = decrypt_payload(
                    vault.dek, r["ciphertext"], aad=_aad(user_id, r["kind"], r["id"])
                ).decode()
                all_items.append(
                    BrainItem(
                        id=r["id"],
                        user_id=user_id,
                        kind=r["kind"],
                        text=text,
                        confidence=float(r.get("confidence", 0.8)),
                        created_at=_epoch_seconds(r.get("created_at", 0)),
                        access_count=int(r.get("access_count", 0)),
                        valid_from=r.get("valid_from"),
                        valid_to=r.get("valid_to"),
                        is_superseded=bool(r.get("is_superseded", False)),
                        superseded_by=r.get("superseded_by"),
                        decay=float(r.get("decay", 1.0)),
                    )
                )
            except (VaultIntegrityError, UnicodeDecodeError):
                corrupt_nodes += 1
        edges = []
        corrupt_edges = 0
        for e in edges_raw:
            try:
                rel = decrypt_payload(
                    vault.dek, e["rel_cipher"], aad=_aad(user_id, "edge", e["id"])
                ).decode()
                edges.append(
                    {
                        "src": e["src"],
                        "dst": e["dst"],
                        "relation": rel,
                        "weight": e.get("weight", 1.0),
                    }
                )
            except (VaultIntegrityError, UnicodeDecodeError):
                corrupt_edges += 1
        self._audit(user_id, "vault_exported", {"items": len(all_items)})
        # Fail closed: complete only if both sections were fully paged (counts
        # matched before/after, so the row cap was not hit) and nothing failed
        # decryption. Counts only — never ciphertext/plaintext of corrupt rows.
        export_complete = (
            nodes_complete is True
            and edges_complete is True
            and corrupt_nodes == 0
            and corrupt_edges == 0
        )
        return {
            "user_id": user_id,
            "exported_at": time.time(),
            "format": "mukthi-brain-export/v1",
            # No DB snapshot is taken, so consistency stays unproven even when
            # the counts reconcile (a concurrent insert+delete could mask).
            "snapshot_consistent": False,
            "export_complete": export_complete,
            "integrity": {"items_corrupt": corrupt_nodes, "edges_corrupt": corrupt_edges},
            "section_completeness": {
                "nodes": {
                    "rows_read": len(nodes_raw),
                    "total_count": node_count,
                    "counts_match": nodes_complete,
                    "integrity_failures": corrupt_nodes,
                },
                "edges": {
                    "rows_read": len(edges_raw),
                    "total_count": edge_count,
                    "counts_match": edges_complete,
                    "integrity_failures": corrupt_edges,
                },
            },
            "items": [vars(i) for i in all_items],
            "edges": edges,
        }

    # ------------------------------------------------------------------
    # Internals: storage / vectors / audit
    # ------------------------------------------------------------------

    async def check_kek_against_stored_keys(self, limit: int = 50) -> tuple[int, int]:
        """Return (checked, failed): how many stored Mode-A wrapped DEKs the server KEK cannot unwrap.

        A BRAIN_KEK that differs from the one that wrapped existing rows makes every vault call
        fail with VaultIntegrityError (a 500). Startup uses this so that mismatch is loud at
        deploy time instead of discovered by a user. Never raises on a bad row.
        """
        if not self._db or not self._server_kek:
            return 0, 0
        res = await asyncio.to_thread(
            self._db.table("user_brain_keys")
            .select("user_id,wrapped_dek,wrap_mode")
            .eq("wrap_mode", _MODE_A)
            .limit(limit)
            .execute
        )
        rows = res.data or []
        failed = 0
        for row in rows:
            try:
                unwrap_dek(row["wrapped_dek"], self._server_kek)
            except VaultIntegrityError:
                failed += 1
        return len(rows), failed

    async def _get_key_row(self, user_id: str) -> Optional[dict]:
        res = await asyncio.to_thread(
            self._db.table("user_brain_keys").select("*").eq("user_id", user_id).execute
        )
        return (res.data or [None])[0]

    async def _load_dek_mode_a(self, user_id: str) -> bytes:
        row = await self._get_key_row(user_id)
        if not row or not self._server_kek:
            raise VaultLockedError("vault missing")
        return unwrap_dek(row["wrapped_dek"], self._server_kek)

    @staticmethod
    def _mode_b_kek(passphrase: str, kdf: dict) -> bytes:
        return derive_kek_from_passphrase(
            passphrase,
            bytes.fromhex(kdf["salt"]),
            time_cost=kdf.get("time", 3),
            memory_kib=kdf.get("mem_kib", 65536),
            parallelism=kdf.get("par", 2),
        )

    async def _fetch_nodes(
        self, user_id: str, *, ids: Optional[list[str]], limit: int, active_only: bool = False
    ) -> list[dict]:
        q = self._db.table("user_brain_nodes").select("*").eq("user_id", user_id)
        if ids:
            q = q.in_("id", ids)
        if active_only:
            q = q.eq("is_superseded", False)
        q = q.order("created_at", desc=True).limit(limit)
        return (await asyncio.to_thread(q.execute)).data or []

    async def _touch(self, ids: list[str]) -> None:
        # bump access_count + slight decay refresh; fire-and-forget
        for i in ids:
            try:
                await asyncio.to_thread(self._db.rpc("brain_touch", {"p_id": i}).execute)
            except Exception as _e:
                logger.debug("[second brain] suppressed non-critical error: %s", _e)

    # ---- vectors (shared vault collection, user_id-filtered — see vault_index.py) ----

    async def _index_embedding(self, user_id: str, item_id: str, kind: str, text: str) -> None:
        try:
            vec = await self._embed.encode_single_async(text)
            await self._qdrant.upsert(user_id, item_id, vec, kind)
        except Exception as exc:
            logger.warning("second-brain vector index failed: %s", exc)

    async def _search_embedding(self, user_id: str, query: str, *, limit: int) -> list[str]:
        try:
            vec = await self._embed.encode_single_async(query)
            return await self._qdrant.search(user_id, vec, limit=limit)
        except Exception:
            return []

    async def _delete_embedding(self, user_id: str, item_id: str) -> None:
        if not self._qdrant:
            return
        try:
            await self._qdrant.delete_item(user_id, item_id)
        except Exception as _e:
            # Re-raise: callers (forget_item, crypto_shred) must not report
            # success unless Qdrant confirms the vector is gone.
            logger.warning(
                "second-brain vector delete failed (user=%s item=%s): %s", user_id, item_id, _e
            )
            raise

    async def _drop_collection(self, user_id: str) -> None:
        """Despite the name (kept for parity with the erasure call site),
        this deletes the user's points from the shared collection — there is
        no more a per-user collection to drop. See vault_index.VaultIndex.delete_all."""
        if not self._qdrant:
            # An unavailable index is not proof that no vectors exist. Account
            # erasure must stay incomplete until the owned vector set is verifiable.
            raise RuntimeError("Second Brain vector index unavailable; refusing to confirm erasure")
        try:
            await self._qdrant.delete_all(user_id)
        except Exception as _e:
            # Re-raise: callers (crypto_shred) must not report success unless
            # Qdrant confirms all user vectors are gone (GDPR right-to-erasure).
            logger.warning("second-brain vector drop-all failed (user=%s): %s", user_id, _e)
            raise

    def _audit(self, user_id: str, event: str, meta: dict) -> None:
        """Security audit trail — who unlocked/exported/shredded, never WHAT.
        Ship to your tamper-evident log sink. Never log plaintext or keys."""
        logger.info("brain_audit event=%s user=%s meta=%s", event, user_id, json.dumps(meta))


def _strip_code_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1]
        if t.startswith("json"):
            t = t[4:]
    return t.strip()


if __name__ == "__main__":
    # Self-check: module imports cleanly, service constructs with no deps
    # (Mode-A provisioning requires BRAIN_KEK; that path is exercised in
    # backend/tests/test_second_brain.py, not here).
    assert callable(SecondBrainService)
    assert BrainItem(
        id="x", user_id="u", kind="reflection", text="t", confidence=0.9, created_at=0.0
    )
    print("second_brain_service self-check: OK")
