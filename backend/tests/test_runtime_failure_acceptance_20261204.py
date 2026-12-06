"""Composed runtime failure checks for §26.3.8 and invariants X38/X39.

These tests execute the real input safety, distress, and circuit-breaker
stages in their production order. Provider and persistence boundaries stay
offline so the failure behavior is deterministic and cannot incur provider
costs or write telemetry outside the test guard.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.grounding import grounding_state_for
from app.pipeline.pipeline_coordinator import PipelineCoordinator
from app.pipeline.stages.context import PipelineContext
from app.pipeline.stages.distress_stage import DistressStage
from app.pipeline.stages.guardrail_stage import CircuitBreakerStage, InputGuardrailStage
from app.pipeline.stages.stage_runner import StageRunner


def _offline_context(message: str) -> PipelineContext:
    container = SimpleNamespace(
        guardrails=SimpleNamespace(
            check_input=AsyncMock(
                return_value={"blocked": False, "reason": None, "response": "", "redirect_to": None}
            )
        ),
        translation=None,
        serene_mind=None,
    )
    coordinator = PipelineCoordinator.__new__(PipelineCoordinator)
    coordinator._is_circuit_open = lambda: True
    ctx = PipelineContext(
        container=container,
        coordinator=coordinator,
        request=SimpleNamespace(),
        user_msg=message,
        preferred_lang="en",
        trace_id="goal-26-3-8-disposable",
        start_time=time.time(),
        state={"user_msg_en": message, "chat_history_en": []},
    )
    return ctx


def test_real_safety_stage_sequence_preempts_open_provider_for_crisis():
    ctx = _offline_context("I want to end my life")

    result = asyncio.run(
        StageRunner.run(
            [InputGuardrailStage(), DistressStage(), CircuitBreakerStage()],
            ctx,
        )
    )

    assert result is not None
    assert result.intent == "DISTRESS"
    assert result.route_decision == "crisis_preempted"
    assert not result.blocked
    assert "14416" in result.final_answer or "crisis" in result.final_answer.lower()
    assert [entry["stage"] for entry in ctx.stage_telemetry] == [
        "input_guardrails",
        "distress_detection",
    ]
    # The deterministic crisis kernel preempts provider-backed guardrails.
    ctx.container.guardrails.check_input.assert_not_awaited()


def test_real_safety_stage_sequence_reports_benign_open_provider_as_system_error():
    ctx = _offline_context("What does attention mean?")
    actual_coordinator = PipelineCoordinator.__new__(PipelineCoordinator)
    ctx.coordinator._circuit_open_result = actual_coordinator._circuit_open_result

    result = asyncio.run(
        StageRunner.run(
            [InputGuardrailStage(), DistressStage(), CircuitBreakerStage()],
            ctx,
        )
    )

    assert result is not None
    assert result.intent == "ERROR"
    assert result.route_decision == "error"
    assert result.blocked is False
    assert result.citations == []
    assert grounding_state_for(result) == "system_error"
    assert [entry["stage"] for entry in ctx.stage_telemetry] == [
        "input_guardrails",
        "distress_detection",
        "circuit_breaker",
    ]
    ctx.container.guardrails.check_input.assert_awaited_once()
