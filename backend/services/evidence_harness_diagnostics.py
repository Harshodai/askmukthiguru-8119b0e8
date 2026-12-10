"""Say at boot whether the governed chat evidence harness can actually serve.

The governed harness is on the production chat path —
``rag/nodes/retrieval.py`` -> ``services/chat_evidence.py::retrieve_teaching_documents``
-> ``services/unified_evidence_harness.py`` — and that node returns the harness result
directly, so a harness with no store adapter does not fall through to the legacy generic
RAG retrieval. It abstains. With the shipped defaults:

- ``canonical_evidence_collection=""`` -> ``build_governed_evidence_harness`` constructs
  no ``QdrantEvidenceAdapter`` at all;
- ``canonical_evidence_okf_projection_enabled=False`` -> the OKF lane is never included;
- ``canonical_evidence_memgraph_projection_enabled=False`` -> no governed Memgraph
  projection is written (the chat reader is built from the live driver, not this flag);
- ``canonical_chat_local_enabled=False`` and ``multitenancy_guard_mode="log"`` -> the
  canonical registry is not mandatory, so an unreadable registry skips the legacy source
  fence instead of failing closed.

Nothing in the logs said any of that. This module reports it once, at startup.

Repo invariant X41: a guard that can refuse work must report its state at boot, in its own
units, and say whose limit it is. Configuration introspection only — no network I/O, no
database query, no behaviour change. A field that cannot be read is reported ``unknown``,
never a healthy-looking default.
"""

from __future__ import annotations

import logging
from typing import Any

#: Token for a field that could not be read. Deliberately not a boolean: an unreadable
#: setting is unknown, and an unknown must never render as "off" (which reads as healthy
#: in a dev stack) or as "on" (which claims evidence capacity the process may not have).
UNKNOWN = "unknown"
NONE = "none"

_ON = "on"
_OFF = "off"
_ACTIVE = "active"
_INACTIVE = "inactive"
_ENFORCING = "enforcing"
_LOGGING_ONLY = "logging_only"

#: The three triggers `services/chat_evidence._governed_posture()` uses, named here so a
#: non-governed posture can say whose configuration limit it is (the env names an operator
#: has to change) and so the inactive line and `_posture_trigger()` cannot drift apart.
_POSTURE_TRIGGERS: tuple[tuple[str, str], ...] = (
    ("canonical_evidence_collection", "CANONICAL_EVIDENCE_COLLECTION"),
    ("canonical_chat_local_enabled", "CANONICAL_CHAT_LOCAL_ENABLED"),
    ("multitenancy_guard_mode", "MULTITENANCY_GUARD_MODE=enforce"),
)


def _read(settings: Any, name: str) -> Any:
    """Read one settings attribute, or ``UNKNOWN`` when it cannot be read at all.

    A settings object that raises from ``__getattr__`` (a half-initialised config, a mock
    in a test) must leave this field unknown instead of taking the boot line down.
    """
    try:
        return getattr(settings, name, UNKNOWN)
    except Exception:  # noqa: BLE001 - a status line may never fail the boot
        return UNKNOWN


def _flag(settings: Any, name: str) -> str:
    """``on`` / ``off`` / ``unknown`` for a boolean setting (strict: non-bool is unknown)."""
    value = _read(settings, name)
    if isinstance(value, bool):
        return _ON if value else _OFF
    return UNKNOWN


def _collection() -> str:
    """The governed Qdrant collection name, ``none``, or ``unknown``.

    Resolved through the canonical resolver rather than by re-reading the setting: a
    diagnostics reader that derives the name differently from the retrieval path is how a
    report ends up describing a collection nobody queries (OPEN-ENG-19 made that name a
    single source of truth).
    """
    try:
        from services.evidence_adapters.qdrant_projection import governed_collection_name

        return governed_collection_name().strip() or NONE
    except Exception:  # noqa: BLE001 - a status line may never fail the boot
        return UNKNOWN


def _guard(settings: Any) -> tuple[str, str]:
    """``(mode, effect)``: the tenancy guard mode and whether it can actually refuse."""
    value = _read(settings, "multitenancy_guard_mode")
    mode = value.strip().lower() if isinstance(value, str) and value.strip() else UNKNOWN
    if mode == UNKNOWN:
        return mode, UNKNOWN
    # `services/chat_evidence.py` compares the mode to "enforce"; anything else only logs.
    return mode, _ENFORCING if mode == "enforce" else _LOGGING_ONLY


def _posture_trigger() -> str:
    """Which of the posture's own triggers is the reason it is active.

    Read from the module-global ``app.config.settings`` because that is the object
    ``_governed_posture()`` reads: naming a trigger from any other object could disagree
    with the verdict. Cosmetic only — it never changes the verdict.
    """
    from app.config import settings

    for name, env in _POSTURE_TRIGGERS:
        value = _read(settings, name)
        if name == "multitenancy_guard_mode":
            matched = isinstance(value, str) and value.strip().lower() == "enforce"
        elif name == "canonical_evidence_collection":
            matched = isinstance(value, str) and bool(value.strip())
        else:  # a boolean trigger: a non-bool is not True
            matched = value is True
        if matched:
            return env
    return "services/chat_evidence.py::_governed_posture"


def _governed_posture() -> tuple[str, str]:
    """``(verdict, trigger)`` from the path's own decision function.

    ``services.chat_evidence._governed_posture()`` is the code the serving path runs, so it
    is imported (lazily: it pulls the evidence-governance graph) instead of re-derived. When
    it cannot be consulted the verdict is ``unknown``, which is not the same as ``inactive``.
    """
    try:
        from services.chat_evidence import _governed_posture as posture

        active = posture()
    except Exception:  # noqa: BLE001 - a status line may never fail the boot
        return UNKNOWN, UNKNOWN
    if not isinstance(active, bool):
        return UNKNOWN, UNKNOWN
    if not active:
        return _INACTIVE, ""
    try:
        return _ACTIVE, _posture_trigger()
    except Exception:  # noqa: BLE001 - the verdict stands even when the trigger cannot be named
        return _ACTIVE, UNKNOWN


def _consequences(collection: str, memgraph: str, okf: str, guard_effect: str) -> list[str]:
    """What each reported state costs at retrieval time, in the reader's terms."""
    notes: list[str] = []
    if collection == NONE:
        notes.append(
            "qdrant=none: no Qdrant evidence adapter is constructed; retrieval depends on "
            "Memgraph/OKF only (CANONICAL_EVIDENCE_COLLECTION)"
        )
    elif collection == UNKNOWN:
        notes.append("qdrant=unknown: the governed collection name could not be read")
    if okf == _OFF:
        notes.append(
            "okf=off: the OKF lane is never included in the harness "
            "(CANONICAL_EVIDENCE_OKF_PROJECTION_ENABLED)"
        )
    elif okf == UNKNOWN:
        notes.append("okf=unknown: the OKF projection flag could not be read")
    if memgraph == _OFF:
        notes.append(
            "memgraph_projection=off: no governed Memgraph projection is written "
            "(CANONICAL_EVIDENCE_MEMGRAPH_PROJECTION_ENABLED; the chat harness's Memgraph "
            "reader is built from the live driver, not this flag)"
        )
    elif memgraph == UNKNOWN:
        notes.append("memgraph_projection=unknown: the projection flag could not be read")
    if guard_effect == _LOGGING_ONLY:
        notes.append(
            "tenancy_guard=logging_only: a tenant/corpus scope mismatch is recorded, not "
            "refused (MULTITENANCY_GUARD_MODE=enforce refuses)"
        )
    elif guard_effect == UNKNOWN:
        notes.append("tenancy_guard=unknown: the guard mode could not be read")
    return notes


def _posture_line(posture: str, trigger: str) -> str:
    """The derived line: is governed serving on, and whose configuration limit if not."""
    if posture == _ACTIVE:
        return (
            f"ACTIVE — the canonical registry is mandatory (trigger: {trigger}); "
            "an unreadable registry fails closed instead of serving unevaluated clips"
        )
    if posture == _INACTIVE:
        return (
            "INACTIVE — the canonical registry is not mandatory; this is this deployment's "
            "configuration limit, not a runtime outage: CANONICAL_EVIDENCE_COLLECTION is "
            "unset, CANONICAL_CHAT_LOCAL_ENABLED=false and MULTITENANCY_GUARD_MODE=log, so "
            "with no registry client the legacy source fence is skipped with a warning "
            "rather than failing closed"
        )
    return "unknown — the posture could not be read; do not read this boot as governed evidence"


def evidence_harness_state(settings: Any) -> dict[str, Any]:
    """Read-only snapshot of the harness posture. Never raises, performs no I/O."""
    collection = _collection()
    memgraph = _flag(settings, "canonical_evidence_memgraph_projection_enabled")
    okf = _flag(settings, "canonical_evidence_okf_projection_enabled")
    local_chat = _flag(settings, "canonical_chat_local_enabled")
    guard_mode, guard_effect = _guard(settings)
    posture, trigger = _governed_posture()
    return {
        "qdrant_collection": collection,
        "memgraph_projection": memgraph,
        "okf_projection": okf,
        "canonical_chat_local": local_chat,
        "multitenancy_guard_mode": guard_mode,
        "tenancy_guard": guard_effect,
        "governed_posture": posture,
        "posture_trigger": trigger or None,
        "consequences": _consequences(collection, memgraph, okf, guard_effect),
        "posture_note": _posture_line(posture, trigger or UNKNOWN),
    }


def log_evidence_harness_state(logger: logging.Logger, settings: Any) -> dict[str, Any]:
    """Log the governed-evidence posture once at startup and return it.

    Never raises: a status line must not be the reason a process does not boot. That is a
    wider catch than `app.runtime_budget`'s enumerated tuple on purpose — this reads only
    attribute access on an arbitrary settings object, and any failure is already the
    condition the ``unknown`` token describes.
    """
    try:
        state = evidence_harness_state(settings)
        degraded = (
            state["qdrant_collection"] in (NONE, UNKNOWN) or state["governed_posture"] != _ACTIVE
        )
        level = logging.WARNING if degraded else logging.INFO
        logger.info(
            "Evidence harness posture: qdrant_collection=%s memgraph_projection=%s "
            "okf_projection=%s canonical_chat_local=%s tenancy_guard=%s(%s)",
            state["qdrant_collection"],
            state["memgraph_projection"],
            state["okf_projection"],
            state["canonical_chat_local"],
            state["multitenancy_guard_mode"],
            state["tenancy_guard"],
        )
        logger.log(
            level,
            "Evidence harness consequence: %s",
            "; ".join(state["consequences"]) or "every configured store lane is available",
        )
        logger.log(
            logging.INFO if state["governed_posture"] == _ACTIVE else level,
            "Evidence harness governed posture: %s",
            state["posture_note"],
        )
        return state
    except Exception:  # noqa: BLE001 - reporting must not stop startup
        logger.debug("evidence harness state log failed", exc_info=True)
        return {}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from types import SimpleNamespace

    _demo = SimpleNamespace(
        canonical_evidence_memgraph_projection_enabled=False,
        canonical_evidence_okf_projection_enabled=False,
        canonical_chat_local_enabled=False,
        multitenancy_guard_mode="log",
    )
    print(dict(log_evidence_harness_state(logging.getLogger("demo"), _demo))["consequences"])
