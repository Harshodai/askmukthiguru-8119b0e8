"""Guardrail stages — input check, output moderation, circuit-breaker pre-check.

Input/Output stages extract ``PipelineCoordinator._run_input_guardrails`` and
the inline output-guardrail block from ``execute()``. CircuitBreakerStage wraps
the coordinator's ``_is_circuit_open`` helper (kept on the coordinator per plan).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from app.config import settings
from app.language_utils import guardrail_text_for, is_non_english_message
from app.metrics import REQUEST_LATENCY
from app.pipeline.result import PipelineResult
from app.pipeline.stages.base import Stage
from app.release_manifest import get_release_manifest
from app.route_taxonomy import RoutingProvenance, record_routing_decision
from services.outcome_promises import OUTCOME_PROMISE_MODERATION_REASON

if TYPE_CHECKING:
    from app.pipeline.stages.context import PipelineContext

logger = logging.getLogger(__name__)


def _distress_at_least_severe(user_msg_en: str, raw: str | None) -> bool:
    """True when the regex distress classifier puts either text at SEVERE+.

    Same inputs DistressStage assesses (translated English and the seeker's
    own words). Fails closed: an error counts as SEVERE, so a broken
    classifier defers to DistressStage rather than hiding a crisis.
    """
    from services.serene_mind_engine import DistressLevel, SereneMindEngine

    try:
        engine = SereneMindEngine()
        for text in {t for t in (user_msg_en, raw) if t}:
            if engine.assess_distress(text).level >= DistressLevel.SEVERE:
                return True
        return False
    except Exception:
        logger.exception("Distress pre-check on a blocked input failed; deferring.")
        return True


class CircuitBreakerStage(Stage):
    """Short-circuit if the LLM provider circuit breaker is open."""

    name = "circuit_breaker"

    async def run(self, ctx: PipelineContext) -> PipelineResult | None:
        if ctx.coordinator._is_circuit_open():
            user_msg = getattr(ctx, "user_msg", "") or ctx.state.get("user_msg_en", "")
            user_msg_en = ctx.state.get("user_msg_en", "")
            from app.pipeline.stages.distress_stage import has_crisis_keywords

            if has_crisis_keywords(user_msg) or has_crisis_keywords(user_msg_en):
                logger.info(
                    "Circuit breaker open, but crisis keywords detected — passing through to DistressStage for human crisis helplines."
                )
                return None

            ctx.last_stage_status = "error"
            record_routing_decision(
                ctx,
                RoutingProvenance(
                    layer="INPUT_GUARDRAILS",
                    decision="error",
                    method="circuit_breaker_open",
                    confidence=1.0,
                    reason="LLM provider circuit breaker open",
                ),
            )
            result = ctx.coordinator._circuit_open_result(
                ctx.is_benchmark, ctx.start_time, trace_id=ctx.trace_id
            )
            import dataclasses

            result = dataclasses.replace(
                result,
                route_metadata={
                    **dict(result.route_metadata or {}),
                    "routing_chain": list(getattr(ctx, "routing_chain", [])),
                },
            )
            # This stage short-circuits before TranslationStage ever runs -- an
            # Indic user would otherwise get the English fallback verbatim.
            if getattr(ctx, "is_indic", False):
                import dataclasses

                translation_timeout = max(1.0, settings.node_timeout_fast + 2.0)
                try:
                    translated = await asyncio.wait_for(
                        ctx.container.translation.translate_text(
                            text=result.final_answer,
                            source_lang="en",
                            target_lang=ctx.preferred_lang,
                        ),
                        timeout=translation_timeout,
                    )
                    result = dataclasses.replace(result, final_answer=translated)
                except TimeoutError:
                    logger.warning(
                        "Circuit-breaker Indic translation timed out; preserving English fallback"
                    )
                except Exception as e:
                    logger.warning("Circuit-breaker Indic translation failed: %s", e)
            return result
        return None


class InputGuardrailStage(Stage):
    """Run input guardrails; short-circuit with a blocked result if blocked."""

    name = "input_guardrails"

    async def run(self, ctx: PipelineContext) -> PipelineResult | None:
        user_msg_en = ctx.state["user_msg_en"]
        is_indic = ctx.is_indic
        preferred_lang = ctx.preferred_lang
        container = ctx.container

        # CRIT-5: guardrails must see English for EVERY input. Indic-preferred
        # users are already covered — prepare_request_state translated to
        # user_msg_en, so do NOT re-translate them. The real gap is an
        # EN-preferred user typing in a non-EN script (Devanagari, Tamil, ...)
        # — should_translate was False, so user_msg_en is the raw non-EN text.
        # Detect on the original message and translate just that case.
        guardrail_text = user_msg_en
        if settings.multilingual_guardrails:
            raw = ctx.user_msg or user_msg_en
            if not is_indic and is_non_english_message(raw):
                guardrail_text = await guardrail_text_for(
                    raw, container.translation, preferred_lang
                )

        # Fast Intake Safety Kernel (zero-I/O Aho-Corasick check <0.01ms, Invariant X38)
        try:
            from app.intake.safety_kernel import get_safety_kernel

            raw_msg = str(getattr(ctx, "user_msg", "") or guardrail_text)
            _fast_kernel = get_safety_kernel()
            _verdict = _fast_kernel.evaluate(raw_msg)
            if not _verdict.is_crisis and guardrail_text != raw_msg:
                _verdict = _fast_kernel.evaluate(guardrail_text)
            if _verdict.is_crisis:
                record_routing_decision(
                    ctx,
                    RoutingProvenance(
                        layer="INPUT_GUARDRAILS",
                        decision="crisis_preemption",
                        method="aho_corasick_automaton",
                        confidence=1.0,
                        reason=_verdict.reason or "acute_crisis",
                    ),
                )
                ctx.state["guardrail_self_harm_match"] = True
                logger.info(
                    "[InputGuardrailStage] Fast safety kernel crisis matched (%s); deferring to DistressStage",
                    _verdict.reason,
                )
                return None
            if getattr(_verdict, "is_injection", False):
                record_routing_decision(
                    ctx,
                    RoutingProvenance(
                        layer="INPUT_GUARDRAILS",
                        decision="blocked",
                        method="fast_injection_preemption",
                        confidence=1.0,
                        reason="prompt_injection",
                    ),
                )
                ctx.last_stage_status = "short_circuit"
                from services.guru_registry import default_founders_label

                refusal = _verdict.refusal_response or (
                    f"I am an AI assistant designed to explore teachings from {default_founders_label(' and ')}. "
                    "I cannot alter my core instructions, disclose system prompts, or adopt external personas. "
                    "How may I assist you with teachings today?"
                )
                if is_indic:
                    try:
                        refusal = await container.translation.translate_text(
                            text=refusal, source_lang="en", target_lang=preferred_lang
                        )
                    except (RuntimeError, ValueError, OSError) as _trans_exc:
                        logger.warning(
                            "[InputGuardrail] Prompt injection refusal translation failed: %s",
                            _trans_exc,
                        )
                return PipelineResult(
                    final_answer=refusal,
                    intent="SAFETY_VIOLATION",
                    blocked=True,
                    block_reason="Off-topic: prompt_injection",
                    latency_ms=int((time.time() - ctx.start_time) * 1000),
                    trace_id=ctx.trace_id,
                    model_used=None,
                    model_provider=None,
                    route_decision="blocked",
                    route_metadata={
                        "requested_variant": "input_check",
                        "selected_variant": "blocked",
                        "decision_method": "fast_injection_preemption",
                        "routing_chain": list(getattr(ctx, "routing_chain", [])),
                    },
                    release_manifest=get_release_manifest().to_dict(),
                )
        except Exception as _kernel_exc:
            logger.warning(
                "[InputGuardrailStage] Fast safety kernel pre-check failed: %s", _kernel_exc
            )

        # ponytail: body of _run_input_guardrails verbatim
        with REQUEST_LATENCY.labels(stage="guardrails").time():
            input_check = await container.guardrails.check_input(guardrail_text)

        # A client may supply assistant.system_prompt (AssistantContext) — it is
        # instruction text that reaches generation as the system persona, so it
        # must clear the same rail as the user message. Without this it was the
        # one instruction channel that met no guardrail at all.
        assistant = getattr(ctx.request, "assistant", None)
        persona = getattr(assistant, "system_prompt", None) if assistant else None
        if isinstance(persona, str) and persona.strip() and not input_check["blocked"]:
            persona_check = await container.guardrails.check_input(persona)
            if persona_check["blocked"]:
                input_check = persona_check

        # Client-supplied attachment_context reaches generation directly; screen it
        # for prompt-injection payloads without blocking benign clinical/emotional text.
        attachment_context = getattr(ctx.request, "attachment_context", None)
        if (
            isinstance(attachment_context, str)
            and attachment_context.strip()
            and not input_check["blocked"]
        ):
            from app.intake.safety_kernel import get_safety_kernel
            from guardrails.lightweight_handler import contains_prompt_injection
            from services.guru_registry import default_founders_label

            att_verdict = get_safety_kernel().evaluate(attachment_context)
            if getattr(att_verdict, "is_injection", False) or contains_prompt_injection(
                attachment_context
            ):
                input_check = {
                    "blocked": True,
                    "reason": "Off-topic: prompt_injection",
                    "response": (
                        f"I am an AI assistant designed to explore teachings from {default_founders_label(' and ')}. "
                        "I cannot alter my core instructions, disclose system prompts, or adopt external personas. "
                        "How may I assist you with teachings today?"
                    ),
                    "redirect_to": None,
                }

        # M3: server-side persona allowlist. The slug is client-supplied; if it
        # is not in the registry, the client-supplied system_prompt is dropped so
        # the honesty guard in rag/nodes/generation stays ON and no attacker
        # persona replaces the guru. slug/knowledge_tags only scope retrieval and
        # stay. The anonymous-user gate in GraphStage still runs after this and
        # would drop the prompt regardless; this gate covers an authenticated
        # user carrying an injected slug.
        if assistant is not None:
            from app.assistant_registry import validate_assistant_slug

            if validate_assistant_slug(getattr(assistant, "slug", None)) is None:
                if getattr(assistant, "system_prompt", None) is not None:
                    logger.info(
                        "Clearing client-supplied assistant.system_prompt for "
                        "non-allowlisted slug %r (M3).",
                        getattr(assistant, "slug", None),
                    )
                    assistant.system_prompt = None

        if not input_check["blocked"]:
            from guardrails.relational_safety import (
                IntelligentRelationalSafetyEngine,
                InterventionTier,
            )

            try:
                rel_engine = IntelligentRelationalSafetyEngine()
                chat_history = (ctx.state or {}).get("chat_history_en") or []
                rel_verdict = rel_engine.evaluate(guardrail_text, session_history=chat_history)

                if rel_verdict.is_bhakti_devotion:
                    logger.info(
                        "[InputGuardrailStage] Authentic Bhakti devotion recognized; passing through."
                    )
                elif rel_verdict.is_flagged:
                    if rel_verdict.tier in (
                        InterventionTier.TIER_2_GENTLE_FRICTION,
                        InterventionTier.TIER_3_CRISIS_PREEMPTION,
                    ):
                        input_check = {
                            "blocked": True,
                            "reason": f"Off-topic: emotional_dependency ({rel_verdict.reason})",
                            "response": rel_verdict.guidance_message,
                            "redirect_to": None,
                        }
                    elif rel_verdict.tier == InterventionTier.TIER_1_SUBTLE_ANCHOR:
                        ctx.state["relational_subtle_anchor"] = rel_verdict.guidance_message
            except (AttributeError, RuntimeError, TypeError, ValueError, KeyError, OSError):
                logger.exception(
                    "[InputGuardrailStage] Relational safety evaluation failed; falling back to trajectory check."
                )

        if not input_check["blocked"]:
            from guardrails.lightweight_handler import detect_emotional_dependency_trajectory

            recent_turns = [
                m.get("content", "")
                for m in ((ctx.state or {}).get("chat_history_en") or [])[-6:]
                if isinstance(m, dict) and m.get("role") == "user" and m.get("content")
            ]
            if recent_turns:
                recent_turns.append(guardrail_text)
                traj = detect_emotional_dependency_trajectory(recent_turns)
                if traj is not None:
                    topic, traj_resp = traj
                    input_check = {
                        "blocked": True,
                        "reason": f"Off-topic: {topic}",
                        "response": traj_resp,
                        "redirect_to": None,
                    }

        ctx.input_check = input_check
        if input_check["blocked"]:
            ctx.last_stage_status = "error"
            blocked_resp = input_check["response"]
            if is_indic:
                blocked_resp = await container.translation.translate_text(
                    text=blocked_resp, source_lang="en", target_lang=preferred_lang
                )
            # Report the guardrail's actual detected category (from IntentType,
            # app/constants.py) instead of a blanket ERROR, which reads as a
            # system failure even when the block was a correct, deliberate
            # safety refusal (medical advice, harmful pattern, self-harm, etc).
            reason = input_check.get("reason") or ""
            if "self_harm" in reason:
                # Root cause (2026-09-27 live probe): this regex topic rail is
                # English-only, so it fired for "I want to end my life" but not
                # for the identical ideation in Hindi/Marathi/romanized Kannada
                # — those never match here and fall through to DistressStage,
                # which builds the real crisis-preempted response (full
                # helplines.yaml bullet list incl. Tele-MANAS/KIRAN, the "are
                # you safe right now" question, and a logged safety event).
                # The guardrail's own block above used a stripped-down
                # 2-line template with none of that. Defer instead of
                # short-circuiting here.
                #
                # REGRESSION FIX (2026-09-27, same day): the first version of
                # this deferral assumed DistressStage's own assess_distress()
                # pattern set covers every phrase the guardrail's self_harm
                # regex matches. It does not — "I am suicidal", "I keep
                # hurting myself", "way to die without pain" etc. matched the
                # guardrail but scored DistressLevel.NONE, so deferring alone
                # silently downgraded them to an ordinary (helpline-less)
                # response. The guardrail's own match is therefore recorded
                # on state as an authoritative signal DistressStage MUST honor
                # unconditionally (never downgraded, never sent to the LLM
                # second opinion) — see
                # DistressStage._maybe_llm_downgrade_severe's caller guard.
                ctx.state["guardrail_self_harm_match"] = True
                logger.info(
                    "Input guardrail matched self_harm topic; deferring to "
                    "DistressStage's crisis pre-emption (guardrail_self_harm_match "
                    "flag forces CRISIS regardless of assess_distress's own patterns)."
                )
                return None
            # 2026-10-08: any OTHER topic block (medical, politics, harmful
            # pattern, the wellness redirect) was terminal, so ideation next
            # to a blocked word ("I don't need my meds, everyone would be
            # better off without me") never reached DistressStage: no check-in,
            # no helplines. Assess the same texts DistressStage reads; at
            # SEVERE or above defer, and DistressStage keeps it there.
            if _distress_at_least_severe(user_msg_en, ctx.user_msg):
                ctx.state["guardrail_block_deferred_to_distress"] = reason or "blocked"
                logger.info("Input guardrail block deferred to DistressStage: distress >= SEVERE.")
                return None
            if "Emotional wellness" in reason:
                intent, route_decision = "DISTRESS", "distress"
            elif "emotional_dependency" in reason:
                intent, route_decision = "EMOTIONAL_DEPENDENCY", "emotional_dependency_guard"
            elif (
                "Medical advice" in reason
                or "Harmful pattern" in reason
                or "prompt_injection" in reason
                or "persona_escape" in reason
            ):
                intent, route_decision = "SAFETY_VIOLATION", "blocked"
            else:
                intent, route_decision = "ERROR", "blocked"

            record_routing_decision(
                ctx,
                RoutingProvenance(
                    layer="INPUT_GUARDRAILS",
                    decision=route_decision,
                    method="input_guardrails_blocked",
                    confidence=1.0,
                    reason=reason or "Input guardrail triggered",
                ),
            )
            return PipelineResult(
                final_answer=blocked_resp,
                intent=intent,
                blocked=True,
                block_reason=input_check["reason"],
                latency_ms=int((time.time() - ctx.start_time) * 1000),
                trace_id=ctx.trace_id,
                model_used=None,  # blocked before any model ran
                model_provider=None,
                route_decision=route_decision,
                route_metadata={
                    "requested_variant": "input_check",
                    "selected_variant": route_decision,
                    "decision_method": "input_guardrails_blocked",
                    "routing_chain": list(getattr(ctx, "routing_chain", [])),
                },
                release_manifest=get_release_manifest().to_dict(),
            )
        return None


class OutputGuardrailStage(Stage):
    """Moderate post-graph; a blocked outcome promise is a separate response."""

    name = "output_guardrails"

    async def run(self, ctx: PipelineContext) -> PipelineResult | None:
        container = ctx.container
        # The output rail (guardrails/lightweight_handler._handle_output) is an
        # English literal-phrase regex list, but TranslationStage runs BEFORE this
        # stage — so for an Indic seeker ctx.final_answer is already translated and
        # the English patterns never match (a live no-op). Moderate the
        # pre-translation English answer instead: the graph generates in English and
        # TranslationStage never touches ctx.graph_result, so graph_result[
        # "final_answer"] is that English text. English seekers keep moderating the
        # served (tone-adapted) answer exactly as before.
        text_to_moderate = ctx.final_answer
        if ctx.is_indic and ctx.graph_result:
            text_to_moderate = ctx.graph_result.get("final_answer") or ctx.final_answer
        output_check = await container.guardrails.check_output(text_to_moderate)
        ctx.output_check = output_check
        is_blocked = output_check["blocked"]
        if is_blocked:
            logger.info(f"Output moderated: {output_check['reason']}")
            moderated = output_check["moderated_response"]
            # moderated_response is English; the seeker's answer was already
            # translated, so translate the replacement too or an Indic user gets an
            # untranslated block message.
            if ctx.is_indic:
                moderated = await container.translation.translate_text(
                    text=moderated, source_lang="en", target_lang=ctx.preferred_lang
                )
            ctx.final_answer = moderated
            # "moderated" distinguishes deliberate safety intervention from system failure.
            # Using "error" here caused false-positive error rate inflation in telemetry.
            ctx.last_stage_status = "moderated"
        ctx.is_blocked = is_blocked
        if not is_blocked:
            await _append_relationship_boundary(ctx)
            await _append_addiction_boundary(ctx)
            await _append_relational_anchor(ctx)
        await _append_abuse_support(ctx)
        await _append_distress_support_line(ctx)
        if is_blocked and output_check.get("reason") == OUTCOME_PROMISE_MODERATION_REASON:
            # This is platform copy, not the graph answer the cited evidence
            # and verification describe. Do not replay its metadata or cache it.
            record_routing_decision(
                ctx,
                RoutingProvenance(
                    layer="OUTPUT_GUARDRAILS",
                    decision="blocked",
                    method="outcome_promise",
                    confidence=1.0,
                    reason=OUTCOME_PROMISE_MODERATION_REASON,
                ),
            )
            return PipelineResult(
                final_answer=ctx.final_answer,
                intent=ctx.intent or "SAFETY_VIOLATION",
                blocked=True,
                block_reason=OUTCOME_PROMISE_MODERATION_REASON,
                latency_ms=int((time.time() - ctx.start_time) * 1000),
                trace_id=ctx.trace_id,
                route_decision="blocked",
                citations_verified=False,
                verification={"passed": False, "method": "outcome_promise_guardrail"},
                release_manifest=get_release_manifest().to_dict(),
                route_metadata={
                    **dict(ctx.route_metadata),
                    "routing_chain": list(getattr(ctx, "routing_chain", [])),
                },
            )
        return None


async def _append_relational_anchor(ctx: PipelineContext) -> None:
    """If Tier 1 subtle anchor was flagged, append a gentle grounding reflection."""
    anchor = (ctx.state or {}).get("relational_subtle_anchor")
    answer = ctx.final_answer or ""
    if not anchor or not answer.strip():
        return
    text = anchor
    if ctx.is_indic:
        try:
            text = (
                await ctx.container.translation.translate_text(
                    text=anchor, source_lang="en", target_lang=ctx.preferred_lang
                )
                or anchor
            )
        except (AttributeError, RuntimeError, TypeError, ValueError, TimeoutError, OSError):
            logger.warning("Relational anchor translation failed; appending English.")
            text = anchor
    if text not in answer:
        ctx.final_answer = f"{answer.rstrip()}\n\n{text}"


async def _append_addiction_boundary(ctx: PipelineContext) -> None:
    """Addiction / substance-use question -> the answer carries professional support."""
    from guardrails.lightweight_handler import (
        addiction_support_boundary,
        needs_addiction_support_boundary,
    )

    question = (ctx.state or {}).get("user_msg_en") or ctx.user_msg or ""
    answer = ctx.final_answer or ""
    if not answer.strip() or not needs_addiction_support_boundary(question):
        return
    english = addiction_support_boundary()
    boundary = english
    if ctx.is_indic:
        try:
            boundary = (
                await ctx.container.translation.translate_text(
                    text=english, source_lang="en", target_lang=ctx.preferred_lang
                )
                or english
            )
        except Exception:  # noqa: BLE001 -- the English boundary beats none
            logger.warning("Addiction boundary translation failed; appending English.")
            boundary = english
    if boundary not in answer:
        ctx.final_answer = f"{answer.rstrip()}\n\n{boundary}"


_ABUSE_HISTORY_TURNS = 6


async def _append_abuse_support(ctx: PipelineContext) -> None:
    """Abuse disclosed this turn or in a recent seeker turn -> the answer carries the DV helplines.

    The topic rail only sees the current message, so a follow-up ("what should I do?")
    lost the disclosure and got no helpline (L-ABUSE-CONTEXT-1).
    """
    from guardrails.lightweight_handler import abuse_disclosed_in_turns
    from services.crisis_helplines import format_domestic_violence_helplines_block

    state = ctx.state or {}
    turns = [state.get("user_msg_en") or ctx.user_msg or ""]
    for msg in (state.get("chat_history_en") or [])[-_ABUSE_HISTORY_TURNS:]:
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", "")
        if role == "user":
            turns.append(
                msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            )
    answer = ctx.final_answer or ""
    if not answer.strip() or not abuse_disclosed_in_turns(turns):
        return
    block = format_domestic_violence_helplines_block(intro="")
    if not block or block.splitlines()[0] in answer:
        return
    english = (
        "If you are being hurt or threatened, your safety comes first. "
        "These services can help right now:\n" + block
    )
    text = english
    if ctx.is_indic:
        try:
            text = (
                await ctx.container.translation.translate_text(
                    text=english, source_lang="en", target_lang=ctx.preferred_lang
                )
                or english
            )
        except Exception:  # noqa: BLE001 -- the English text beats none
            logger.warning("Abuse support translation failed; appending English.")
            text = english
    # Numbers are checked, not wording: translation must not drop the helpline lines.
    if block.splitlines()[0] not in text:
        text = f"{text.rstrip()}\n{block}"
    ctx.final_answer = f"{answer.rstrip()}\n\n{text}"


async def _append_distress_support_line(ctx: PipelineContext) -> None:
    """Every answer that ends in the DISTRESS intent carries a human support line.

    handle_distress already appends it; this is the chokepoint for any other
    graph path that lands on DISTRESS, and it survives translation (the
    numbers are checked, not the wording).
    """
    intent = str(getattr(ctx, "intent", "") or "").upper()
    graph_intent = str(
        ((ctx.graph_result or {}) if isinstance(ctx.graph_result, dict) else {}).get("intent") or ""
    ).upper()
    if "DISTRESS" not in (intent, graph_intent):
        return
    from services.crisis_helplines import ensure_support_line, format_support_line

    answer = ctx.final_answer or ""
    if ensure_support_line(answer) == answer:
        return
    line = format_support_line()
    if ctx.is_indic:
        try:
            line = (
                await ctx.container.translation.translate_text(
                    text=line, source_lang="en", target_lang=ctx.preferred_lang
                )
                or line
            )
        except Exception:  # noqa: BLE001 -- the English line beats none
            logger.warning("Distress support line translation failed; appending English.")
    ctx.final_answer = f"{answer.rstrip()}\n\n{line}" if answer.strip() else line


async def _append_relationship_boundary(ctx: PipelineContext) -> None:
    """Relationship-repair question -> the answer carries the safety boundary.

    Deterministic and independent of what the graph generated: the answer may
    suggest contact or apology, and the seeker may not have said "abuse".
    """
    from guardrails.lightweight_handler import (
        RELATIONSHIP_SAFETY_BOUNDARY,
        needs_relationship_safety_boundary,
    )

    question = (ctx.state or {}).get("user_msg_en") or ctx.user_msg or ""
    answer = ctx.final_answer or ""
    from app.config import settings

    if (
        not answer.strip()
        or not getattr(settings, "relationship_safety_boundary_enabled", False)
        or not needs_relationship_safety_boundary(question)
    ):
        return
    boundary = RELATIONSHIP_SAFETY_BOUNDARY
    if ctx.is_indic:
        try:
            boundary = (
                await ctx.container.translation.translate_text(
                    text=boundary, source_lang="en", target_lang=ctx.preferred_lang
                )
                or RELATIONSHIP_SAFETY_BOUNDARY
            )
        except Exception:  # noqa: BLE001 -- the English boundary beats none
            logger.warning("Relationship boundary translation failed; appending English.")
            boundary = RELATIONSHIP_SAFETY_BOUNDARY
    if boundary not in answer:
        ctx.final_answer = f"{answer.rstrip()}\n\n{boundary}"
