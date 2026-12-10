"""The editorial persistence switch selects the store and reports which mode it chose.

Why: `editorial_persistence_enabled` defaulted to off while the API built the Supabase store
unconditionally, so a database-less deployment looked like it persisted projects. Both halves are
pinned here: the switch decides the adapter, it defaults ON (Railway IaC does not set it, so an OFF
default would silently move production to memory), and ON with no client never degrades to
memory: the Supabase store refuses each operation (503), exactly as before the switch existed.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.api import editorial as editorial_api
from app.config import settings
from services.editorial.editorial_store import (
    EditorialStoreError,
    InMemoryEditorialStore,
    SupabaseEditorialStore,
)
from services.editorial.research_workspace import (
    InMemoryWorkspaceStore,
    SupabaseWorkspaceStore,
    WorkspaceStoreError,
)


@pytest.fixture(autouse=True)
def _reset_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    # The service is a module-global singleton; a leaked instance would hide the next case's store.
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)
    monkeypatch.setattr(settings, "editorial_persistence_enabled", False)


def _container(client: object | None = None) -> SimpleNamespace:
    return SimpleNamespace(telemetry_sink=SimpleNamespace(client=client))


def test_persistence_off_uses_in_memory_store(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="app.api.editorial"):
        service = editorial_api.get_editorial_service(
            _container(object())  # type: ignore[arg-type]
        )
    assert isinstance(service._store, InMemoryEditorialStore)
    assert "in-memory" in caplog.text
    # The consequence is reported, not just the mode: nothing survives a restart.
    assert "lost on restart" in caplog.text


def test_persistence_on_uses_supabase_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "editorial_persistence_enabled", True)
    client = SimpleNamespace()
    service = editorial_api.get_editorial_service(
        _container(client)  # type: ignore[arg-type]
    )
    assert isinstance(service._store, SupabaseEditorialStore)
    assert service._store._client is client


def test_persistence_on_without_client_refuses_to_degrade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "editorial_persistence_enabled", True)
    service = editorial_api.get_editorial_service(_container(None))  # type: ignore[arg-type]
    # Never memory: the Supabase store refuses each operation, which routes map to 503.
    assert isinstance(service._store, SupabaseEditorialStore)
    with pytest.raises(EditorialStoreError):
        service.list_projects()


def test_persistence_defaults_on() -> None:
    from app.config import Settings

    assert Settings.model_fields["editorial_persistence_enabled"].default is True


def test_workspace_store_follows_the_same_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    # One instance per process: a store created per request would empty every collection.
    first = editorial_api._workspace_store(_container(object()))  # type: ignore[arg-type]
    second = editorial_api._workspace_store(_container(object()))  # type: ignore[arg-type]
    assert isinstance(first, InMemoryWorkspaceStore) and first is second

    monkeypatch.setattr(settings, "editorial_persistence_enabled", True)
    client = SimpleNamespace()
    assert isinstance(
        editorial_api._workspace_store(_container(client)),  # type: ignore[arg-type]
        SupabaseWorkspaceStore,
    )
    no_client = editorial_api._workspace_store(_container(None))  # type: ignore[arg-type]
    assert isinstance(no_client, SupabaseWorkspaceStore)
    with pytest.raises(WorkspaceStoreError):
        no_client._table("research_collections")
