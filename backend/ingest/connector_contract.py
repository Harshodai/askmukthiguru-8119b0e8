"""One reachable connector contract for ingestion lanes (audit A4).

Lifecycle: discover, authorize, identity, acquire, metadata_version, hash, normalize,
segment, quality, register, project, failure.

A connector answers EVERY step via ``lifecycle_contract()`` with either the callable that
performs it or ``UNSUPPORTED(reason)``. Never None, never a silent skip: a missing step is
a decision someone must write down. ``assert_connector_contract`` enforces that; the
federated engine calls it when an adapter is registered (``register_adapter``), so the
contract is enforced at runtime, not only in tests.

Lanes bound by this contract: the federated adapters in ``ingest/federated_engine.py``
(youtube, pdf_doctrine, audio_archive, whatsapp_reflection, okf_staging).

LEGACY lanes NOT yet contract-bound (kept as-is, deliberately not rewritten here):
- ``ingest/pipeline.py`` ``IngestionPipeline`` (the main URL/playlist/raw-text/book lane),
- web fetch (SSRF-guarded, ``follow_redirects=False``),
- canonical document intake (the governed canonical-evidence workflow).
Their steps live inline in those modules; binding them is future work, and no readiness
claim may cite them as contract-compliant.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

LIFECYCLE_STEPS: tuple[str, ...] = (
    "discover",
    "authorize",
    "identity",
    "acquire",
    "metadata_version",
    "hash",
    "normalize",
    "segment",
    "quality",
    "register",
    "project",
    "failure",
)


@dataclass(frozen=True)
class Unsupported:
    """Explicit 'this connector does not perform this step', with the reason."""

    reason: str


def UNSUPPORTED(reason: str) -> Unsupported:  # noqa: N802 - sentinel-style constructor
    # Why: an empty reason is a silent skip wearing a costume.
    if not reason or not reason.strip():
        raise ValueError("UNSUPPORTED requires a non-empty reason")
    return Unsupported(reason)


@runtime_checkable
class ConnectorContract(Protocol):
    def lifecycle_contract(self) -> dict[str, Callable[..., Any] | Unsupported]: ...


def assert_connector_contract(connector: Any) -> None:
    """Raise unless the connector answers every lifecycle step explicitly."""
    fn = getattr(connector, "lifecycle_contract", None)
    if not callable(fn):
        raise TypeError(f"{type(connector).__name__} has no lifecycle_contract()")
    contract = fn()
    name = type(connector).__name__
    missing = [s for s in LIFECYCLE_STEPS if s not in contract]
    if missing:
        raise ValueError(f"{name} contract missing steps: {missing}")
    unknown = [s for s in contract if s not in LIFECYCLE_STEPS]
    if unknown:
        raise ValueError(f"{name} contract has unknown steps: {unknown}")
    for step in LIFECYCLE_STEPS:
        entry = contract[step]
        if isinstance(entry, Unsupported):
            if not entry.reason or not entry.reason.strip():
                raise ValueError(f"{name}.{step}: UNSUPPORTED without a reason")
        elif not callable(entry):
            raise ValueError(f"{name}.{step}: must be a callable or UNSUPPORTED, got {entry!r}")


if __name__ == "__main__":
    assert UNSUPPORTED("x") == Unsupported("x")
    print("connector_contract ok")
