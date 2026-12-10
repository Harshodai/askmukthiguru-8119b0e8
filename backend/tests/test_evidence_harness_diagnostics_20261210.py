"""Pins for the startup governed-evidence posture line (2026-12-10).

The governed chat evidence harness is on the production chat path and the retrieval node
returns its result directly, so with the shipped defaults
(`canonical_evidence_collection=""`, both projection flags off,
`canonical_chat_local_enabled=False`, `multitenancy_guard_mode="log"`) it constructs no
Qdrant adapter and nothing in the logs said so. `log_evidence_harness_state` reports it once
at boot, in its own units, and says whose limit a non-governed posture is (X41).

These are pure-function and source-level pins: no network, no Qdrant, no Supabase.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from services import evidence_harness_diagnostics as diagnostics

BACKEND = Path(__file__).resolve().parent.parent


class _RaisingSettings:
    """A settings object that raises on every read: a half-initialised config."""

    def __getattr__(self, name: str) -> object:
        raise RuntimeError(f"settings unavailable: {name}")


def _flags(**over: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "canonical_evidence_memgraph_projection_enabled": False,
        "canonical_evidence_okf_projection_enabled": False,
        "canonical_chat_local_enabled": False,
        "multitenancy_guard_mode": "log",
    }
    base.update(over)
    return SimpleNamespace(**base)


def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shipped posture, so the derived line does not depend on the developer's .env."""
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", False)
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "log")


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records]


def test_empty_collection_is_reported_as_none_with_its_consequence(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The default: no governed collection means no Qdrant adapter is constructed at all."""
    _defaults(monkeypatch)
    with caplog.at_level(logging.INFO, logger="harness-test"):
        state = diagnostics.log_evidence_harness_state(logging.getLogger("harness-test"), _flags())

    assert state["qdrant_collection"] == "none"
    text = "\n".join(_messages(caplog))
    assert "qdrant_collection=none" in text
    assert (
        "no Qdrant evidence adapter is constructed; retrieval depends on Memgraph/OKF only" in text
    )


def test_a_configured_collection_is_reported_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_live")
    assert diagnostics.evidence_harness_state(_flags())["qdrant_collection"] == (
        "governed_evidence_live"
    )


def test_projections_off_are_reported_off_and_say_what_that_costs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _defaults(monkeypatch)
    with caplog.at_level(logging.INFO, logger="harness-test"):
        state = diagnostics.log_evidence_harness_state(
            logging.getLogger("harness-test"),
            _flags(
                canonical_evidence_okf_projection_enabled=False,
                canonical_evidence_memgraph_projection_enabled=False,
            ),
        )

    assert state["okf_projection"] == "off"
    assert state["memgraph_projection"] == "off"
    text = "\n".join(_messages(caplog))
    assert "okf_projection=off" in text and "memgraph_projection=off" in text
    assert "the OKF lane is never included in the harness" in text


def test_projections_on_are_reported_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _defaults(monkeypatch)
    state = diagnostics.evidence_harness_state(
        _flags(
            canonical_evidence_okf_projection_enabled=True,
            canonical_evidence_memgraph_projection_enabled=True,
        )
    )
    assert state["okf_projection"] == "on" and state["memgraph_projection"] == "on"


def test_guard_mode_log_is_reported_as_not_enforcing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _defaults(monkeypatch)
    with caplog.at_level(logging.INFO, logger="harness-test"):
        state = diagnostics.log_evidence_harness_state(
            logging.getLogger("harness-test"), _flags(multitenancy_guard_mode="log")
        )

    assert state["multitenancy_guard_mode"] == "log"
    assert state["tenancy_guard"] == "logging_only"
    assert "tenancy_guard=log(logging_only)" in "\n".join(_messages(caplog))

    enforce = diagnostics.evidence_harness_state(_flags(multitenancy_guard_mode="enforce"))
    assert enforce["tenancy_guard"] == "enforcing"


def test_unreadable_settings_report_unknown_and_never_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Unknown is not healthy: a config read failure must not render as off/on/active."""

    def _boom(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("resolver unavailable")

    monkeypatch.setattr(
        "services.evidence_adapters.qdrant_projection.governed_collection_name", _boom
    )
    monkeypatch.setattr("services.chat_evidence._governed_posture", _boom)

    # Neither the pure read nor the logging wrapper may raise.
    state = diagnostics.evidence_harness_state(_RaisingSettings())
    with caplog.at_level(logging.INFO, logger="harness-test"):
        logged = diagnostics.log_evidence_harness_state(
            logging.getLogger("harness-test"), _RaisingSettings()
        )

    for value in (
        state["qdrant_collection"],
        state["memgraph_projection"],
        state["okf_projection"],
        state["canonical_chat_local"],
        state["multitenancy_guard_mode"],
        state["tenancy_guard"],
        state["governed_posture"],
    ):
        assert value == "unknown"
    assert state["governed_posture"] != "active"
    text = "\n".join(_messages(caplog))
    assert "qdrant_collection=unknown" in text
    assert "governed posture: unknown" in text
    assert logged["governed_posture"] == "unknown"


def test_inactive_posture_names_the_configuration_that_limits_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _defaults(monkeypatch)
    with caplog.at_level(logging.INFO, logger="harness-test"):
        state = diagnostics.log_evidence_harness_state(logging.getLogger("harness-test"), _flags())

    assert state["governed_posture"] == "inactive"
    text = "\n".join(_messages(caplog))
    # Whose limit it is, not a runtime fault: the three env names.
    assert "this deployment's configuration limit" in text
    assert "CANONICAL_EVIDENCE_COLLECTION" in text
    assert "CANONICAL_CHAT_LOCAL_ENABLED=false" in text
    assert "MULTITENANCY_GUARD_MODE=log" in text


def test_active_posture_comes_from_chat_evidence_and_names_its_trigger(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The verdict is the serving path's own function, so the two can never disagree."""
    from services.chat_evidence import _governed_posture

    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_live")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", False)
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "log")
    assert _governed_posture() is True  # the real trigger the report must mirror

    with caplog.at_level(logging.INFO, logger="harness-test"):
        state = diagnostics.log_evidence_harness_state(logging.getLogger("harness-test"), _flags())

    assert state["governed_posture"] == "active"
    assert state["posture_trigger"] == "CANONICAL_EVIDENCE_COLLECTION"
    assert "CANONICAL_EVIDENCE_COLLECTION" in "\n".join(_messages(caplog))


def test_the_logging_line_returns_state_in_every_case(monkeypatch: pytest.MonkeyPatch) -> None:
    _defaults(monkeypatch)
    cases = [
        _flags(),
        _flags(multitenancy_guard_mode="enforce"),
        _flags(canonical_evidence_okf_projection_enabled=True),
        _flags(canonical_chat_local_enabled=True),
        _RaisingSettings(),
    ]
    for case in cases:
        state = diagnostics.log_evidence_harness_state(logging.getLogger("harness-test"), case)
        assert isinstance(state, dict) and state, case


def test_startup_wires_the_harness_state_line() -> None:
    """Both directions: the line exists and a diagnostics failure cannot stop the boot."""
    main_src = (BACKEND / "app" / "main.py").read_text(encoding="utf-8")
    assert "log_evidence_harness_state(logger, settings)" in main_src
    call_at = main_src.index("log_evidence_harness_state(logger, settings)")
    window = main_src[max(0, call_at - 400) : call_at + 400]
    # The guard is narrowed to what the call can raise (import + settings reads); the
    # callee itself never raises, so ImportError/AttributeError is the whole failure surface.
    assert "try:" in window and "except (ImportError, AttributeError)" in window
    assert "Evidence harness state unavailable at boot" in window


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
