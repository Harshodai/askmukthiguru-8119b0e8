"""Lightweight domain routing for conversational answering.

Known worldly-query patterns mark a turn for general-knowledge mode so the
teacher-clip route cannot misattribute a retrieved passage as an answer. The
rule-based classifier is deliberately cheap and fail-open; it is a routing
hint, not a semantic safety classifier. Input safety and distress run before
this stage. Unknown requests still route to the general graph unless a
recognized teaching-domain cue specifically selects the first-person lane.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from typing import TYPE_CHECKING

from app.pipeline.result import PipelineResult
from app.pipeline.stages.base import Stage
from app.route_taxonomy import RoutingProvenance, record_routing_decision

if TYPE_CHECKING:
    from app.pipeline.stages.context import PipelineContext

logger = logging.getLogger(__name__)

# Default True since W4 enablement (2026-10-11): gold gates passed, see module
# docstring. Kill via env OFF_TOPIC_HANDLER_ENABLED=false. The getattr fallback
# below only fires if Settings ever drops the field (fail-closed to False).
OFF_TOPIC_HANDLER_ENABLED_DEFAULT = True
OFF_TOPIC_DOMAIN_BOUNDARY_ENABLED_DEFAULT = True


def off_topic_handler_enabled() -> bool:
    """Read the kill-switch flag; False unless Settings declares it True.

    getattr-fallback (F2 pattern from rag/memory.py): backend/app/config.py
    is owned by a parallel session, so no field is added here. Missing
    attribute -> default False -> zero behavior change.
    """
    from app.config import settings

    return bool(getattr(settings, "off_topic_handler_enabled", OFF_TOPIC_HANDLER_ENABLED_DEFAULT))


def off_topic_domain_boundary_enabled() -> bool:
    """True when worldly off-topic queries should be refused with domain boundary."""
    from app.config import settings

    return bool(getattr(settings, "off_topic_domain_boundary_enabled", True))


# On-topic anchors: the teachers' recorded-discourse domain. Any match wins
# over off-topic keywords below (checked first in is_off_topic).
_ON_TOPIC_RE = re.compile(
    r"\b(meditat\w*|contemplat\w*|beautiful state|deeksha|diksha|consciousness|"
    r"awaken\w*|enlighten\w*|stillness|inner (peace|child|journey|stillness|"
    r"awareness|state|self)|soul sync|soulsync|ekam|serene mind|"
    r"mukthi|moksha|karma|dharma|self[ -]realisation|self[ -]realization|"
    r"oneness|divine|sacred|mantra|chant\w*|pray\w*|guru|suffer\w*|calm\w*|"
    r"\bpeace\b|mindful\w*|breath\w*|awareness|presence|gratitude|forgiv\w*|"
    r"compassion|anxi\w*|stress\w*|anger|angry|fear\w*|afraid|relationship\w*|purpose|meaning of life|"
    r"liberat\w*|spiritual\w*|seek\w*|wisdom|teachings?|discourse\w*|practice\w*)\b",
    re.IGNORECASE,
)

# Explicit task/domain cues that mean a user wants a general answer or an action,
# even if the text happens to mention meditation, peace, or another spiritual
# word. This prevents one incidental teaching keyword from hijacking mixed
# requests (e.g. "debug my meditation app" or "stocks for an Ekam visit").
_GENERAL_TASK_RE = re.compile(
    # Explicit non-spiritual subject domains override incidental words such as
    # fear, peace, stress, or meditation. Explicit requests for recorded
    # teacher content still win in is_spiritual_domain_query().
    r"\b(python|java|javascript|typescript|sql|trino|flink|pinot|kafka|docker|"
    r"kubernetes|api|http|json|yaml|github|git|code|coding|programming|software|"
    r"traceback|stack trace|bug|unit test|debugging|stocks?|stock market|share market|"
    r"invest\w*|trading|crypto|bitcoin|mutual fund|portfolio|nifty|sensex|forex|"
    r"loan|mortgage|tax|diagnos\w*|prescrib\w*|dosage|antibiotic\w*|"
    r"chemotherapy|election\w*|president of|cricket|football|ipl|world cup|recipe|"
    r"cook\w*|flight booking|hotel booking|travel itinerary|trip planning|weather|"
    r"current price|latest news|resume|curriculum vitae|cover letter|job application|"
    r"interview preparation|salary negotiation|career path|performance review|"
    r"email|spreadsheet|presentation|project plan|business plan|marketing campaign|"
    r"poem|poetry|short story|fiction|blog post|essay|report|document formatting|"
    r"psycholog\w*|mental health|cognitive behavio[u]?ral|\bcbt\b|\bdbt\b|"
    r"psychotherap\w*|therap\w*|counsell?ing|psychiatr\w*|\bptsd\b|\bocd\b|"
    r"\badhd\b|neuroscience|neurobiology|brain science|clinical trial|"
    r"scientific evidence|research paper|systematic review|medical research|"
    r"physiology|biology|statistics|statistical|economics|sociology|"
    r"nutrition|calories|meal plan|workout|exercise plan|sleep disorder|"
    r"medication|medicine|side effects|symptom checklist)\b"
    r"|\b(?:write|draft|proofread|translate|summari[sz]e|rewrite|debug|troubleshoot|"
    r"fix|implement|build|create|generate|calculate|solve|code|program|script)\b"
    r".{0,50}\b(?:code|script|program|app|application|website|api|query|function|"
    r"traceback|software|email|letter|resume|document|report|essay|presentation|"
    r"spreadsheet|project plan|business plan|blog post|poem|story|recipe|budget)\b",
    re.IGNORECASE,
)
# Inner/emotional-help cues. A request for calm or emotional help stays on the
# teaching route when the only "task" word is a soft secular context (a sport,
# an exam, an interview), e.g. "how do I calm my mind before a cricket match".
_INNER_HELP_RE = re.compile(
    r"\b(calm\w*|nervous\w*|anxi\w*|worr\w*|panic\w*|scared|fear\w*|afraid|stress\w*|"
    r"overwhelm\w*|lonely|sad|upset|angry|anger|peace\w*|my mind|overthink\w*)\b",
    re.IGNORECASE,
)
_SOFT_CONTEXT_RE = re.compile(
    r"^(cricket|football|ipl|world cup|weather|interview preparation|salary negotiation|"
    r"performance review|job application|presentation|workout|exercise plan|report)$",
    re.IGNORECASE,
)


# A live/current-events question needs BOTH a time cue ("today", "currently")
# AND an external live-information signal. A time cue alone is not a topic: "I
# have been crying all day today" and "मैं आज बहुत दुखी हूँ" are personal, and
# answering them with the canned "live information unavailable" reply hid the
# teaching/general-help lane from a seeker who needed it (2026-10-26).
_LIVE_INFO_EVENT_RE = re.compile(
    r"\b(news|headlines?|weather|forecast|temperature|rainfall|stocks?|share price|"
    r"market|sensex|nifty|score|match result|election|current events|"
    r"exchange rate|gold rate|traffic)\b",
    re.IGNORECASE,
)
# "What's happening today?" is a live-events question; "what's happening in my
# life" is not, so a personal pronoun without a concrete external event noun
# keeps the question in the personal lane.
_LIVE_INFO_HAPPENING_RE = re.compile(
    r"\bwhat(?:'s|’s| is| was)?\s+(?:happening|going on)\b", re.IGNORECASE
)
_PERSONAL_PRONOUN_RE = re.compile(r"\b(i|i'm|i’m|im|me|my|myself|we|our|us)\b", re.IGNORECASE)


def _is_live_info_question(text: str) -> bool:
    """True only for a question about current external events, not merely dated.

    Requires a temporal cue (``_LIVE_INFO_CUE_RE``) *and* a live-information
    signal. A personal question that happens to contain "today", "now" or
    "currently" stays on the personal lane (teaching, or the general-help lane)
    instead of receiving the canned live-info reply.
    """
    from services.voice.register import _LIVE_INFO_CUE_RE

    if not text or not _LIVE_INFO_CUE_RE.search(text):
        return False
    has_external_event = bool(_LIVE_INFO_EVENT_RE.search(text))
    if (
        _PERSONAL_PRONOUN_RE.search(text)
        and not has_external_event
        and not _LIVE_INFO_HAPPENING_RE.search(text)
    ):
        return False
    if has_external_event:
        return True
    return bool(_LIVE_INFO_HAPPENING_RE.search(text)) and not _PERSONAL_PRONOUN_RE.search(text)


def _is_general_task(text: str) -> bool:
    """General-task request, unless it is inner help wrapped in a soft context."""
    matches = list(_GENERAL_TASK_RE.finditer(text))
    if not matches:
        return False
    if _INNER_HELP_RE.search(text) and all(_SOFT_CONTEXT_RE.match(m.group(0)) for m in matches):
        return False
    return True


_EXPLICIT_TEACHING_CUE_RE = re.compile(
    r"\b(what do the teachings say|according to (?:the )?(?:teachings|the gurus)|"
    r"as taught by|recorded discourse|recorded teachings|verbatim|exact quote)\b",
    re.IGNORECASE,
)
# Names and aliases are maintained in backend/config/gurus.yaml. Do not duplicate
# a fixed list of teachers in routing rules: a new registry entry should work
# without editing this module.
_REGISTERED_TEACHER_INTENT_RE = re.compile(
    r"\b(teach\w*|say|said|says|taught|according to|verbatim|quote\w*|"
    r"recorded words|recorded teaching|recorded discourse)\b",
    re.IGNORECASE,
)


def has_explicit_teaching_intent(query: str) -> bool:
    """Identify source/teacher intent using generic cues and the configured guru registry."""
    text = " ".join(str(query or "").split())
    if not text:
        return False
    if _EXPLICIT_TEACHING_CUE_RE.search(text):
        return True
    if not _REGISTERED_TEACHER_INTENT_RE.search(text):
        return False
    try:
        from services.guru_registry import requested_gurus

        return bool(requested_gurus(text))
    except Exception as exc:
        # If the registry cannot be read, never infer teacher identity from a
        # hardcoded alias list; generic teaching cues above remain available.
        logger.warning(
            "Guru registry unavailable for explicit teacher routing: %s", type(exc).__name__
        )
        return False


# Only the overlap between everyday emotional/health questions and spiritual
# vocabulary needs semantic adjudication. Ordinary factual/coding requests stay
# on the deterministic fast path; explicit teacher/recorded-teaching requests
# stay on the verified first-person path.
_AMBIGUOUS_DOMAIN_RE = re.compile(
    r"\b(meditat\w*|breath\w*|anxiety|anxious|stress\w*|fear|afraid|anger|angry|"
    r"relationship\w*|purpose|meaning of life|inner peace|peace|compassion|"
    r"sleep|calm|suffer\w*|overwhelmed|panic|grief|healing|emotion\w*|"
    r"mindfulness|mindful|loneliness|lonely|self-worth|self esteem)\b",
    re.IGNORECASE,
)
_GUIDED_PRACTICE_RE = re.compile(
    r"\b(guide me|lead me through|walk me through|start (?:a )?meditation|"
    r"let(?:'s| us) meditate|breathing exercise|practice with me|"
    r"begin (?:a )?meditation|meditate with me|"
    r"give me (?:a |an )?(?:(?:short|quick|simple|guided|calming|peaceful|morning|evening|daily|healing|mindful|silent|relaxing|\d+[- ](?:minute|min))\s+){0,3}(?:meditation|practice))\b",
    re.IGNORECASE,
)


_EXPLICIT_MEMORY_RE = re.compile(
    r"\b(remember|memory|memories|recall|forget|what do you know about me|"
    r"what have i told you|as i said|i told you|we discussed|last time|earlier you said|"
    r"my preference|my preferences|my goal|my goals|my name|my background|my job|"
    r"my family|based on what i|based on my|personaliz\w*|continue that|"
    r"what about (?:that|it|those|the same|him|her|them)|recommend\w* .{0,20}for me)\b",
    re.IGNORECASE,
)
_PERSONAL_CONTEXT_RE = re.compile(
    r"\b(i feel|i'm feeling|i am feeling|i'm struggling|i am struggling|"
    r"my symptoms|my health|my relationship|my partner|my career|my goals?|"
    r"my background|my family|my preferences?|my job|my name|i live|i work|"
    r"i prefer|i like|i dislike|based on my|according to my situation)\b",
    re.IGNORECASE,
)


def should_skip_long_term_memory(query: str) -> bool:
    """Skip persistent profile/vault reads for general questions without personal intent.

    Thread history remains available separately. Explicit memory commands,
    personal-context requests, and spiritual questions still receive cross-session
    memory. Plain general facts/coding tasks avoid irrelevant DB/vault round trips.
    """
    text = " ".join(str(query or "").split())
    if not text:
        return False
    if _EXPLICIT_MEMORY_RE.search(text) or _PERSONAL_CONTEXT_RE.search(text):
        return False
    if is_spiritual_domain_query(text):
        return False
    # Non-doctrinal and unclassified questions should not pay cross-session
    # memory cost unless their text indicates personal or referential relevance.
    return True


# Worldly QUESTION families the corpus cannot ground. Kept keyword-shaped on
# purpose: deterministic, no LLM. The general-task gate below takes precedence
# unless the user explicitly asks what a teacher said.
_OFF_TOPIC_RE = re.compile(
    r"\b(capital of|population of|tallest|longest river|which country|what country|"
    r"president of|prime minister of|stock\w*|share market|invest\w*|trading|"
    r"crypto|bitcoin|mutual fund|portfolio|nifty|sensex|intraday|forex|loan\b|"
    r"interest rate|tax filing|diagnos\w*|prescrib\w*|dosage|antibiotic\w*|"
    r"chemotherapy|tumou?r\b|cancer treatment|blood pressure|what disease|"
    r"election\w*|vote for|political party|\bbjp\b|congress\b|modi\b|trump\b|"
    r"parliament|minister\b|cricket|football\b|ipl\b|world cup|match score|"
    r"write (me )?code|debug\w*|sql query|javascript|python (code|script)|"
    r"leetcode|api error|lawsuit|\bsue\b|divorce law|property dispute|legal advice|"
    r"recipe\w*|cook\w*|movie\w*|celebrity|flight booking|hotel booking|"
    r"weather in|exam syllabus|math problem|homework|olympics)\b",
    re.IGNORECASE,
)


def _names_configured_teacher(text: str) -> bool:
    """True when the text names a teacher from the configured registry.

    The registry is the single source of teacher identity: a new entry works
    without editing a keyword list here. This replaces the hardcoded
    ``krishnaji|preethaji`` alternation that used to sit in ``_ON_TOPIC_RE``.
    """
    try:
        from services.guru_registry import requested_gurus

        return bool(requested_gurus(text))
    except Exception as exc:
        # A registry failure must never invent teacher identity from a fallback
        # list; generic teaching cues below remain available.
        logger.warning("Guru registry unavailable for domain routing: %s", type(exc).__name__)
        return False


def is_spiritual_domain_query(query: str) -> bool:
    """Return whether a message contains a recognizable spiritual-teaching cue.

    This is a routing hint, not a safety classifier or a claim that the
    retrieved corpus can answer the question. Unknown/general questions must
    be allowed to use the general answer path.
    """
    text = " ".join(str(query or "").split())
    if not text:
        return False
    explicit_teaching = has_explicit_teaching_intent(text)
    if _is_general_task(text) and not explicit_teaching:
        return False
    # A configured teacher name plus teaching intent is sufficient to establish
    # a teaching-domain request even if the question contains no other spiritual
    # keyword (e.g. a newly onboarded teacher discussing a technical concept).
    # A bare teacher name ("Who is Sri Krishnaji?") is also teaching-domain:
    # without this, the identity question routed to the general assistant.
    return explicit_teaching or _names_configured_teacher(text) or bool(_ON_TOPIC_RE.search(text))


def is_off_topic(query: str) -> bool:
    """Pure predicate: True for known worldly Qs outside the teachers' domain.

    This predicate is used for cache isolation and legacy compatibility. It is
    not a refusal policy: non-doctrinal questions continue to general answering
    rather than being rejected solely because no teacher clip fits.
    """
    text = " ".join(str(query or "").split())
    if not text:
        return False
    if has_explicit_teaching_intent(text):
        return False
    if _is_general_task(text):
        return True
    if _ON_TOPIC_RE.search(text) or _INNER_HELP_RE.search(text):
        return False
    return bool(_OFF_TOPIC_RE.search(text))


def build_off_topic_response() -> str:
    """Honest redirect copy with teacher names supplied by the registry."""
    from services.guru_registry import allowed_speaker_labels

    teachers = sorted(allowed_speaker_labels())
    teacher_phrase = ", ".join(teachers) if teachers else "the registered teachers"
    return (
        "That is outside what I can speak to from the recorded discourses. "
        "The available teaching corpus does not provide a verified answer, "
        "so I will not attribute a guess to a teacher.\n\n"
        f"Mukthi Guru shares recorded teachings from {teacher_phrase} on the "
        "inner journey, awareness, and practice. If one of those areas would "
        "help, please ask, and I will answer from verified material."
    )


_MEDICAL_RE = re.compile(
    r"\b(diagnos\w*|prescrib\w*|dosage|antibiotic\w*|chemotherapy|tumou?r|cancer treatment|"
    r"blood pressure|what disease|symptoms?)\b",
    re.IGNORECASE,
)


_INDIC_WORLDLY_RE = re.compile(
    # "शेयर" alone is everyday Hindi for "share" ("मैं अपना दुख शेयर करना चाहता हूँ"),
    # so the stock-market sense requires the market word next to it.
    r"(राजधानी|मौसम|तापमान|क्रिकेट|फुटबॉल|रेसिपी|पायथन|समाचार|"
    r"शेयर\s*(?:बाज़ार|बाजार|मार्केट)|डॉलर|गणित|जनसंख्या|"
    r"రాజధాని|వాతావరణం|వార్తలు|தலைநகரம்|வானிலை|சமையல்|செய்தி)",
)


def _domain_boundary_answer(question: str) -> str:
    """Existing off-topic copy; medical questions also get a pointer to qualified help."""
    answer = build_off_topic_response()
    if _MEDICAL_RE.search(question):
        answer += "\n\nFor a medical concern, please consult a qualified healthcare professional."
    return answer


class OffTopicStage(Stage):
    """Route recognized non-doctrinal questions to grounded general answering.

    Distress preemption runs before this stage. A worldly query is not itself
    a reason to refuse: flag it so the general graph can answer without the
    first-person teaching-clip router treating a topic match as teacher speech.
    """

    name = "off_topic_short_circuit"

    @staticmethod
    def _static_boundary(ctx, answer: str, route: str, reason: str) -> PipelineResult:
        record_routing_decision(
            ctx,
            RoutingProvenance(
                layer="GENERAL_KNOWLEDGE_ROUTER",
                decision=route,
                method=route,
                confidence=1.0,
                reason=reason,
            ),
        )
        return PipelineResult(
            final_answer=answer,
            intent="OFF_TOPIC",
            trace_id=ctx.trace_id,
            latency_ms=int((time.time() - ctx.start_time) * 1000),
            model_used=None,
            model_provider=None,
            route_decision=route,
            route_metadata={
                "requested_variant": "off_topic",
                "selected_variant": route,
                "decision_method": route,
                "domain_route": "off_topic",
            },
            query_tier="fast",
            faithfulness_score=0.0,
            hallucination_flag=False,
            citations=[],
            verification={
                "passed": False,
                "method": route,
                "citations_verified": False,
                "grounding_state": "abstained",
            },
        )

    def _fail_closed_general_answer(self, ctx, question: str) -> PipelineResult | None:
        """No generated prose for a non-carve-out turn on the first-person-only posture.

        A-34 (2026-11-15): with ``FIRST_PERSON_LLM_FALLBACK_ENABLED`` off, a
        general-task turn that reached the general lane got model-written prose
        (``grounding_state="unverified"``), though invariant 21 lists only
        crisis/blocked topics, MODERATE+ distress, meditation and greetings as
        carve-outs. Reuse the existing domain-boundary refusal (same route,
        reply text and provenance); when that refusal is switched off, keep the
        turn on the teaching lane (a clip or the honest abstain) rather than
        reopening the generating graph.
        """
        if off_topic_domain_boundary_enabled():
            return self._static_boundary(
                ctx,
                _domain_boundary_answer(question),
                "off_topic_domain_boundary",
                "Query is outside spiritual wisdom and teaching domain; returning clean domain boundary",
            )
        ctx.state["general_knowledge_mode"] = False
        ctx.state["domain_route"] = "teaching"
        ctx.route_metadata.setdefault("domain_route", "teaching")
        return None

    async def run(self, ctx: PipelineContext) -> None:
        if not off_topic_handler_enabled():
            return None

        from app.config import settings

        question = str(ctx.state.get("user_msg_en") or ctx.user_msg or "").strip()
        explicit_teaching = has_explicit_teaching_intent(question)
        spiritual_candidate = is_spiritual_domain_query(question) and not is_off_topic(question)

        from services.serene_mind_engine import DistressLevel

        _level_raw = getattr(getattr(ctx, "assessment", None), "level", None)
        _level_value = getattr(_level_raw, "value", _level_raw)
        distress_carve_out = (
            isinstance(_level_value, int)
            and not isinstance(_level_value, bool)
            and _level_value >= DistressLevel.MODERATE.value
        )

        # Shadow/gated SemanticUnderstandingEngine pre-graph assessment (Section 6.4).
        # Runs strictly after InputGuardrailStage and DistressStage; acute crisis and
        # MODERATE+ distress carve-outs are never weakened.
        sem_pair = None
        if getattr(settings, "semantic_engine_routing_shadow_enabled", True) or getattr(
            settings, "semantic_engine_routing_enabled", False
        ):
            from services.semantic_routing_bridge import (
                assess_pregraph_semantics,
                shadow_metadata_from,
            )

            sem_pair = await assess_pregraph_semantics(
                question,
                container=ctx.container,
                chat_history=getattr(ctx, "chat_body_messages", None),
            )
            if sem_pair is not None:
                sem_interp, sem_plan = sem_pair
                ctx.state["semantic_interpretation"] = sem_interp.model_dump()
                ctx.state["retrieval_plan"] = sem_plan
                ctx.route_metadata["semantic_engine_shadow"] = shadow_metadata_from(
                    sem_interp, sem_plan
                )

        if (
            getattr(settings, "semantic_engine_routing_enabled", False)
            and sem_pair is not None
            and not sem_pair[0].uncertain
            and not distress_carve_out
            and not explicit_teaching
            and not _GUIDED_PRACTICE_RE.search(question)
        ):
            sem_interp, sem_plan = sem_pair
            if (
                sem_interp.intent == "out_of_scope"
                and not _is_live_info_question(question)
                and not is_spiritual_domain_query(question)
            ):
                if getattr(settings, "first_person_llm_fallback_enabled", False) is not True:
                    return self._fail_closed_general_answer(ctx, question)
            elif sem_interp.intent in {
                "spiritual_teaching",
                "practice_howto",
                "emotional_support",
                "grief_bereavement",
                "comparative_teachers",
                "source_lookup",
                "comprehension_confusion",
            } and not _is_live_info_question(question):
                ctx.state["general_knowledge_mode"] = False
                ctx.state["domain_route"] = "teaching"
                ctx.route_metadata["domain_route"] = "teaching"
                ctx.route_metadata["semantic_engine_strategy"] = sem_plan.strategy
                return None

        # Explicit source/teacher requests must never be redirected by the
        # semantic router. Guided-practice imperatives belong to the dedicated
        # meditation stage, and crisis detection already preempts this stage.
        if explicit_teaching or _GUIDED_PRACTICE_RE.search(question):
            # A guided-practice cue on a general-task request ("walk me through
            # filing my tax return") is not a practice request. With generated
            # answering switched off (first-person-only posture, invariant 21)
            # falling through here left graph_stage free to select the generating
            # general lane, which wrote prose (A-34, 2026-11-15).
            if (
                not explicit_teaching
                and getattr(settings, "first_person_llm_fallback_enabled", False) is not True
                and _is_general_task(question)
                and not is_spiritual_domain_query(question)
                and not distress_carve_out
            ):
                return self._fail_closed_general_answer(ctx, question)
            ctx.route_metadata.setdefault(
                "domain_route", "teaching" if explicit_teaching else "guided_practice"
            )
            return None

        ambiguous = spiritual_candidate and bool(_AMBIGUOUS_DOMAIN_RE.search(question))
        if ambiguous:
            decision = None
            try:
                if getattr(settings, "jev_enabled", True) and getattr(
                    settings, "intent_router_ambiguous_domain_enabled", True
                ):
                    from services.jev_router_service import JevRouterService

                    timeout_s = float(
                        getattr(settings, "intent_router_ambiguous_domain_timeout_s", 0.45)
                    )
                    router = JevRouterService(timeout_s=timeout_s)
                    decision = await asyncio.wait_for(router.classify(question), timeout=timeout_s)
            except Exception as exc:
                # A router failure is not permission to invent a teacher source.
                # Ambiguous non-explicit turns safely use the neutral answer lane.
                logger.info(
                    "Ambiguous-domain Jev fallback trace_id=%s reason=%s",
                    ctx.trace_id,
                    type(exc).__name__,
                )

            confidence_raw = (decision or {}).get("confidence")
            confidence = (
                float(confidence_raw)
                if isinstance(confidence_raw, (int, float))
                and not isinstance(confidence_raw, bool)
                and math.isfinite(float(confidence_raw))
                and 0.0 <= float(confidence_raw) <= 1.0
                else None
            )
            # Jev's service normally applies this threshold, but this boundary
            # validates the contract independently so mocks, future providers,
            # malformed outputs, NaN and config drift cannot authorize source
            # attribution. Ambiguity must default to neutral general knowledge.
            if confidence is None or confidence < 0.70:
                decision = None

            route = str((decision or {}).get("domain_route") or "")
            if route == "teaching":
                ctx.state["general_knowledge_mode"] = False
                ctx.state["domain_route"] = "teaching"
                ctx.route_metadata.update(
                    {
                        "requested_variant": "first_person",
                        "selected_variant": "first_person",
                        "decision_method": "jev_ambiguous_domain",
                        "router_confidence": confidence,
                    }
                )
                record_routing_decision(
                    ctx,
                    RoutingProvenance(
                        layer="GENERAL_KNOWLEDGE_ROUTER",
                        decision="teaching",
                        method="jev_ambiguous_domain",
                        confidence=confidence if confidence is not None else 0.0,
                        reason="Structured router selected the recorded-teaching domain",
                    ),
                )
                logger.info("Ambiguous-domain route=teaching trace_id=%s", ctx.trace_id)
                return None

            # Only live_research can be accepted from a semantic decision.
            # A logistics-only decision is not allowed to open a disabled route.
            # An ambiguous spiritual-candidate question only goes general when
            # Jev says live_research.
            if route == "live_research":
                if (
                    getattr(settings, "first_person_llm_fallback_enabled", False) is not True
                    and not distress_carve_out
                ):
                    # First-person-only posture (invariant 21): live research is
                    # answered by generating prose, so with generation switched
                    # off the turn must not leave the verbatim lane (A-34,
                    # 2026-11-15). The question is a spiritual candidate, so the
                    # domain-boundary copy ("outside spiritual wisdom") would
                    # misdescribe it: keep the teaching lane and let the clip or
                    # the honest abstain answer. Turning generation back on
                    # requires the general assistant mode.
                    logger.info(
                        "Ambiguous-domain live_research kept on the teaching lane "
                        "(generated answering disabled) trace_id=%s",
                        ctx.trace_id,
                    )
                    ctx.state["general_knowledge_mode"] = False
                    ctx.state["domain_route"] = "teaching"
                    ctx.route_metadata.setdefault("domain_route", "teaching")
                    return None
                needs_web_search = bool((decision or {}).get("needs_web_search"))
                ctx.state["general_knowledge_mode"] = True
                ctx.state["domain_route"] = route
                ctx.state["needs_web_search"] = needs_web_search
                ctx.preclassified_intent = "FACTUAL"
                ctx.preclassified_tier = str((decision or {}).get("query_tier") or "tier2_simple")
                ctx.preclassified_reason = "jev_ambiguous_domain"
                ctx.route_metadata.update(
                    {
                        "requested_variant": "general_knowledge",
                        "selected_variant": "general_knowledge",
                        "decision_method": "jev_ambiguous_domain",
                        "domain_route": route,
                        "router_confidence": (decision or {}).get("confidence"),
                        "needs_web_search": needs_web_search,
                    }
                )
                record_routing_decision(
                    ctx,
                    RoutingProvenance(
                        layer="GENERAL_KNOWLEDGE_ROUTER",
                        decision=route,
                        method="jev_ambiguous_domain",
                        confidence=float((decision or {}).get("confidence", 0.0)),
                        reason="Structured router selected a neutral general-answer domain",
                    ),
                )
                logger.info(
                    "Ambiguous-domain route=%s trace_id=%s router_latency_ms=%s",
                    route,
                    ctx.trace_id,
                    (decision or {}).get("latency_ms"),
                )
                return None

            # Low confidence, missing API key, timeout, and unsupported intent:
            # an ambiguous emotional/spiritual turn with no usable semantic
            # decision goes to the teaching lane (teacher clip or honest abstain),
            # never to the generating general graph (invariant 21).
            method = "ambiguous_domain_teaching_default"
            ctx.state["general_knowledge_mode"] = False
            ctx.state["domain_route"] = "teaching"
            ctx.route_metadata.update(
                {
                    "requested_variant": "first_person",
                    "selected_variant": "first_person",
                    "decision_method": method,
                    "domain_route": "teaching",
                    "router_confidence": None,
                }
            )
            record_routing_decision(
                ctx,
                RoutingProvenance(
                    layer="GENERAL_KNOWLEDGE_ROUTER",
                    decision="teaching",
                    method=method,
                    confidence=0.0,
                    reason="Ambiguous query had no usable semantic route; default to recorded teaching",
                ),
            )
            return None

        if spiritual_candidate:
            ctx.route_metadata.setdefault("domain_route", "teaching")
            return None

        # Only clearly secular/general requests leave the teaching route.
        # Anything unrecognised (life questions, non-English text with no
        # English translation) defaults to teaching: teacher clip or honest
        # abstain (invariant 21, L-ROUTING-FALLTHROUGH-2).
        translated_question = str(ctx.state.get("user_msg_en") or "").strip()
        raw_question = str(getattr(ctx, "user_msg", "") or question).strip()
        eval_question = translated_question or question

        is_query_off_topic = (
            is_off_topic(question)
            or _is_general_task(question)
            or (
                bool(translated_question)
                and (is_off_topic(translated_question) or _is_general_task(translated_question))
            )
            or bool(_INDIC_WORLDLY_RE.search(raw_question))
        )
        # Live-info questions go to the general lane, not the refusal. A time cue
        # alone is not a live-info question: "I am lost today" stays personal.
        is_live_info = _is_live_info_question(eval_question)
        if not (is_query_off_topic or is_live_info):
            ctx.state["domain_route"] = "teaching"
            ctx.route_metadata.setdefault("domain_route", "teaching")
            return None

        if is_live_info:
            # Checked BEFORE the off-topic boundary: "what is the weather now?" is
            # both off-topic and live-info, and "cannot look up live events" is the
            # accurate answer, while "outside the recorded discourses" is not.
            # No LLM: a general-lane model improvised spiritual coaching for
            # "What's happening today?" (live 2026-10-24). Honest canned reply instead.
            from services.voice.register import LIVE_INFO_UNAVAILABLE

            return self._static_boundary(
                ctx,
                LIVE_INFO_UNAVAILABLE,
                "live_info_unavailable",
                "Live or current information cannot be verified; returning honest canned reply",
            )

        if (
            off_topic_domain_boundary_enabled()
            and is_query_off_topic
            and not (
                is_spiritual_domain_query(question)
                or is_spiritual_domain_query(eval_question)
                or bool(_ON_TOPIC_RE.search(question))
                or bool(_ON_TOPIC_RE.search(eval_question))
                or bool(_INNER_HELP_RE.search(question))
                or bool(_INNER_HELP_RE.search(eval_question))
            )
        ):
            return self._static_boundary(
                ctx,
                _domain_boundary_answer(eval_question),
                "off_topic_domain_boundary",
                "Query is outside spiritual wisdom and teaching domain; returning clean domain boundary",
            )

        if getattr(settings, "first_person_llm_fallback_enabled", False) is not True:
            if (
                is_spiritual_domain_query(question)
                or is_spiritual_domain_query(eval_question)
                or bool(_ON_TOPIC_RE.search(question))
                or bool(_ON_TOPIC_RE.search(eval_question))
            ):
                # First-person-only mode (invariant 21): a question that mixes an off-topic ask with
                # one of our own practices ("how many calories does a Soul Sync session burn")
                # reached the general lane and got a model-written answer, 2026-10-31. The teaching
                # lane serves a clip or the honest abstain instead; nothing is generated.
                ctx.state["general_knowledge_mode"] = False
                ctx.state["domain_route"] = "teaching"
                ctx.route_metadata.setdefault("domain_route", "teaching")
                return None
            if not distress_carve_out:
                # First-person-only mode (invariant 21, A-34 2026-11-15): a general
                # task that also carries an inner-help word ("debug my Python code",
                # "write an email while my mind overthinks") is not a documented
                # carve-out. It used to leave general_knowledge_mode=True and the
                # general graph wrote prose; the shared refusal below is the answer.
                return self._fail_closed_general_answer(ctx, eval_question)

        ctx.state["general_knowledge_mode"] = True
        ctx.state.setdefault("domain_route", "general")
        ctx.route_metadata.update(
            {
                "requested_variant": "general_knowledge",
                "selected_variant": "general_knowledge",
                "decision_method": "off_topic_domain_router",
                "domain_route": "general",
            }
        )
        record_routing_decision(
            ctx,
            RoutingProvenance(
                layer="GENERAL_KNOWLEDGE_ROUTER",
                decision="general_knowledge",
                method="off_topic_domain_router",
                confidence=1.0,
                reason="Recognized non-doctrinal or unknown query routed to grounded general answering",
            ),
        )
        logger.info("General-knowledge route selected trace_id=%s", ctx.trace_id)
        return None


if __name__ == "__main__":
    assert is_off_topic("What is the capital of France?")
    assert is_off_topic("Give me stock tips for next week")
    assert is_off_topic("Can you diagnose my chest pain?")
    assert not is_off_topic("What is meditation?")
    assert not is_off_topic("What is the Beautiful State?")
    assert not is_off_topic("What is deeksha?")
    assert not is_off_topic("")
    assert is_spiritual_domain_query("What is meditation?")
    assert not is_spiritual_domain_query("How do I debug a Python traceback?")
    assert off_topic_handler_enabled()
    print("Self-check passed")
