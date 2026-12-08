"""Durable governance ledger on a private disposable PostgreSQL/PostgREST (decision 2026-12-08).

Proves, as the real service role over PostgREST: the alias ledger and the takedown receipt append
and read back through ``services.governance_ledger``; the table is append-only (UPDATE and DELETE
are denied, so history cannot be rewritten to unlock a rollback); a fresh alias manager (as after
a Railway redeploy wipes disk) still sees the bound predecessor.
"""

from __future__ import annotations

import os

import pytest
from postgrest import APIError, SyncPostgrestClient

from services import governance_ledger

pytestmark = pytest.mark.skipif(
    os.environ.get("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
_URL = os.getenv("PDF_SOURCE_REST_URL", "http://editorial-integration-rest:3000")


def test_append_readback_and_append_only_as_service_role():
    with SyncPostgrestClient(_URL) as db:
        row = governance_ledger.append(
            db, "corpus_takedown", "vid-ledger", {"source_identity": "vid-ledger", "ok": True}
        )
        assert row["payload"] == {"source_identity": "vid-ledger", "ok": True}
        assert [
            r["id"] for r in governance_ledger.entries(db, "corpus_takedown", "vid-ledger")
        ] == [row["id"]]
        with pytest.raises(APIError):
            db.table("governance_audit_ledger").update({"subject": "x"}).eq(
                "id", row["id"]
            ).execute()
        with pytest.raises(APIError):
            db.table("governance_audit_ledger").delete().eq("id", row["id"]).execute()
        with pytest.raises(APIError):  # CHECK: unknown kind
            db.table("governance_audit_ledger").insert(
                {"kind": "other", "subject": "s", "payload": {}}
            ).execute()
        assert governance_ledger.entries(db, "corpus_takedown", "vid-ledger")[0]["subject"] == (
            "vid-ledger"
        )


def test_alias_ledger_survives_a_fresh_manager():
    from unittest.mock import MagicMock

    from qdrant_client.http import models

    from services.qdrant_aliases import QdrantAliasManager

    qdrant = MagicMock()
    state = {"target": "fpl_v1"}

    def aliases():
        return models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="fpl", collection_name=state["target"])]
        )

    def move(**_kw):
        state["target"] = "fpl_v2"
        return True

    qdrant.get_aliases.side_effect = aliases
    qdrant.update_collection_aliases.side_effect = move
    fp = {"collection": "c", "points": 1, "ids_sha256": "a" * 64, "points_sha256": "b" * 64}
    with SyncPostgrestClient(_URL) as db:
        mgr = QdrantAliasManager(client=qdrant, ledger_client=db)
        mgr._swap_alias_unchecked(
            "fpl",
            "fpl_v2",
            from_fingerprint={**fp, "collection": "fpl_v1"},
            to_fingerprint={**fp, "collection": "fpl_v2"},
        )
        fresh = QdrantAliasManager(client=qdrant, ledger_client=db)
        head = fresh._last_ledger_entry("fpl")
        assert (head["from"], head["to"]) == ("fpl_v1", "fpl_v2")
