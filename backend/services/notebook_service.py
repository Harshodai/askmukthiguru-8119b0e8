"""Notebook service — persistent study notebooks for saving QA turns.

CRUD for study_notebooks (metadata) and study_notebook_items (saved turns).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from app.config import settings  # noqa: F401

logger = logging.getLogger(__name__)

_TABLE = "study_notebooks"
_ITEMS = "study_notebook_items"


async def _fence_item(item: dict) -> dict:
    """Withdrawal fence at read time (row 26.1.7).

    Stored citations predate any takedown. If the shared guard says they are
    withdrawn, unverifiable, or it errors, keep the item but blank its quote
    text (answer + citations) and flag ``withdrawn`` -- fail closed.
    """
    citations = item.get("citations") or []
    if not citations:
        return item
    from services.chat_evidence import citations_current

    try:
        ok = await citations_current(list(citations), verbatim=False)
    except Exception:  # noqa: BLE001 - fail closed
        ok = False
    if ok:
        return item
    return {**item, "answer": "", "citations": [], "withdrawn": True}


class NotebookService:
    def __init__(self, supabase_client: Optional[Any] = None) -> None:
        self._client = supabase_client

    @property
    def available(self) -> bool:
        return self._client is not None

    async def create(self, user_id: str, title: str) -> dict | None:
        if not self.available:
            return None
        try:
            resp = (
                self._client.table(_TABLE)
                .insert(
                    {
                        "user_id": user_id,
                        "title": title,
                    }
                )
                .execute()
            )
            data = getattr(resp, "data", None) or []
            return data[0] if data else None
        except Exception as e:
            logger.warning("notebook.create failed: %s", e)
            return None

    async def list(self, user_id: str) -> list[dict]:
        if not self.available:
            return []
        try:
            resp = (
                self._client.table(_TABLE)
                .select("*")
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .execute()
            )
            return list(getattr(resp, "data", None) or [])
        except Exception as e:
            logger.warning("notebook.list failed: %s", e)
            return []

    async def delete(self, user_id: str, notebook_id: str) -> bool:
        if not self.available:
            return False
        try:
            # RLS ensures user only deletes own notebook; cascade deletes items
            self._client.table(_TABLE).delete().eq("id", notebook_id).eq(
                "user_id", user_id
            ).execute()
            return True
        except Exception as e:
            logger.warning("notebook.delete failed: %s", e)
            return False

    async def add_item(
        self,
        user_id: str,
        notebook_id: str,
        query: str,
        answer: str,
        citations: Optional[list[dict]] = None,
        source_episode_id: Optional[str] = None,
    ) -> dict | None:
        if not self.available:
            return None
        try:
            verify = (
                self._client.table(_TABLE)
                .select("id")
                .eq("id", notebook_id)
                .eq("user_id", user_id)
                .execute()
            )
            if not getattr(verify, "data", None):
                logger.warning(
                    "notebook.add_item: notebook %s not owned by %s", notebook_id, user_id
                )
                return None
            resp = (
                self._client.table(_ITEMS)
                .insert(
                    {
                        "notebook_id": notebook_id,
                        "query": query,
                        "answer": answer,
                        "citations": citations or [],
                        "source_episode_id": source_episode_id,
                    }
                )
                .execute()
            )
            data = getattr(resp, "data", None) or []
            return data[0] if data else None
        except Exception as e:
            logger.warning("notebook.add_item failed: %s", e)
            return None

    async def list_items(self, user_id: str, notebook_id: str, limit: int = 50) -> list[dict]:
        if not self.available:
            return []
        try:
            verify = (
                self._client.table(_TABLE)
                .select("id")
                .eq("id", notebook_id)
                .eq("user_id", user_id)
                .execute()
            )
            if not getattr(verify, "data", None):
                logger.warning(
                    "notebook.list_items: notebook %s not owned by %s", notebook_id, user_id
                )
                return []
            resp = (
                self._client.table(_ITEMS)
                .select("*")
                .eq("notebook_id", notebook_id)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            items = list(getattr(resp, "data", None) or [])
        except Exception as e:
            logger.warning("notebook.list_items failed: %s", e)
            return []
        return [await _fence_item(item) for item in items]

    async def update_item(
        self, user_id: str, notebook_id: str, item_id: str, answer: str
    ) -> dict | None:
        if not self.available:
            return None
        try:
            verify = (
                self._client.table(_TABLE)
                .select("id")
                .eq("id", notebook_id)
                .eq("user_id", user_id)
                .execute()
            )
            if not getattr(verify, "data", None):
                logger.warning(
                    "notebook.update_item: notebook %s not owned by %s", notebook_id, user_id
                )
                return None
            resp = (
                self._client.table(_ITEMS)
                .update({"answer": answer})
                .eq("id", item_id)
                .eq("notebook_id", notebook_id)
                .execute()
            )
            data = getattr(resp, "data", None) or []
            return data[0] if data else None
        except Exception as e:
            logger.warning("notebook.update_item failed: %s", e)
            return None


if __name__ == "__main__":  # ponytail: self-check
    import asyncio

    class _MockResp:
        def __init__(self, data):
            self.data = data

    class _MockTable:
        def __init__(self, *_):
            pass

        def insert(self, _):
            return self

        def select(self, *_):
            return self

        def eq(self, *_):
            return self

        def order(self, *_):
            return self

        def limit(self, *_):
            return self

        def delete(self):
            return self

        def execute(self):
            return _MockResp([{"id": "nb1"}])

    class _MockClient:
        def table(self, _):
            return _MockTable()

    async def _demo():
        svc = NotebookService(_MockClient())
        created = await svc.create("u1", "My Notebook")
        if created.get("id") != "nb1":
            raise RuntimeError(f"Expected id nb1, got {created.get('id')}")
        items = await svc.list("u1")
        if len(items) != 1:
            raise RuntimeError(f"Expected 1 item, got {len(items)}")
        added = await svc.add_item("u1", "nb1", "q", "a")
        if added.get("id") != "nb1":
            raise RuntimeError(f"Expected id nb1, got {added.get('id')}")
        deleted = await svc.delete("u1", "nb1")
        if not deleted:
            raise RuntimeError("Delete notebook failed")
        print("notebook_service OK")

    asyncio.run(_demo())
