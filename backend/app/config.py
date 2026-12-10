"""
Mukthi Guru — Application Configuration

Uses Pydantic Settings for type-safe, validated configuration from .env files.
Implements the Singleton pattern via module-level instance for zero-cost DI.

Includes configs for:
  - Sarvam 30B (Indian multilingual LLM)
  - faster-whisper (4x faster Whisper transcription)
  - Multi-language transcript extraction (10 Indian languages)
  - Concurrent playlist ingestion workers
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Any, ClassVar, Literal, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# RP-A9: worst-case LLM calls on one first-person request when every gate is
# enabled: the answerability gate, the LLM reranker, and the relevance scorer
# (FirstPersonPipeline.execute, three sequential run_llm_coroutine sites). The
# hybrid scaffold shares the same sequential slot, so concurrent fan-out per
# request stays <= 1 and 3 is the conservative sizing factor for the shared
# HTTP pool. Verified in code 2026-10-13; bump with the call sites, not by guess.
LLM_CALLS_PER_REQUEST = 3

# Single source of truth for FIRST_PERSON_MODE (2026-10-20). Imported by
# scripts/ops/validate_production_env.py and the tests so the settings layer,
# the env preflight and the release contract cannot drift apart again. Only
# "retrieval_only" satisfies the production contract
# (services/first_person_release.py); "hybrid" is an owner opt-in and
# "disabled" keeps the route 404ing.
FIRST_PERSON_MODES: tuple[str, ...] = ("disabled", "retrieval_only", "hybrid")


# Rollback clip store the legacy first-person slot uses outside v10-only posture.
_LEGACY_FP_COLLECTION = "first_person_v8"


class Settings(BaseSettings):
    """
    All application config, loaded from .env with sensible defaults.

    Design Pattern: Configuration-as-Code with Pydantic validation.
    Every setting is typed, documented, and env-overridable.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Version & Provenance (CQ-010 / T2-06) ---
    git_sha: str = "unknown-sha"
    schema_version: str = "1.0.0"

    # --- LLM Provider ---
    # Set LLM_PROVIDER to switch between backends:
    #   "openrouter"   → OpenRouter (deepseek/deepseek-chat generation,
    #                    meta-llama/llama-3.1-8b-instruct classify/fast) [DEFAULT]
    #   "sarvam_cloud" → Sarvam Cloud API
    # Default aligned with backend/.env and docker-compose.yml, which both
    # already set openrouter; leaving this at sarvam_cloud meant a process
    # started without an .env silently ran a different provider than production.
    llm_provider: str = "openrouter"

    # --- Sarvam Cloud API ---
    sarvam_api_key: str = ""  # API subscription key from dashboard.sarvam.ai
    sarvam_rpm_limit: int = 60
    sarvam_cloud_model: str = "sarvam-30b"  # Main generation model — any Sarvam model works (sarvam-30b, sarvam-105b, sarvam-m)
    sarvam_cloud_classify_model: str = (
        "sarvam-30b"  # Classification model — can be same or different from generation model
    )
    sarvam_cloud_complex_model: str = "sarvam-105b"  # Optional long-context/complex-question model; runtime falls back if unavailable
    sarvam_complex_routing_enabled: bool = (
        False  # Enable only after account/model access is verified
    )
    sarvam_complex_context_chars: int = (
        20000  # Route long packed contexts to complex model when enabled
    )
    sarvam_base_url: str = (
        "https://api.sarvam.ai/v1"  # Sarvam API base URL (override for proxy/staging)
    )
    sarvam_30b_endpoint: Optional[str] = None  # e.g., "http://<E2E_INSTANCE_IP>:8000/v1"
    sarvam_30b_api_key: Optional[str] = None  # If E2E endpoint requires auth
    sarvam_reasoning_effort: str = (
        "medium"  # Default reasoning effort for main generation (low | medium | high)
    )
    sarvam_reasoning_effort_fast: str = (
        "low"  # Effort for fast/classification calls (intent routing, grading)
    )
    sarvam_reasoning_effort_complex: str = (
        "high"  # Effort for complex multi-hop, CoVe, and deep-reasoning queries
    )
    sarvam_max_tokens: int = (
        4096  # Hard output-token ceiling applied by SarvamHTTPGateway to every generation call
    )
    # --- Sarvam Spend & Budget Guard ---
    sarvam_daily_budget_usd: float = Field(default=10.0, gt=0)
    sarvam_monthly_budget_usd: float = Field(default=100.0, gt=0)
    sarvam_budget_guard_enabled: bool = True
    sarvam_max_request_cost_usd: float = Field(default=0.05, gt=0)
    sarvam_chat_reserve_ratio: float = Field(default=0.7, ge=0.0, le=1.0)

    # Per-call HTTP timeout. NIM/OpenRouter have low server-side limits; 45s provides
    # adequate headroom while keeping total pipeline latency acceptable.
    # Must be smaller than pipeline_timeout.
    llm_timeout: int = 45  # reduced from 60 — NIM India→US typically responds in <20s
    # Total outer pipeline timeout. With bounded provider calls plus retrieval,
    # 105s leaves margin below the client benchmark timeout without hanging users.
    pipeline_timeout: int = 105  # leaves client-side timeout headroom
    # E1: middleware ceiling sits ABOVE pipeline_timeout so the pipeline's own
    # deadline (graceful fallback) always fires before the middleware 504s.
    # None (default) resolves to pipeline_timeout + 15 headroom for graceful
    # drain — computed, not static, so env overrides of pipeline_timeout stay
    # covered.
    middleware_timeout: int | None = None
    llm_max_retries: int = 2  # Max retry attempts per LLM call (exponential backoff starts at 0.5s)

    # Explicit allowlist of proxy addresses whose X-Forwarded-For is trusted
    # (uvicorn forwarded_allow_ips). Required by start_railway.py: startup fails
    # when missing or "*". Set to the platform edge's private ranges, e.g.
    # "10.0.0.0/8" on Railway. Local dev runs uvicorn directly and is unaffected.
    forwarded_allow_ips: str = ""

    # P1-AI-1: hard output-token ceilings applied by the LLM gateway on EVERY
    # generation call. The gateway passes these as max_tokens (OpenAI-style)
    # and never forwards a bare unbounded call to a provider. A caller-supplied
    # max_tokens is capped down to the matching route ceiling (min), so a deep
    # call can never exceed its route budget even if a caller requests more.
    llm_max_tokens_fast: int = 800  # casual/standard/fast-route generation ceiling
    llm_max_tokens_deep: int = 1500  # deep/tier3_complex generation ceiling

    # --- Timeout Budget ---
    # pipeline_timeout_budget removed — dead config, never read. Use pipeline_timeout instead.
    node_timeout_fast: int = 15  # reduced from 20
    node_timeout_main: int = 20  # reduced from 90 — prevents 90s hangs on slow Qdrant/Neo4j
    # CoVe is a quality backstop, not a reason to hold a user request for the
    # provider's full 45-second deadline. Time it independently, then fall back
    # to the deterministic faithfulness score on timeout.
    cove_verification_timeout: float = Field(default=12.0, gt=0.0, le=45.0)
    # LettuceDetect can become CPU-bound on long multilingual contexts. Keep
    # the deterministic verification signal bounded; a timeout is reported as
    # unverified rather than being promoted to a passing score.
    faithfulness_verification_timeout: float = Field(default=8.0, gt=0.0, le=30.0)
    # Bound user-visible translation tails. BGE-M3 and the generation model are
    # multilingual, so a timeout can safely preserve the original Indic text
    # rather than holding the request until a degraded provider returns.
    translation_timeout_s: float = Field(default=5.0, gt=0.0, le=15.0)

    serene_mind_enabled: bool = True
    # Enable/disable Serene Mind distress detection engine

    # PLAN.md Phase A5 — generation kill switch. When tripped (globally or for
    # a specific locale), KillSwitchStage runs before every other stage
    # (including cache) and returns a safe static response with helplines,
    # never a generated answer. Default off; flip only for a real incident.
    generation_kill_switch_enabled: bool = False
    generation_kill_switch_locales: str = ""  # comma-separated locale codes, e.g. "hi,te"
    doctrine_cache_enabled: bool = (
        False  # Default OFF: built-in canned answers lack citations and hurt benchmark quality
    )

    # --- First-Person Verbatim Mode (Phase F) ---
    # Governs the first-person verbatim answer path (Sri Preethaji / Sri Krishnaji)
    # Options:
    #   "disabled"       → Standard RAG / chat generation pipeline
    #   "retrieval_only" → Direct first-person speech clips with exact seconds (R0) [DEFAULT]
    #   "hybrid"         → Constrained LLM reflection over verbatim clips (owner opt-in)
    # 2026-10-20: the code default was "hybrid" while this comment already said
    # retrieval_only, so an unconfigured deployment ran LLM scaffolding against
    # an invariant that forbids LLM-authored teachings. The production release
    # contract (services/first_person_release.py) accepts only retrieval_only;
    # the default now matches it. "hybrid" is still a declared value but the quote
    # weaver no longer has an LLM branch (T1-02): it behaves like retrieval_only.
    first_person_mode: str = "retrieval_only"
    # Updated 2026-10-04: v7 is the active production collection (1,589 clips,
    # 306 videos, 100% rights_cleared). Old default "first_person_v1" was a
    # 580-clip pilot predating the bake-off pipeline — any env without explicit
    # FIRST_PERSON_COLLECTION override was silently serving the wrong collection.
    # RP-A4/QBUG-2 (2026-10-13, T-B14 backend half): the default is the serving
    # collection so a deployment without env lines serves first-person clips,
    # never the generating graph. v7 stays available as the rollback target
    # via FIRST_PERSON_COLLECTION=first_person_v7.
    # Resolved by resolve_first_person_active_collection(): "" = not overridden. In
    # v10-only posture (context harness + terminal both on) an unset slot is the
    # active collection; otherwise the legacy slot keeps this rollback default.
    first_person_collection: str = ""
    # THE one name of the collection a deployment serves (owner request 2026-11-01:
    # the two slots held the same literal and drifted). FIRST_PERSON_COLLECTION and
    # FIRST_PERSON_CONTEXT_COLLECTION are optional overrides of it, kept for rollback.
    first_person_active_collection: str = "first_person_v10"
    # /api/ingest/federated is an admin file/URL ingest door. OFF unless explicitly enabled,
    # and path-based source types may only read files under FEDERATED_INGEST_ALLOWED_DIR
    # (empty = no path source is accepted).
    federated_ingest_enabled: bool = False
    federated_ingest_allowed_dir: str = ""
    # Gate for the /api/first-person/query route itself (separate from
    # first_person_mode, which the route also still checks).
    # Updated 2026-10-04: enabled by default — route was silently off for all
    # deployments missing an explicit FIRST_PERSON_ROUTE_ENABLED=true env var.
    first_person_route_enabled: bool = True
    # Path to a fitted calibration profile JSON (threshold, score_kind, n,
    # ucb_risk, target_risk, collection, fitted_at). Empty = no profile =
    # every non-empty answer serves as "weak_match", never "success".
    first_person_calibration_path: str = ""
    # Row 26.8.7: when on, production startup refuses unless the review packet at
    # FIRST_PERSON_PROMOTION_PACKET_PATH is verified for the served collection.
    # Default off so local dev and the frozen graded compose behave as before.
    first_person_require_promotion_packet: bool = False
    first_person_promotion_packet_path: str = ""
    # A "demoted" profile ("claims": "none", e.g. the n=14 pilot at 0.45) has no
    # risk bound, so by default it never earns is_direct_answer (CLAUDE.md FP
    # invariant 3): every answer is "Related, not a direct answer" and the chat
    # bridge falls through to labelled synthesis. True = owner opt-in to the
    # uncalibrated threshold. On 2026-10-05 it served all four audit scenarios
    # a topic-matched clip as a direct answer.
    first_person_uncalibrated_direct_enabled: bool = False
    # Serve clips whose rights_cleared flag is not yet True. Off by default —
    # only rights-cleared clips are servable in production.
    first_person_serve_unregistered: bool = False
    # Reorder integrity-verified clips with the chat path's cross-encoder before
    # the top clip is chosen. OFF until an offline A/B on the pinned eval set wins;
    # confidence stays dense cosine so the calibration contract is unchanged.
    first_person_rerank_enabled: bool = False
    # Step-4d LLM clip reranker — selection-only (zero text generation), 2.5 s
    # budget, falls back to cosine on any failure. Distinct from
    # first_person_rerank_enabled (cross-encoder). OFF by default. Declared
    # 2026-10-03 (D1 §6.3): previously read via getattr(settings, ..., False)
    # with no Settings field — a dead feature switch failing
    # test_settings_guards::test_getattr_names_are_declared.
    first_person_llm_rerank_enabled: bool = True
    # HyDE (Hypothetical Document Embeddings) for first-person retrieval path.
    # When enabled, a short hypothetical answer is generated for the query and
    # embedded alongside the original query for richer Qdrant search.
    # Flow (sequential): generate hypothetical text → embed (HyDE+query) →
    # pass the HyDE embedding to pipeline.execute() for retrieval only; the
    # original-query embedding is always kept for cosine confidence scoring so
    # the calibration contract is preserved.
    # Fail-open: timeout/error falls back to the original retrieval_query.
    # 2026-10-26: declared for latency-optimisation + quality improvement sweep.
    # 2026-11-17: ON by default to bridge situational seeker vocabulary into EKAM spiritual terminology.
    first_person_hyde_enabled: bool = True
    first_person_hyde_timeout_s: float = 2.5
    # Personal-KG retrieval signal (owner decision 2026-12-10): consented seekers' ontology concept
    # labels (never memory text) lightly blend into the retrieval embedding only; gates keep the
    # original question. OFF until a graded comparison shows it helps (dormant-module rule).
    personal_kg_retrieval_signal_enabled: bool = False
    # Startup retrieval canary (app/fp_startup_canary.py): right after the app reports ready, a
    # separate task runs the first-person retrieval path once (real embed, context-store
    # retrieval, candidate expansion, graph sizing; no LLM call) so lazy initialisation is paid
    # at boot, not by the first seeker. Failure or timeout logs and never affects readiness.
    startup_retrieval_canary_enabled: bool = True
    startup_retrieval_canary_timeout_s: float = 60.0
    # Quarantine clips whose verbatim text has no sentence end or opens on orphan
    # punctuation (ingest.verbatim.boundaries). OFF: on 2026-09-28 it would have
    # removed 59% of first_person_v2 and 68% of v5. Enable only with a
    # boundary-snapped collection (B2, first_person_v6+).
    first_person_boundary_guard_enabled: bool = False
    # Content quality gate for served clips — zero LLM calls (regex + word-count
    # heuristics; see _passes_content_quality_gate in services/
    # first_person_pipeline.py). Declared 2026-10-03 (D1 §6.3).
    # ON by default since 2026-10-07 (WP6): the gate only drops a clip (returns
    # a bool, never writes verbatim_text or transcript_hash), and the pipeline
    # already forced it on for first_person_v6/v7 — so the old False default only
    # disagreed with what the default collection actually served. Dropping a
    # clip moves toward abstention, never toward unverified text.
    # Tests: tests/test_fp_serve_quality_2026_10_07.py.
    first_person_content_quality_gate_enabled: bool = True
    first_person_require_speaker_verified: bool = False
    # Conditionally prefetch question_dense vector lane in hybrid search.
    # Off by default until question embeddings are completely distinct from passages.
    first_person_question_dense_enabled: bool = False
    first_person_continuous_layout_enabled: bool = False
    first_person_facet_split_enabled: bool = True
    first_person_compound_direct_serving_enabled: bool = True
    first_person_framing_enabled: bool = False
    first_person_rerank_none_abstain_enabled: bool = False
    first_person_speculative_parallelism_enabled: bool = False
    first_person_cross_encoder_min_score: float = 0.30
    # Parent/child context harness (domain/first_person_context.py +
    # services/first_person_context_harness.py). OFF: the fp-context-v1
    # collections and their payload indexes do not exist yet, so enabling this
    # against first_person_v9 would serve nothing. Activation is a separate
    # release with the promotion evidence required by
    # docs/plans/FIRST_PERSON_CONTEXT_HARNESS_AND_TAGGING_PLAN_2026-10-20.md (phase E).
    first_person_context_harness_enabled: bool = False
    # Parallelise per-context harness evaluation across a ThreadPoolExecutor so
    # relevance scorer calls for N contexts run concurrently. Wall-clock cost
    # drops from N × scorer_latency to ≈ max(scorer_latency). Fail-open: any
    # exception from a context worker is logged and that context is skipped.
    # Env: FIRST_PERSON_HARNESS_PARALLEL_ENABLED.
    first_person_harness_parallel_enabled: bool = True
    # Read-only shadow evaluation is independent of active harness serving.
    # It runs only when explicitly enabled and never changes response/cache/safety.
    first_person_context_shadow_enabled: bool = False
    # The fp-context-v1 collection (single source of truth for the v10 context path).
    # Naming it does not enable anything: serving needs the owner flag
    # first_person_context_harness_enabled, shadow reads need their own flag.
    first_person_context_collection: str = ""
    # v10-only serving: when True (and the context harness is on) a question the
    # harness cannot answer abstains instead of falling through to the legacy store.
    first_person_context_terminal_enabled: bool = False
    # Adaptive 2-Try Feedback Loop: when Try 1 yields zero passing direct clips,
    # invoke SpiritualConceptExpansion to retrieve secondary candidate contexts.
    # Additive and off by default per Invariant 3; enable per environment.
    first_person_adaptive_try2_enabled: bool = False
    # A-32: the declared serving posture. "v10_only" requires harness + terminal on and
    # both slots on first_person_v10; "v8_bridge" requires both flags off. A mismatch
    # stops startup (services/first_person_serving_contract.assert_startup_safe).
    # "" = undeclared: unchanged behaviour, plus a production startup warning.
    first_person_serving_posture: Literal[
        "", "v10_only", "v12_shadow", "v13_shadow", "v8_bridge"
    ] = ""
    # Admin video-approval page (services/first_person_video_decisions.py).
    # Directory for the human per-video decisions + audit log; empty uses
    # <backend>/data/fp_video_decisions (/app/data is the persisted Docker volume).
    # Env: FIRST_PERSON_VIDEO_DECISIONS_DIR.
    first_person_video_decisions_dir: str = ""
    # Directory for corpus_publication_manifest_<corpus>.json. Empty means the repo's
    # audits/manifests. Point it at a volume shared by the ingest worker and the
    # backend, or at a temp dir in tests.
    corpus_publication_manifest_dir: str = ""
    # Served-answer length window (words). Below the floor a clip is a fragment (graded
    # fragments had 21-22 words, the shortest showable clip 23); above the cap it is several
    # topics run together (318 words, not showable). Measured 2026-10-31, one small sample.
    first_person_min_answer_words: int = 23
    first_person_max_answer_words: int = 300
    # Optional CSV of every known video (channel, title, v10 counts) so the page can list
    # videos that are not in v10. Empty uses config/first_person_video_inventory.csv.
    # Env: FIRST_PERSON_VIDEO_INVENTORY_PATH.
    first_person_video_inventory_path: str = ""
    # Maximum child spans concatenated for one parent-context answer
    # (harness policy max_context_spans). Bounded so a long parent unit can
    # never turn into a wall of text on the chat surface.
    first_person_context_max_spans: int = 3
    # Candidate parent units retrieved for harness evaluation (0 = use max_clips default)
    first_person_context_candidate_limit: int = 16
    # Maximum candidate parent contexts adjudicated by the LLM judge/relevance scorer per turn.
    # Enforces hard bounding against unbounded fan-out / 80-call stalls. Target: sub-10s SLA.
    first_person_max_evaluated_contexts: int = 4
    # Hard elapsed time budget (seconds) from turn start after which Try 2 is skipped.
    first_person_try2_budget_ceiling_s: float = 7.5
    # Fast SLA timeout for LLM extractive boundary smoothing and multi-clip weaving (< 2.5s)
    polish_and_weave_timeout_s: float = 2.5
    # Fast SLA reflection mode: skips redundant CPU-heavy embedding in reflect_on_answer (< 10ms)
    reflection_fast_mode_enabled: bool = False
    # Enable sparse RRF fusion in context retrieval. Default True (2026-11-10, SOTA plan WS2):
    # the live fp-context collection carries a named ``passage_sparse`` vector, and named
    # doctrinal terms ("Four Sacred Secrets", "Soul Sync", "Ananya") are lexical, not
    # semantic, matches — dense-only retrieval scored 0/20 on those suites. The store
    # degrades to dense-only by itself when a collection has no sparse vector or the
    # query yields no sparse weights, so this remains fail-open.
    first_person_context_use_sparse: bool = True
    # Reported corpus version for a served/abstained first-person turn (C8): route
    # metadata carries ``corpus_version`` so served-share can be attributed per corpus.
    # Empty means "read it off the retrieval result"; this setting only overrides when
    # the result carries none. Never guessed (X40: no synthesized provenance).
    # Read by first_person_bridge via getattr, so it must stay declared (once) here.
    first_person_corpus_version: str = ""
    # Maximum combined word count for a context-harness answer (sum of all spans).
    # Distinct from first_person_max_answer_words (single-clip legacy path).
    # 600 words: a 5-6 minute discourse excerpt, enough to cover a full teaching
    # arc without overflowing a chat surface. Measured 2026-11-10 on v10 corpus.
    first_person_max_context_words: int = 600
    first_person_context_min_answer_words: int = 18
    # Optional temporal quality adjustment for fp-context retrieval ranking.
    # Disabled until a reviewed calibration demonstrates that the adjustment
    # improves held-out serving quality without changing evidence eligibility.
    first_person_context_temporal_quality_enabled: bool = False
    # Serve only spans that carry a recorded voice_verification_method. OFF (default): a bare
    # speaker_verified flag still serves and the citation shows "unverified". ON: those spans
    # are not served at all. Graded 2026-10-31: 13 of 33 served clips had a bare flag, and the
    # proposed hard gate H2 allows none. Turning it on costs coverage; the owner decides.
    first_person_require_voice_method: bool = False
    # --- In-ingest speaker gate (windowed ECAPA v1, 2026-11-17) ---
    # Scores every teacher-attributed span of an incoming video (YouTube submit or
    # file upload) with the windowed ECAPA method and stamps the same provenance a
    # rebuilt span carries. ON by default: a span written without this gate can only
    # ever be `pending_voice_check`, and the upload path used to write no speaker
    # evidence at all. It fails closed — if the model, calibration or references are
    # missing the gate logs DISARMED at boot and stamps nothing verified.
    speaker_gate_enabled: bool = True
    # Path to references.npz (pinned ECAPA guru references). Empty = the default
    # ~/mukthiguru_attribution_data/phase2_references_2026-10-30/references.npz.
    speaker_gate_references_path: str = ""
    # Path to windowed_ecapa_calibration.json. Empty = $WINDOWED_ECAPA_CALIBRATION_PATH
    # then backend/config/windowed_ecapa_calibration.json.
    speaker_gate_calibration_path: str = ""
    # SpeechBrain model cache. Empty uses the process default HF cache.
    speaker_gate_model_cache: str = ""
    # Cost ceiling per source: only this many gateable spans are scored; the rest are
    # stamped pending_voice_check (never verified). 0 disables scoring entirely.
    speaker_gate_max_spans_per_source: int = 60
    # Directory holding archived ``<video_id>.wav`` (16 kHz mono) for submitted YouTube
    # videos. The upload path passes its own temp WAV, so this is only needed for the
    # URL path. Empty = no archive lookup, spans stay pending_voice_check.
    speaker_gate_audio_dir: str = ""
    # Phase D8: optional structured span selector. OFF: the only thing it may
    # return is span IDs drawn from retrieved clips; every other field in the
    # reply (prose, answer, explanation) is ignored. An unknown ID or malformed
    # reply falls back to the deterministic retrieval order.
    first_person_context_selector_enabled: bool = False
    # Optional selector model override; empty uses the provider default.
    first_person_context_selector_model: str = ""
    # --- FP-primary posture (2026-10-27) ---
    # When True, a first-person hit is terminal: a direct answer serves the clip,
    # and a weak_match serves the clip under the honest related label, but the
    # generating graph never runs for a topic the corpus covers. This is the
    # posture an owner sets to keep first-person primary; it does NOT weaken any
    # gate (relevance minimum, integrity, boundary, output rail all still apply)
    # and it never overrides first_person_llm_fallback_enabled for declines.
    # False restores the pre-2026-10-27 fall-through behaviour.
    first_person_primary_mode: bool = True
    # RAG-2 context enrichment window for the fp-context harness path. When True,
    # each retrieved parent context is re-hydrated to the whole parent unit
    # (bounded downstream by first_person_context_max_spans) so the harness can
    # see the predecessor span that carries an antecedent ("this truth", "it").
    # Without it a single-span window can only serve text already inside the
    # truncated retrieval window. Costs one extra scroll per parent per request;
    # OFF by default until measured (master plan RAG-2).
    first_person_enrichment_window_enabled: bool = False
    # Hard timeout (seconds) for one enrichment-window re-hydration. Fail-open:
    # a slow parent read keeps the retrieved span instead of delaying the answer
    # (the window is an addition, never a reason to wait — same policy as the
    # graph-expansion timeout below).
    first_person_enrichment_window_timeout_s: float = 1.5
    # T3 graph-guided candidate expansion. When True, ontology-neighbor concepts
    # for the query are used to run one additional payload-filtered context
    # retrieval over spans already tagged with those concepts. The extra pool is
    # appended AFTER the vector results and still passes every harness gate, so
    # this is additive only. OFF by default; it is never LLM generation.
    first_person_graph_expansion_enabled: bool = False
    # OPEN-ENG-29: when True, every span about to be served is re-mapped through
    # services.first_person_canonical_adapter against its active canonical
    # registry row (scoped), so it carries the registry source_id/tenant/corpus.
    # Fails CLOSED (context rejected) on any mismatch or missing record. OFF by
    # default: serving is byte-identical to today with the flag off.
    first_person_canonical_adapter_enabled: bool = False
    # Maximum ontology neighbours requested from the graph per query.
    first_person_graph_expansion_max_neighbors: int = 8
    # Hard timeout (seconds) for the graph expansion lookup. Fail-open: a slow or
    # unavailable graph adds nothing rather than delaying the answer.
    first_person_graph_expansion_timeout_s: float = 1.5
    # OKF concept expansion (2026-11-10, SOTA plan WS7 / Component 3). When True, the
    # query dense vector is matched against the curated `memory/okf/compiled.json`
    # doctrine matrix (mtime-cached ndarray, ~0.04 ms, zero network) and every matched
    # entry's canonical tags/title becomes one ADDITIONAL filtered retrieval pass. The
    # extra parents are appended AFTER the vector results and still pass every harness
    # gate, so this is additive only and never LLM generation (serving invariant #3).
    # OFF by default for the same reason the other two expansion features are.
    first_person_okf_expansion_enabled: bool = False
    # Ceiling on distinct concept terms one query may contribute.
    first_person_okf_expansion_max_concepts: int = 8
    # Cosine floor for an OKF entry to count as a concept match. 0.40 was measured on
    # fp-context-v1 queries: below it, unrelated doctrine (e.g. event announcements) leaks in.
    first_person_okf_expansion_min_similarity: float = 0.40
    # Cross-video diversity cap for the harness candidate pool (2026-11-10, SOTA plan
    # Component 4). When True, the retrieved pool is capped at
    # `first_person_cross_video_max_per_video` parents per video_id with MMR ordering, so
    # one long discourse cannot occupy every candidate slot. Candidates already retrieved
    # for a new video are never dropped; only a duplicate beyond the cap is deferred to the
    # tail. OFF by default; a no-op pass-through for the same list otherwise.
    first_person_cross_video_diversity_enabled: bool = False
    # Maximum parents one video may contribute inside the candidate pool (>=1).
    first_person_cross_video_max_per_video: int = Field(default=2, ge=1)
    # MMR trade-off: 1.0 = relevance only, 0.0 = maximum diversity.
    first_person_cross_video_mmr_lambda: float = Field(default=0.7, ge=0.0, le=1.0)
    # --- Phase-5 TeachingUnit graph expansion (2026-11-03) ---
    # When True, span-level TU graph neighbours are appended AFTER the vector
    # and concept-expansion results. The TU graph must be built offline first
    # via scripts/ops/build_teaching_unit_graph.py. OFF by default everywhere.
    first_person_teaching_unit_graph_enabled: bool = False
    # --- Memgraph-Driven Dynamic Harness Sizing & Quantized Cascade (2026-11-25) ---
    first_person_memgraph_sizing_enabled: bool = True
    first_person_memgraph_sizing_min_k: int = 3
    first_person_memgraph_sizing_max_k: int = 12
    first_person_memgraph_sizing_timeout_ms: float = 25.0
    rag_stage1_candidate_pool: int = 40
    rag_quantized_reranker_enabled: bool = True
    # Local editorial set selection over already-gated fp-context parents.
    # The pipeline additionally requires IS_PRODUCTION=false and the context
    # harness flag; default off and never activates graph expansion or synthesis.
    first_person_editorial_set_selection_enabled: bool = False
    # --- Owner-only local review candidate preview (2026-10-22) ---
    # A file-backed, LOCAL-ONLY preview of the Phase-4 `local_review_candidate`
    # tier. It reads the immutable candidate manifests directly: no Qdrant
    # read, no Qdrant write, no alias, no Redis, no LLM-authored teaching text.
    # It refuses to run in production (see app/api/first_person_local_review.py)
    # and it refuses to start when any pinned artifact is missing or stale.
    first_person_local_review_enabled: bool = False
    # Path to the local-review contract (backend/config/first_person_local_review.json
    # by default). It pins every artifact by sha256.
    first_person_local_review_contract_path: str = ""
    # Repository root the pinned artifact paths are relative to. Empty = derive
    # it from the contract file's location.
    first_person_local_review_root: str = ""
    # Path to the B4 serving-contract declaration
    # (backend/config/first_person_serving_contract.json by default). It records,
    # per collection, its payload schema, role, corpus version, required payload
    # fields and evidence policy. Env: FIRST_PERSON_SERVING_CONTRACT_PATH.
    first_person_serving_contract_path: str = ""
    general_rag_multipart_subquery_cap_enabled: bool = False
    # Non-English questions are translated to English (the transcripts' language)
    # before embedding, and each served quote gets an optional gloss in the
    # seeker's language. The verbatim text itself is never replaced.
    first_person_translation_timeout_s: float = 8.0
    # When true, FirstPersonBridgeStage normalizes non-English / non-Latin
    # (and Indic/mixed-script Latin) retrieval queries to English before first-person
    # retrieval/HyDE/relevance scoring if upstream translation left them raw.
    # Enabled by default; set FIRST_PERSON_QUERY_TRANSLATION_ENABLED=false to roll back.
    first_person_query_translation_enabled: bool = True
    # Kill-switch for the chat-side verbatim bridge
    # (app/pipeline/stages/first_person_bridge.py). When true,
    # build_default_pipeline() registers FirstPersonBridgeStage between
    # BoundedComparisonShortCircuitStage and GraphStage so a calibrated
    # first-person direct answer can short-circuit main chat. FIRST_PERSON_CHAT_BRIDGE_ENABLED=false
    # removes the stage from the chain entirely — byte-identical pre-bridge
    # chat behavior, no rebuild (rollback runbook in Task 5 of the plan).
    first_person_chat_bridge_enabled: bool = True
    # Kill-switch for the answerability gate (plan REVISION 2026-09-30,
    # .claude/tasks/abstention_gate_and_index_hygiene_plan.md). When true, the
    # pipeline asks an LLM to classify the QUESTION only ("can the recorded
    # teachings answer it? YES/NO") before committing is_direct=true; NO /
    # indeterminate / no llm_service all serve the honest abstention (zero
    # citations). false = exact pre-change behavior (byte-compatible cache keys,
    # no LLM call) — this flag IS the P0 abstention fix and its rollback switch.
    first_person_answerability_check_enabled: bool = True
    # Grounded general-graph fallback is enabled by default when there is no
    # sufficiently relevant verified teacher clip. The direct first-person
    # route remains preferred; its verbatim/answerability/rights gates are
    # unchanged. Set FIRST_PERSON_LLM_FALLBACK_ENABLED=false to restore the
    # first-person-only abstention posture. Safety/crisis and guided-practice
    # carve-outs continue to use their dedicated stages.
    # Speculative LLM drafting (app/generation/speculative_stream.py). OFF: the product serves
    # the teachers' verbatim clip or a static abstain, never generated teaching (CLAUDE.md
    # first-person invariants 1, 15, 21). Nothing on the request path calls it; the flag is
    # read at the orchestrator's only entry point so enabling it later is an explicit act.
    # Env: SPECULATIVE_GENERATION_ENABLED.
    speculative_generation_enabled: bool = False
    # Isolated media sandbox (design 2026-12-05 s2). Read at require_isolated_media_processing(),
    # the one gate every ffprobe/ffmpeg decode passes through. False keeps the old hard refusal of
    # video upload and local-WAV ingestion; True routes every decode through the network-less
    # sandbox container and never falls back to in-process ffmpeg. Env: MEDIA_SANDBOX_ENABLED
    # (plus MEDIA_SANDBOX_INBOX_DIR / MEDIA_SANDBOX_OUTBOX_DIR, read by the client factory).
    media_sandbox_enabled: bool = False
    media_sandbox_inbox_dir: str = ""
    media_sandbox_outbox_dir: str = ""
    # Egress gateway attestation (design 2026-12-05 s1.6). Empty role/URL = not isolated, so
    # every remote fetch refuses (fail closed). Env: EGRESS_ROLE, EGRESS_GATEWAY_URL,
    # EGRESS_ATTESTATION_TTL_S (0 disables the positive-result cache).
    egress_role: str = ""
    egress_gateway_url: str = ""
    egress_attestation_ttl_s: float = Field(default=60.0, ge=0)
    first_person_llm_fallback_enabled: bool = False
    # Mode 2 Grounded Synthesis (2026-11-23): when True and first_person_llm_fallback_enabled
    # is True, eligible speech spans from FirstPersonBridgeStage may be synthesized with
    # minimal connective prose by LangGraph. When False (default), the product serves only
    # verbatim clips or honest static abstentions; no generated teaching prose is produced.
    first_person_grounded_synthesis_enabled: bool = False
    # T6-02 / MEM-002 / D-PM4: Server-side authoritative seen-clip tracking.
    # When False (default), first-person retrieval does not query server-side seen-clip
    # state, preserving byte-for-byte legacy behavior. When True, queries namespaced
    # server-side store to avoid serving recently seen clips to returning seekers.
    first_person_server_seen_clips_enabled: bool = False
    # 2026-11-26: consent-gated, observational seeker comprehension signal recording
    # (services/seeker/consent.py). Enabled 2026-12-10; never alters the served answer.
    seeker_comprehension_recovery_enabled: bool = True
    # 2026-11-19 serve-rate work (battery: conversation turns 9/32). All default off; each
    # is read at its call site and fingerprinted in the serving policy.
    # Meta follow-ups ("shorter", "an example", "explain more", "the second one") retrieve
    # and score against the PRIOR user turn. Deterministic, no LLM. Bridge only.
    first_person_meta_followup_enabled: bool = False
    # Explicit topic-shift markers ("Unrelated, what is karma?", "New question: ...") are
    # dropped before retrieval so the marker never joins the previous topic, and history is
    # never prepended. Split out of first_person_meta_followup_enabled (2026-11-22): a
    # mis-serve protection must not depend on whether the meta lane has been measured.
    # False preserves the pre-split live behaviour exactly; enabling it alone never turns a
    # meta follow-up on, and it bypasses the shared exact cache like any resolved turn.
    first_person_topic_shift_enabled: bool = False
    # Relevance scorer asks for exactly N scores: a per-call JSON schema with required
    # keys clip_1..clip_N (JSON path) or a length-N example (comma path). The strict
    # count check is unchanged; a miscount stays indeterminate.
    first_person_relevance_exact_n_enabled: bool = False
    # One extra judge call per served clip: SUFFICIENT/INSUFFICIENT for (question, clip).
    # Anything but an exact SUFFICIENT abstains (joint_insufficient / joint_sufficiency_indeterminate).
    first_person_joint_sufficiency_enabled: bool = False
    # Harness honours memory_signals (seen videos/clips) by trying unseen contexts first,
    # as the legacy path already does. Reorder only; every gate still runs.
    first_person_context_seen_rerank_enabled: bool = False
    # Start the question-only answerability gate concurrently with HyDE/embedding/retrieval
    # instead of after retrieval. Same call, same verdict; only its start time moves.
    first_person_answerability_prefetch_enabled: bool = False
    # Multi-part questions: split deterministically into at most 2 parts, serve each part
    # through the full gate chain in parallel, combine only served parts. Cost: one
    # gate chain per part, only for multi-part questions.
    first_person_multipart_enabled: bool = False
    # Owner decision 2026-10-11 (ADR-FP-1): with no calibration profile every answer is
    # weak_match. When True the bridge serves the (answerability-gated) weak_match clip,
    # labelled "Related, not a direct answer", instead of declining. RP-A4/QBUG-2
    # (2026-10-13): default True, matching the served posture.
    # Note: this flag only takes effect when first_person_primary_mode is True; if
    # primary_mode is False, weak matches are never served regardless of this setting.
    first_person_serve_weak_match: bool = True
    # 2026-11-19: Uncertain completeness classification → weak_match serving (not hard abstain).
    # Spans with completeness_status=UNCERTAIN are genuine teachings whose boundary was
    # ambiguous at ingest time — not structurally incomplete clips. The harness now routes
    # them as SERVE_RELATED_NOT_DIRECT (weak_match) instead of abstaining.
    # Mirrors boundary_uncertain → _related() pattern. Future-proof: any newly ingested
    # video tagged "uncertain" by the boundary detector also surfaces via weak_match.
    # Toggle off via FIRST_PERSON_ALLOW_UNCERTAIN_COMPLETENESS=false if needed.
    first_person_allow_uncertain_completeness: bool = True
    # Owner decision 2026-10-19 (measured defect, additively fixed): MODERATE distress no
    # longer suppresses the clip. `assess_distress()` rates 15 of 150 benign on-topic
    # questions MODERATE on a SINGLE emotion keyword ("fear", "anxiety", "broken", "angry",
    # ...) — e.g. "Can meditation help with anxiety?" — so the bridge declined and the
    # seeker got the scripted compassion template instead of the teacher's clip; 14 of
    # those 15 had matching clips in the collection. True = keep the compassion framing AND
    # serve the clip the normal path would have served, through the same gates
    # (relevance minimum, integrity, boundary, output rail) and under the same honest
    # weak-match label. SEVERE/CRISIS are unchanged: a full decline, no clip, ever.
    # Off by default: nothing changes until an owner sets it (production-safe flip).
    first_person_distress_serve_clip_enabled: bool = False
    # A25 (2026-10-19, measured defect): a live sweep of 150 benign on-topic gold
    # questions served a teacher clip for only 24 (16%); 107 abstained, dominated by
    # relevance_below_min (65) and answerability_withheld (43). When True, an abstain
    # whose candidates were integrity-verified but scored below the relevance minimum
    # additionally carries `route_metadata.related_clips` — bounded, explicitly marked
    # related / not an answer, each with the full-talk URL and a deterministic topic
    # list — so the abstain screen can offer the closest related clips instead of
    # nothing. Out-of-scope / blocked / crisis turns (answerability_withheld,
    # topic_blocked, crisis_redirect) and every safety lane still abstain with nothing.
    # Enabled by default since 2026-11-24 (086feef2): abstain payload carries bounded
    # related clips on integrity-verified below-min turns. Env: FIRST_PERSON_ABSTAIN_RELATED_CLIPS_ENABLED.
    first_person_abstain_related_clips_enabled: bool = True
    # 2026-10-11 quality gates (Opus judge: 10/24 served clips were not worth showing).
    # Relevance: LLM scores (question, clip) 0-3 per candidate, never prose; serve the best
    # clip scoring >= min_score or abstain (fail closed). Standalone: deterministic backstop
    # rejecting clips that end/start mid-thought or announce a one-off event.
    first_person_relevance_gate_enabled: bool = True
    # Owner decision 2026-11-25: restored to 2 (SOTA plan WS3, weak_match band).
    # The 2026-11-16 revert to 3 is itself reverted after audit confirmed it over-filters.
    first_person_relevance_min_score: int = (
        3  # raised from 2: score=2 clips are weak matches not direct answers
    )
    # Optional stronger model for the relevance scorer ONLY (one ~24-token reply per query);
    # empty = the provider's default generation model. 2026-10-11: the default model rated
    # same-theme clips 3/3, so precision was poor.
    first_person_relevance_model: str = ""
    # Opt-in OpenRouter provider pinning for the first-person gate calls ONLY (relevance
    # scorer, joint sufficiency, answerability, evidence/comparative judge). One model id is
    # served by OpenRouter endpoints at different precisions (fp4 to bf16), so an unpinned
    # score can change with the routed endpoint. Defaults (empty / false / None) add nothing
    # to the request and nothing to the exact-cache fingerprint. Field names follow
    # openrouter.ai/docs/guides/routing/provider-selection (read 2026-11-28):
    # only, quantizations, require_parameters, zdr, allow_fallbacks. Lists accept JSON or
    # comma-separated text. One pin set covers every gate call, including the 8B answerability
    # call: a pin with no matching endpoint makes that call fail, and the turn abstains.
    first_person_scorer_provider_only: Annotated[list[str], NoDecode] = []
    first_person_scorer_quantizations: Annotated[list[str], NoDecode] = []
    first_person_scorer_require_parameters: bool = False
    first_person_scorer_zdr: bool = False
    first_person_scorer_allow_fallbacks: Optional[bool] = None
    # Pins may only TIGHTEN the global provider policy (see validate_scorer_pins_tighten_policy).
    # A malformed pin value is a deliberate boot-time ValidationError: a failed boot fails the
    # Railway deploy and the previous container keeps serving. Do not soften it into a fallback.
    # Timeout in seconds for the first-person LLM relevance scorer. 25s accommodates reasoning models and provider latency jitter.
    first_person_relevance_timeout_s: float = 25.0
    # Attempts per context for the relevance scorer (1 = no retry). 2 (2026-11-10): a
    # provider latency spike turned a whole turn into "I couldn't finish checking the
    # teachings" because one context's scorer call crossed the deadline and an
    # indeterminate verdict blocks every later context (sequential contract). The
    # scorer is a read-only digit question, so one repeat is safe and cheap; the
    # verdict stays fail-closed when both attempts fail. A repeat only happens when the
    # failed attempt died fast (under half of first_person_relevance_timeout_s): a call
    # that burned the whole deadline is congestion, and retrying it doubled a live 15 s
    # stall to 31.4 s (2026-11-11).
    first_person_relevance_max_attempts: int = Field(default=2, ge=1, le=3)
    # Path to a JSON list of approved clip point_ids (ids only, no transcript text). When set, ONLY those
    # clips can be served; a missing/unreadable file serves nothing (fail closed). Empty = off.
    first_person_quality_allowlist_path: str = ""
    # Path to a JSON list of quarantined clip point_ids (ids only, no transcript text).
    # Quarantine wins over the allowlist; a missing/unreadable file serves nothing (fail
    # closed). Empty = off. Re-read on mtime change, so pulling a bad clip needs no
    # redeploy (T-B12 faculty quarantine). Env: FIRST_PERSON_QUALITY_BLOCKLIST_PATH.
    first_person_quality_blocklist_path: str = ""
    first_person_standalone_gate_enabled: bool = True
    # Serve a second, separately labelled quote when another top candidate from a DIFFERENT video also
    # reaches the relevance minimum (weak-match answers only). Verbatim, never merged. Off until reviewed.
    first_person_second_quote_enabled: bool = False
    # Longest clip the content-quality gate will serve, in seconds (0 = no cap). v8 has 134 of
    # 1,801 clips over 120 s (max 180 s): too long to read as one answer and likely to start or end
    # mid-argument. Env: FIRST_PERSON_MAX_CLIP_SECONDS.
    first_person_max_clip_seconds: float = Field(default=120.0, ge=0.0)

    # --- Distress / Serene Mind safety dials ---
    semantic_distress_threshold: float = Field(default=0.72, ge=0.0, le=1.0)
    # Count of recent turns with distress_score > semantic_distress_history_score_threshold
    # required before persistent-distress escalation.
    semantic_distress_history_score_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    # Number of recent turns scanned for persistent distress escalation.
    semantic_distress_rolling_window: int = Field(default=5, gt=0)
    # Minimum distressed-turn count within rolling_window to escalate to SEVERE.
    semantic_distress_escalation_count: int = Field(default=3, gt=0)
    # Fraction of recent proactive-distress turns that must be distressed to trigger a nudge.
    proactive_distress_frequency_threshold: float = Field(default=0.6, ge=0.0, le=1.0)

    # --- Ontology soft-gate validation ---
    ontology_confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    # Minimum fraction of extracted facts supported by Neo4j for is_valid=True.
    ontology_validity_confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)

    # --- Web search result guardrails ---
    web_search_result_min_score: float = Field(default=0.6, ge=0.0, le=1.0)

    # --- RAPTOR summary faithfulness gate ---
    raptor_summary_faithfulness_floor: float = Field(default=0.35, ge=0.0, le=1.0)

    # --- Feature Flags & Memory Layer ---
    feature_memory_enabled: bool = True
    # NOT a duplicate of `memory_write` below, despite the near-identical name.
    # The two gate DIFFERENT storage planes and neither can be deleted without
    # changing behaviour (checked 2026-09-14):
    #   feature_memory_write -> memory_outbox -> Celery drain_memory_outbox ->
    #       memory_service + episodic_memory_service       (legacy/episodic plane)
    #   memory_write         -> extractor/judge/resolver -> canonical_memories
    #                                                       (canonical plane)
    # Collapsing onto one flag would either switch the legacy outbox ON for
    # everyone or switch canonical extraction OFF for everyone. They merge when
    # the planes merge — which is exactly what the opt-in note below is waiting
    # for. Guarded by tests/test_settings_guards.py.
    feature_memory_write: bool = (
        False  # Explicit opt-in until single-memory-plane consent proof exists.
    )
    # Declared for F2's getattr fallbacks in rag/memory.py (settings-guard
    # requires every getattr name to exist on Settings; defaults mirror
    # _MEMORY_SKIP_INTENTS_DEFAULT / _MEMORY_TOKEN_BUDGET_DEFAULT there).
    memory_skip_intents: tuple = ("doctrine_lookup", "casual")
    memory_token_budget: int = 830
    memory_background_task_timeout_seconds: int = 30

    # --- WhatsApp Channel & Meta Cloud API ---
    whatsapp_enabled: bool = True
    meta_app_id: str = ""
    meta_app_secret: str = ""
    meta_verify_token: str = ""
    meta_access_token: str = ""
    meta_phone_number_id: str = ""
    meta_phone_number: str = ""
    meta_graph_version: str = "v21.0"
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from: str = ""
    backend_internal_url: str = "http://127.0.0.1:8000"
    whatsapp_link_base_url: str = "https://askmukthiguru.com"
    whatsapp_link_expiry_minutes: int = 15

    # --- Semantic Model Router (embedding-based classification, zero-LLM) ---
    # Trust the semantic router's tier when its confidence exceeds this; below it,
    # routing defaults to the expensive "standard" path (orchestrator_utils.py:254).
    # Lowered 0.65→0.55 so borderline queries use the router's (often "fast") tier
    # instead of the slow default — the logs showed many 0.5x-confidence queries
    # falling through to standard. This is a latency/quality knob: validate against
    # the 255-q benchmark and raise back toward 0.65 if doctrine/quality regresses.
    semantic_router_confidence_threshold: float = 0.55
    semantic_router_shadow_mode: bool = False  # If True, run semantic router alongside heuristic but return heuristic result (for A/B comparison)

    # --- Safety Limits ---
    chat_history_max_messages: int = 20  # Cap conversation context to prevent OOM/timeouts
    max_input_length: int = 2000  # Max user message length in characters

    # --- Chat History Compaction ---
    chat_history_compaction_threshold: int = 8000  # Total chars before summarization triggers
    chat_history_compaction_target: int = 2000  # Target summary length in chars

    # --- Guardrails ---
    # Provider: "nemo" (NeMo Guardrails), "lightweight" (regex-based), "llama_guard" (Llama Guard 3 1B + Rejection Classifier), "rejection_classifier", "disabled"
    guardrails_provider: str = "nemo"  # Falls back to lightweight if provider unavailable
    guardrails_llama_guard_openrouter_enabled: bool = True
    guardrails_llama_guard_model: str = "meta-llama/llama-guard-3-8b"
    # CRIT-5: message-level language detection + translate-to-EN before EN
    # guardrail regexes, so an EN-preferred user typing in a non-EN script
    # gets the same injection/crisis protection. Gates three call sites:
    # InputGuardrailStage (pipeline), kg.py (admin KG query), srs_service.py
    # (flashcard content). Rollback = set False (restores raw-text scan at all
    # three sites; srs guardrail reverts to its prior latent-dead-code state).
    multilingual_guardrails: bool = True
    # Owner directive 2026-11-23: Relationship safety boundary boilerplate
    # ("If anyone in this relationship hurts, threatens or controls you...")
    # should NOT be appended to spiritual inquiries about relationship healing.
    # Keep False by default. Genuine abuse/violence is caught by domestic_abuse_safety.
    relationship_safety_boundary_enabled: bool = False

    # --- OpenRouter (free tier for simple queries) ---
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_fast_model: str = "meta-llama/llama-3.1-8b-instruct"
    openrouter_generation_model: str = "meta-llama/llama-3.3-70b-instruct"
    openrouter_generation_model_fallback: str = "deepseek/deepseek-chat"
    openrouter_classify_model: str = "meta-llama/llama-3.1-8b-instruct"
    openrouter_rpm_limit: int = 120
    # L-LLM-429-RETRY-1: bounded in-place retries on an OpenRouter 429 before degrading.
    openrouter_rate_limit_retries: int = 2
    openrouter_rate_limit_retry_max_wait_s: float = 8.0
    # Versioned server-side OpenRouter policy; pinned IDs keep benchmark evidence reproducible.
    openrouter_policy_id: str = "deepseek-budget-v1"
    # Comma-separated, pinned model ids added to the enforced allow-list (owner-approved, 2026-10-11).
    openrouter_extra_allowed_models: str = ""
    # Optional comma-separated provider order; empty accepts only privacy-compliant routing.
    openrouter_allowed_providers: str = ""
    # Optional provider-routing experiment. Empty sort preserves OpenRouter's
    # normal load balancing; latency/throughput sorting is server-side only.
    # "throughput" (tok/sec during generation, not TTFT) -- deepseek/deepseek-chat
    # runs on 16+ OpenRouter-aggregated upstream providers with a measured
    # 4-57 tok/s spread (OpenRouter's own provider-performance data, fetched
    # 2026-09-17). generate_answer's own live logs show the exact symptom:
    # two same-prefix calls seconds apart at 7.4s (~37 tok/s) vs 19.9s
    # (~15 tok/s) for near-identical completion length -- provider selection,
    # not model or prompt size, is the dominant latency variable here.
    openrouter_provider_sort: str = "throughput"
    openrouter_provider_partition: str = "model"
    openrouter_preferred_max_latency_p90: float = Field(default=0.0, ge=0.0, le=300.0)
    # Floor out the slowest commodity hosts (OpenRouter's own "Recipe 2":
    # combine a sort with a throughput floor so routing never lands on an
    # oversubscribed slow host) without pinning to one provider, which would
    # cost the sticky-session-id caching path its load-balancing.
    openrouter_preferred_min_throughput_p90: float = Field(default=20.0, ge=0.0, le=10000.0)
    openrouter_allow_provider_fallbacks: bool = True
    # OpenRouter Prompt Caching & Response Caching
    openrouter_prompt_caching_enabled: bool = True
    openrouter_http_referer: str = "https://askmukthiguru.com"
    openrouter_x_title: str = "AskMukthiGuru"
    # Cost-effective model suite presets ("deepseek-v3", "gemini-flash", "sarvam-m")
    openrouter_model_preset: str = ""
    openrouter_enforce_model_policy: bool = True
    openrouter_daily_budget_usd: float = Field(default=10.0, gt=0)
    openrouter_monthly_budget_usd: float = Field(default=40.0, gt=0)
    # Redis-backed cross-replica reservation guard. Default enabled with $10 daily / $40 monthly ceilings (T1-07).
    openrouter_budget_guard_enabled: bool = True
    openrouter_max_request_cost_usd: float = Field(default=0.03, gt=0)
    # Explicit, recorded owner decision to run production with no OpenRouter spend cap (T1-07).
    # Without it, production refuses to start when the guard is disabled or fail-open.
    allow_uncapped_llm_spend: bool = False
    # Generic LLM budget guard defaults read by services/llm_budget_guard.py
    # via from_settings(provider). Matches the openrouter twin so the generic
    # path is fail-closed, not silently fail-open.
    llm_budget_guard_enabled: bool = True

    # --- Re-ingest & Late Chunking Settings ---
    reingest_openrouter_model: str = "google/gemma-3-12b-it"
    reingest_llm_provider: str = "openrouter"
    # Default True so the committed config matches what the green collection
    # actually contains. Every point in spiritual_wisdom_contextual carries
    # pooling="mean", which only happens with late chunking on — meaning the run
    # that built it used an env override the repo did not encode. Anyone
    # re-running from committed defaults would have produced pooling="cls"
    # vectors and silently MIXED pooling modes in one collection; mean-pooled and
    # CLS-pooled vectors sit ~0.757 cosine apart, so mixing them corrupts ranking
    # for every query without failing anything.
    reingest_late_chunking: bool = True
    late_chunk_window_tokens: int = Field(default=2048, gt=2)
    late_chunk_window_batch_size: int = Field(default=4, ge=1)
    # In-flight contextualizer LLM calls. 8 suits a hosted endpoint (calls are
    # network-bound); tune it down if the provider returns 429s.
    reingest_contextualizer_concurrency: int = Field(default=8, ge=1, le=32)
    # Characters of the surrounding document sent with each chunk so the model
    # can situate it. 8,000 was sized for a small local context window and, on
    # The_Four_Sacred_Secrets.pdf, meant every chunk saw the first and last 4,000
    # chars of a 424,302-char book — 1.9% of it, and the wrong 1.9%. Units are
    # now book SECTIONS averaging ~18k chars, so 24,000 fits most whole. Gemma-3
    # carries a 128k window; this is a cost/latency bound, not a model limit.
    reingest_contextualizer_doc_chars: int = Field(default=24_000, ge=1_000, le=200_000)
    # Chunks per encode_batch call. Bounds peak memory to a function of batch
    # size rather than source length — a single encode over all 332 chunks of one
    # source OOM-killed the whole Docker stack on 2026-08-01. 32 measured at
    # 3.1/7 GB peak; raise only with a memory reading, never on reasoning alone.
    reingest_embed_batch_size: int = Field(default=32, ge=1, le=256)

    # Pre-extracted transcript staleness thresholds (in seconds)
    pre_extracted_max_age_warn: int = Field(default=7 * 24 * 60 * 60, gt=0)
    pre_extracted_max_age_skip: int = Field(default=30 * 24 * 60 * 60, gt=0)

    # --- Gemini translation (layered ahead of Sarvam via OpenRouter) ---
    gemini_translation_enabled: bool = True
    gemini_model: str = "google/gemini-2.0-flash-001"
    gemini_fallback_to_sarvam: bool = True

    # --- Nvidia NIM (hosted API Catalog) ---
    nim_api_key: str = ""
    nim_base_url: str = "https://integrate.api.nvidia.com/v1"
    nim_generation_model: str = "minimaxai/minimax-m2.7"
    nim_classify_model: str = "meta/llama-3.1-8b-instruct"
    nim_rpm_limit: int = 30

    # --- Self-hosted vLLM (opt-in, OpenAI-compatible; services/vllm_service.py) ---
    # Registered ONLY when vllm_base_url is non-empty (e.g. http://vllm.internal:8000/v1).
    # Model ids are whatever vLLM serves (--served-model-name); generation/fast reuse the
    # openrouter_* model settings and the first-person scorer sends first_person_relevance_model.
    vllm_base_url: str = ""
    vllm_api_key: str = ""
    vllm_timeout_s: float = Field(default=30.0, gt=0)
    vllm_rpm_limit: int = Field(default=600, ge=1)
    # Declared cost per call (vLLM reports no usage.cost). 0.0 = free: the shared OpenRouter
    # spend ledger is never touched. >0 reserves and settles at that amount on that ledger.
    vllm_fixed_cost_per_call_usd: float = Field(default=0.0, ge=0)
    # Which provider object the first-person path (relevance scorer, answerability gate, HyDE,
    # judge) calls. "openrouter" = today's resolution (container.openrouter, then nim, then the
    # container's canonical LLM). "vllm" is strict: if VLLM_BASE_URL is unset the first-person
    # call raises (HTTP 503 on the route, after the crisis check). "nim" is NOT a strict
    # no-fallback choice: NimService falls back to Sarvam/OpenRouter internally. The nim/vllm
    # object is built only when selected here. Changing it re-keys the exact cache.
    first_person_llm_provider: Literal["openrouter", "nim", "vllm"] = "openrouter"

    # --- Qdrant ---
    canonical_evidence_collection: str = ""
    canonical_evidence_sparse_enabled: bool = False
    canonical_evidence_document_intake_enabled: bool = False
    # Governed PDF upload (default off). Needs document intake on and a storage dir; the dir is a
    # local filesystem path because Railway has no object bucket yet (recorded gap, not hosted).
    canonical_pdf_intake_enabled: bool = False
    canonical_pdf_storage_dir: str = ""
    canonical_pdf_parse_timeout_s: int = 60
    # Object-store port for PDF source bytes (OPEN-ENG-15). "local" = canonical_pdf_storage_dir
    # (default, unchanged). "s3" needs boto3 (not in requirements.txt; owner approval) + these
    # variables, set only in the host's variables, never in the repo.
    canonical_object_store_backend: Literal["local", "s3"] = "local"
    canonical_object_store_bucket: str = ""
    canonical_object_store_endpoint_url: str = ""
    canonical_object_store_region: str = ""
    canonical_object_store_access_key_id: str = ""
    canonical_object_store_secret_access_key: str = ""
    # Both set: parse in the network-less pdf-sandbox container (no fallback). Both empty: the
    # resource-limited child process. One set is a misconfiguration and refuses uploads.
    canonical_pdf_sandbox_inbox_dir: str = ""
    canonical_pdf_sandbox_outbox_dir: str = ""
    canonical_evidence_timed_caption_intake_enabled: bool = False
    canonical_evidence_okf_projection_enabled: bool = False
    canonical_evidence_memgraph_projection_enabled: bool = False

    qdrant_url: str = "http://localhost:6333"
    # Opt local integration stacks into the same canonical teaching path required in production.
    canonical_chat_local_enabled: bool = False
    qdrant_collection: str = "spiritual_wisdom_contextual"
    qdrant_api_key: str = ""  # empty = no auth (current default); set to require API-key auth
    # T3-02 / DATA-06: Read-only Qdrant key for backend serving path.
    # Falls back to qdrant_api_key when unset.
    qdrant_read_only_api_key: str = ""
    # T3-02 / DATA-06: Write-only Qdrant key for offline builder/ingest scripts.
    # The running backend container never receives this key.
    qdrant_write_api_key: str = ""
    # False when the serving token is read-only on the corpus (scoped Qdrant JWT):
    # the startup payload-index ensure needs write access and would only log a 403.
    # The collections are built and indexed offline, so serving does not need it.
    qdrant_ensure_indexes_on_startup: bool = True
    qdrant_timeout: float = 30.0
    # Quantization strategy for the Qdrant dense vector index.
    # Quantization strategy for the Qdrant dense vector index.
    # Options: scalar_int8 (default, current production behavior), binary,
    # turboquant_1bit, turboquant_2bit, turboquant_4bit.
    qdrant_quantization: str = "scalar_int8"
    # Quantile parameter for scalar quantization bounds (excludes top/bottom 1% outliers)
    qdrant_quantization_quantile: float = 0.99
    # Oversampling factor used for non-scalar quantizers (binary / TurboQuant).
    # Higher values improve recall at the cost of extra compute during search.
    qdrant_quantization_oversampling: float = 3.0
    # Search-time HNSW beam size (ef_search). Recommended: 32-128 for medium collections.
    # Default 64 balances search latency with high recall (>0.95). 0 disables custom ef_search.
    qdrant_hnsw_ef_search: int = 64

    # Hybrid search fusion strategy: "rrf" (Reciprocal Rank Fusion, rank-based,
    # unweighted — Qdrant's Fusion enum has no weight parameter) or "dbsf"
    # (Distribution-Based Score Fusion — normalizes score distributions before
    # merging, can favor one channel more when score ranges differ). Default
    # matches current production behavior.
    qdrant_fusion_strategy: str = "rrf"
    # RRF has no native weight knob, so channel influence is tuned indirectly via
    # prefetch pool size: a larger candidate pool from one channel gives it more
    # chances to rank into the fused top-K. 1.0 = current behavior (limit + 5 each).
    # RRF fuses the dense and sparse candidate lists, so how DEEP each lane
    # prefetches decides how much evidence the fusion has to rank with.
    # Measured 2026-09-12 on a fixed 60-question golden set (prefetch 1.0 ->
    # 3.0, k=10): Recall@1 0.433 -> 0.517, MRR 0.602 -> 0.646, nDCG@10 0.660 ->
    # 0.693. Recall@10 is unchanged at 0.833 — deeper prefetch improves the
    # ORDERING, not the candidate set. 4.0 was worse than 3.0. Costs no LLM
    # call; the work is Qdrant-side.
    qdrant_dense_prefetch_multiplier: float = 3.0
    qdrant_sparse_prefetch_multiplier: float = 3.0

    # Parent Document Group Search (Qdrant query_points_groups):
    # Groups hits by parent document, video_id, or source_url to prevent a single
    # discourse or parent text from dominating top-K results.
    qdrant_group_by: str = "parent_id"  # Options: parent_id, source_url, video_id
    qdrant_group_size: int = 2  # Max points retrieved per parent group

    # --- Chunking Strategies ---
    use_boundary_chunker: bool = True  # Respect sentence and verse boundaries

    # --- Guru Brain tone exemplars (Phase E5) — RETIRED 2026-09-15, default off ---
    # Superseded by the measured per-teacher register in services/voice/. This
    # flag was `True` but the path was ALREADY inert: rag/nodes/_services.py's
    # set_guru_brain() has zero callers, so get_guru_brain() always returned
    # None and _fetch_guru_tone_style_block() returned "" on every request.
    # Defaulting it False makes that deliberate instead of accidental.
    #
    # Do not re-enable without replacing the corpus first. Three independent
    # reasons it should stay off:
    #  1. The corpus is unusable. `guru_tone_podcast` holds 12 points that all
    #     share ONE fabricated seeker_question hardcoded at
    #     services/guru_brain/tone_extractor.py:169, and the top-ranked exemplar
    #     (UlOt31lBhLY_chunk_0) is a podcast HOST's book blurb mislabelled
    #     speaker_role=krishnaji — it wins on dna_score 26.0 vs <=6.0.
    #  2. Retrieved exemplars buy nothing anyway. Going from 2 to 10 style
    #     exemplars "affects the four metrics very little"
    #     (https://arxiv.org/pdf/2509.14543).
    #  3. Enabling it ships an EMPTY fence. GURU_SYSTEM_PROMPT plus the user
    #     classification block nearly fills generation_persona_token_budget
    #     (2150 as of the F4 attribution-rule addition), leaving too little
    #     for the 600-token exemplar block, so
    #     cap_to_token_budget cuts it mid-sentence and the model receives a
    #     header announcing exemplars that are not there.
    # services/guru_brain/guru_kg_service.py is NOT retired — it is unrelated to
    # tone and is used live by scripts/seed_neo4j_okf.py.
    guru_brain_tone_exemplars_enabled: bool = False

    # --- Multi-teacher personality (Phase E5) ---
    # When set, generation prepends a teacher-specific voice instruction.
    # Maps teacher_id → personality prompt fragment. JSON-encoded string in env.
    # Example: {"sadhguru":"Speak with the direct, earthy tone of a yogi.","preethaji":"Speak with warmth and stillness."}
    teacher_personalities: str = ""

    # --- Supabase (Docker Local & Production Hybrid Modes) ---
    supabase_url: str = "http://host.docker.internal:54321"
    supabase_key: str = ""  # SERVICE_ROLE_KEY for backend write access
    # Distinct service-role key for worker/admin paths (no RLS). Falls back
    # to supabase_key when unset, matching auth_service.get_current_user_from_supabase.
    supabase_service_key: Optional[str] = None
    supabase_service_role_key: Optional[str] = None
    # Public anon/publishable key. `SUPABASE_ANON_KEY` is set in .env, but until
    # now no Settings field declared it -- and pydantic-settings runs with
    # extra="ignore", so it was silently dropped. Anything reaching for it via
    # getattr(settings, "supabase_anon_key", ...) fell through to the
    # SERVICE-ROLE key, which bypasses RLS. It works, which is exactly what
    # makes it dangerous: a harness or client path that believed it was acting
    # as an anonymous user was quietly acting as service_role. Declared so the
    # value is actually read, and so the dead-settings scan can see it.
    supabase_anon_key: Optional[str] = None
    # Public-facing frontend URL (for reactivation links in win-back emails).
    # Defaults to the Railway prod deploy; override via FRONTEND_URL env var.
    frontend_url: str = "https://askmukthiguru-8119b0e8-production.up.railway.app"

    # --- Hallucination anomaly thresholds (daily telemetry check) ---
    anomaly_hallucination_rate_threshold: float = 0.05
    anomaly_faithfulness_p50_threshold: float = 0.80
    anomaly_lookback_days: int = 1
    anomaly_output_path: str = "hallucination_anomaly.json"
    supabase_jwks_url: Optional[str] = (
        None  # Optional JWKS URL for JWT validation (used in hybrid auth setups)
    )
    supabase_jwt_issuer: Optional[str] = (
        None  # Optional JWT Issuer for token validation (used in hybrid auth setups)
    )
    qdrant_local_path: Optional[str] = None  # Set for local mode (no Docker)

    # --- Neo4j & Memgraph ---
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = ""
    # Memgraph aliases (Memgraph C++ on bolt://... port 7687)
    memgraph_uri: Optional[str] = None
    memgraph_user: Optional[str] = None
    memgraph_username: Optional[str] = None
    memgraph_password: Optional[str] = None
    # One bounded, process-shared driver pool per application process.
    neo4j_max_connection_pool_size: int = Field(default=8, ge=1, le=200)
    neo4j_connection_timeout_s: float = Field(default=15.0, gt=0, le=300)
    neo4j_connection_acquisition_timeout_s: float = Field(default=15.0, gt=0, le=300)
    neo4j_max_transaction_retry_time_s: float = Field(default=15.0, ge=0, le=300)
    neo4j_max_connection_lifetime_s: float = Field(default=300.0, gt=0, le=3600)
    neo4j_keep_alive: bool = True
    kg_max_query_len: int = Field(default=4_000, gt=0)
    kg_query_timeout_s: float = Field(default=5.0, gt=0)
    kg_subgraph_max_edges: int = Field(default=200, ge=1, le=2_000)
    kg_max_concurrent_queries: int = 10
    lightrag_query_timeout_seconds: float = 30.0
    lightrag_graph_storage: str = Field(
        default="MemgraphStorage",
        description="LightRAG graph backend: 'MemgraphStorage' (default, C++) or 'Neo4JStorage' (legacy, JVM)",
    )

    # --- Embeddings (config-driven: switch models via env vars) ---
    # Supported: "BAAI/bge-m3" (default, best multilingual, 1024-dim dense+sparse+ColBERT)
    #            "intfloat/multilingual-e5-large" (alternative multilingual, 1024-dim)
    #            "sentence-transformers/all-MiniLM-L6-v2" (English-only, 384-dim, fast)
    embedding_model: str = "BAAI/bge-m3"
    # Immutable BAAI/bge-m3 revision resolved from the Hugging Face API on
    # 2026-08-01. This is part of the published retrieval-index contract.
    embedding_model_revision: str = "5617a9f61b028005a4858fdac845db406aefb181"
    embedding_pooling_mode: str = "mean"
    embedding_dimension: int = 1024
    # Dedicated executor for embed/rerank, so a stuck ONNX call cannot starve
    # asyncio's SHARED default pool that health checks and everything else use.
    # 0 = derive min(2, cpu_count()//2 or 1). Declared as a setting rather than
    # read straight from the process environment, so the settings guard stays
    # honest and the value is visible to the dead-settings scan.
    embed_thread_workers: int = Field(default=0, ge=0)
    # ONNX Runtime sizes its own intra-op pool from raw os.cpu_count(), which
    # reads the HOST core count inside a container, not the cgroup quota --
    # the same defect class as L-DOCKER-9 (MKL/OpenBLAS/OMP), which compose
    # already pins to 2. ORT ignores the OMP thread env var in Eigen builds, so
    # it needs its own explicit budget.
    omp_num_threads: int = Field(default=2, ge=1)
    # "flagembedding" (default, fp32, current production behavior) or
    # "onnx_int8" (~75% smaller resident memory, ~0.989 cosine similarity to
    # fp32 per public benchmarks — see lessons.md "Cost & Pipeline
    # Optimization, part 2"). OFF by default: switching this requires
    # re-embedding the existing Qdrant collection first (it was indexed with
    # fp32 vectors), or query-time and index-time embeddings diverge. Do not
    # flip in production without a full re-index — see
    # scripts/validate_onnx_embedding.py.
    embedding_backend: str = "flagembedding"
    # OFF by default. When true (embedding_backend="onnx_int8"), the INT8 encoder
    # loads from a host-built, memory-mapped prepacked copy of the model
    # (services/onnx_prepacked.py) so initializer memory is file-backed page
    # cache shared across worker processes instead of ~840 MB private heap per
    # process. Embeddings were bit-identical when measured. Costs ~830 MB of
    # disk and a one-off ~1 GB build at first start. See
    # docs/operations/model-memory-sharing-research-2026-11-27.md.
    onnx_mmap_prepacked_enabled: bool = False
    # Where the prepacked artifact is built. Empty = <hf_home>/onnx_prepacked.
    onnx_prepacked_cache_dir: str = ""
    # Hard cap on the one-off build child. The lifespan startup budget is 180 s,
    # so the default leaves headroom; the child is killed and the load raises.
    onnx_prepacked_build_timeout_s: float = Field(default=120.0, gt=0)
    # Re-hash the 832 MB data file on every load (reads it all once, ~1-3 s,
    # estimated not measured). False still checks sizes and the graph hash.
    onnx_prepacked_verify_data_hash: bool = True
    embed_torch_threads: int = Field(default=1, ge=1)
    hf_revision: Optional[str] = None
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    # CPU-only deployments (Railway) must NOT run bge-reranker-v2-m3:
    # 568M params on CPU costs ~4s/doc → 88s for 19 docs (verified in docker logs).
    # Use multilingual mMiniLMv2-L12 (~22M params) — same speed as ms-marco-MiniLM
    # but covers Hindi, Telugu, Tamil, Kannada, and all 6 app languages.
    # GPU/MPS path still uses bge-reranker-v2-m3 above.
    reranker_model_cpu: str = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
    # ONNX INT8 reranker backend (Phase 1 optimization).
    # "onnx_int8" — use OnnxReranker (temsa pre-quantized, ~23 MB, ~2× faster).
    # "flagembedding" — fall back to sentence-transformers CrossEncoder (original).
    # Rollback: set RERANKER_BACKEND=flagembedding in .env and restart.
    reranker_backend: str = "onnx_int8"
    # Tokenizer for the ONNX encoder + reranker. "transformers" (default) keeps
    # AutoTokenizer exactly as before. "tokenizers" is OPT-IN: it uses the raw
    # `tokenizers` library via services/fast_tokenizer.py and never imports
    # transformers (~320-350 MB less RSS while torch is still imported, about
    # 860 MB for the tokenizer alone; same token ids on the cases tested). It stays
    # off until scripts/ops/verify_fast_tokenizer_in_image.sh shows 0 skipped
    # against the transformers version that serves (5.x). With "tokenizers",
    # a missing/unsupported tokenizer file raises FastTokenizerLoadError and the
    # torch CrossEncoder fallbacks (embedding_service._ensure_reranker,
    # reranker_service._load_fallback) re-raise it instead of swapping models.
    onnx_tokenizer_backend: Literal["tokenizers", "transformers"] = "transformers"
    reranker_onnx_model: str = "temsa/mmarco-mMiniLMv2-L12-H384-v1-onnx-cpu-qint8"
    # Shared model server (opt-in, default OFF). Empty `model_server_url` keeps
    # the in-process BGE-M3 + reranker sessions exactly as before. When set,
    # this process does not load the BGE-M3 encoder or the reranker; it calls
    # the model-server service (SERVICE_TYPE=model-server) over its private
    # network instead, so WEB_CONCURRENCY > 1 does not duplicate those ~2 GB
    # per worker. Other local models (LettuceDetect, the intent model,
    # FlashRank) still load in each API process. There
    # is no silent in-process fallback: an unreachable server raises. The token
    # is the same shared secret on both sides; the server refuses to start
    # without it. See docs/operations/shared-model-server.md.
    model_server_url: str = ""
    model_server_token: Optional[str] = None
    model_server_timeout_s: float = Field(default=30.0, gt=0)
    # Railway image-size reduction (W6, 2026-09-19): bake only the INT8 ONNX
    # models, skip the PyTorch fallback reranker entirely.
    quantized_only: bool = False
    # HuggingFace hub cache root and sentence-transformers cache root. Both are
    # read natively by their respective libraries too (HF_HOME,
    # SENTENCE_TRANSFORMERS_HOME are the libraries' own env var names), so these
    # fields exist to satisfy the "config only via settings" rule at OUR call
    # sites (app/main.py lifespan check, rag/nodes/on_device_intent.py) without
    # duplicating the env var under a different name.
    hf_home: str = "/app/.cache/huggingface"
    sentence_transformers_home: Optional[str] = None
    # False skips loading the all-MiniLM-L6-v2 encoder in rag/nodes/on_device_intent.py.
    # The keyword matcher stays (<1 ms, no model); ambiguous cases and bare-keyword
    # DISTRESS defer to the JEV / LLM router (the L-INTENT-ENCODER-1 degrade path).
    # Saves ~90 MB of image, ~3 s of boot and the Hugging Face dependency.
    on_device_intent_encoder_enabled: bool = True
    # Query-document pairs scored per ONNX session.run(). The self-attention
    # buffer scales with batch x heads x seq x seq (~12.6MB per pair at 12
    # heads / 512 tokens), so an unbounded batch asked onnxruntime's arena for
    # a single 156MB allocation and it refused -- killing every
    # rerank_documents node in a live 2026-09-17 run. 8 keeps the largest
    # single allocation near 100MB. Raise only with measured memory headroom.
    reranker_batch_size: int = Field(default=8, ge=1, le=64)
    # Decommissioned 2026-11-25: ColBERT is permanently disabled across Docker & Railway in favor of Two-Stage Quantized ONNX INT8 Reranker
    enable_colbert: bool = False

    # --- Whisper / Transcription ---
    # `whisper_model`, `whisper_backend` and `whisper_compute_type` were removed
    # on 2026-08-02: nothing read them. Transcription runs through WhisperX
    # (`whisperx_*` below, read in services/whisper_local_service.py) or MLX
    # (`whisper_local_model`). docker-compose.yml set all three as env vars, so
    # the deployed stack was "configuring" Whisper through knobs the code
    # ignored — WHISPER_MODEL=medium would have applied silently to nothing.
    # Configure WHISPERX_MODEL / WHISPERX_COMPUTE_TYPE / WHISPERX_DEVICE instead.
    whisper_local_model: str = "mlx-community/whisper-large-v3-turbo"

    # --- WhisperX (word-level alignment + diarization) ---
    # Enabled by default (2026-12-10); falls back to MLX Whisper when unavailable.
    whisperx_enabled: bool = True
    whisperx_device: str = "auto"  # "auto" detects cuda/cpu
    whisperx_compute_type: str = "auto"  # "auto" → float16 (cuda) / int8 (cpu)
    whisperx_model: str = "large-v3"  # Whisper model size for WhisperX
    whisperx_batch_size: int = 16
    diarization_min_speakers: int = 1
    diarization_max_speakers: int = 10
    # HuggingFace token for the gated pyannote/speaker-diarization-3.1 model.
    # If unset, diarization is skipped (alignment still runs).
    hf_token: Optional[str] = None

    # --- ASR Gate (§6.1 of corpus-remediation-and-migration-plan) ---
    # Reject degenerate transcripts BEFORE the LLM corrector. Decode-level
    # kwargs apply to whisperx/faster-whisper; segment-level floors apply to
    # whisperx output; the transcript backstop (5-gram x >=4 loop detector,
    # services/text_quality_filter) applies to every ASR path including MLX.
    asr_gate_enabled: bool = True
    asr_vad_filter: bool = False  # faster-whisper VAD; True skips silent segments
    asr_repetition_penalty: float = 1.0  # >1.0 suppresses decoder loops at decode time
    asr_compression_ratio_threshold: Optional[float] = None  # e.g. 2.4 (whisper default)
    asr_avg_logprob_floor: Optional[float] = None  # e.g. -1.0; below = reject segment
    asr_no_speech_prob_ceiling: Optional[float] = (
        0.6  # above = reject segment (music/silence-only audio)
    )

    # --- LLM Speaker-Role Fallback ---
    # When whisperx diarization is unavailable (MLX-only, cross-process, or cache
    # empty), classify each chunk's speaker ROLE via LLM. Closed-set roles only —
    # never invents names. See `_resolve_chunk_speakers_with_llm` in ingest/pipeline.py.
    llm_speaker_role_fallback_enabled: bool = True

    # --- Transcript Extraction ---
    transcript_languages: str = (
        "en,hi,bn,te,mr,ta,ur,gu,kn,ml,or,pa,as,mai,sa,ks,ne,sd,kok,doi,mni,sat,brx"
    )
    transcript_concurrent_workers: int = 1  # Kept at 1 to avoid YouTube 429 rate limits

    # --- Scheduled external-content synchronization ---
    # Disabled by default: this job can fetch new videos and run ingestion
    # stages that call paid STT/LLM providers even when there is no user traffic.
    # Enable explicitly with ENABLE_SCHEDULED_YOUTUBE_SYNC=true after setting
    # an operational budget and monitoring plan.
    enable_scheduled_youtube_sync: bool = False
    # No URL or tenant is selected implicitly. Enabling weekly synchronization
    # requires an exact playlist URL and an owner-approved ingestion tenant.
    scheduled_youtube_sync_playlist_url: str = ""
    scheduled_youtube_sync_tenant_id: str = ""

    # --- YouTube Cookie & Runtime Paths (macOS cookie extraction) ---
    # Override with YOUTUBE_COOKIES_PATH in .env to point to a custom cookies.txt location.
    youtube_cookies_path: str = ""
    # Override with YOUTUBE_YTDLP_HOST_PATH in .env to point to the host yt-dlp binary.
    youtube_ytdlp_host_path: str = ""

    # --- Transcript Council (Dual-STT Quality Check) ---
    # When enabled: fetches captions AND runs Sarvam STT on audio, then picks best result.
    enable_transcript_council: bool = True  # Run both YouTube captions + Sarvam STT per video

    # --- OCR ---
    ocr_languages: str = "en,hi"

    # --- Data Quality ---
    data_audit_enabled: bool = True
    data_quality_gate_enabled: bool = True
    quality_gate_threshold: Optional[float] = None
    upload_dir: Optional[str] = None
    llm_generate_timeout: float = 60.0

    # --- Redis ---
    # Default uses 'redis' resolving inside Docker Compose. For local non-docker dev, override with REDIS_URL=redis://localhost:6379/0 via .env
    redis_url: str = "redis://redis:6379/0"
    redis_password: Optional[str] = None
    # Exact-query cache only; queue/session/quota/telemetry/Second Brain namespaces
    # are intentionally outside this ceiling.
    redis_cache_max_keys: int = Field(default=10_000, ge=0, le=1_000_000)
    redis_cache_telemetry_interval_seconds: int = Field(default=60, ge=5, le=3600)
    # --- Cache Mode ---
    # "best_effort" = try Redis, fall back to in-memory if unavailable (default).
    # "redis"       = require Redis; raise a clear startup error if unavailable.
    # "memory"      = use in-memory cache only (no Redis dependency).
    cache_mode: str = "best_effort"

    # --- Job Queue & Backpressure ---
    queue_enabled: bool = True
    queue_max_size: int = 50
    queue_concurrency: int = 5
    ingestion_concurrency: int = 5
    queue_job_ttl: int = 1800
    queue_default_timeout: int = 300
    # Max concurrent in-flight /api/chat (and /api/chat/v2, /api/chat/stream)
    # requests per WORKER process (RP-A3), not per replica. Each uvicorn
    # worker enforces its own semaphore (backend/app/api/chat.py), and the
    # worker count comes from WEB_CONCURRENCY (backend/start_railway.py,
    # default 1) — so the replica-wide ceiling is roughly
    # WEB_CONCURRENCY x max_concurrent_chat. Exhausted → immediate 503 +
    # Retry-After (no queueing).
    # Must be ≥1; zero or negative is rejected at startup by Pydantic validation.
    # Set to 12 (raised 2026-10-04 with Redis-backed cross-process RPM limiter).
    max_concurrent_chat: int = Field(default=12, ge=1)
    # Per-client-IP token bucket on /api/chat* (app/middleware/rate_limit.py). Defaults keep the
    # historical 20-burst / 20-per-minute. The key is the peer IP, so every seeker behind one
    # NAT (a venue, campus or event Wi-Fi) shares ONE bucket: raise these for a known crowd;
    # per-user abuse is still bounded by the per-session anon quota and the cost caps.
    chat_token_bucket_capacity: int = Field(default=20, ge=1)
    chat_token_bucket_refill_per_minute: float = Field(default=20.0, gt=0)

    # Concurrent native (ONNX/torch) model-inference slots per process.
    #
    # This is a MEMORY bound, and only a memory bound. The crash it was first
    # written for (AMK-B-002/AMK-C-001) turned out not to be a memory problem
    # at all: the backend died of `Fatal Python error: Segmentation fault`
    # inside torch's Linear.forward at 4.1GB of a 6GB limit with
    # OOMKilled=false, because one shared LettuceDetect ModernBERT module was
    # being run from several threads at once. Thread-safety is enforced where
    # it belongs — an exclusive lock on that module in
    # lettuce_detect_service.py — not by squeezing this number.
    #
    # Sized from measurement, 2026-09-18, 6 concurrent full-pipeline chats:
    # at 2 slots the box survived but paid 787s of queueing across 24 requests
    # (lettuce_nli 441s, embed_onnx 266s, rerank_onnx 80s) for headroom it did
    # not need. ONNX Runtime's session.run() is thread-safe, so these slots
    # exist to cap peak RSS, nothing more. Re-derive with
    # `scripts/ops/gate1_load_test.py --container ... --mem-budget-pct` against
    # the box being shipped to, never by guess.
    native_inference_max_concurrent: int = Field(default=6, ge=1)

    # Shared secret that lets a metrics SCRAPER read /metrics without an admin
    # session. AMK-F-001: /metrics is `Depends(require_aal2)` + admin — correct,
    # since it exposes system internals — but Prometheus cannot hold an AAL2
    # Supabase session, so the configured scrape returned 401 and every one of
    # the six alert rules in infrastructure/prometheus/alerting-rules.yml
    # evaluated against no data and could never fire. Alerting existed on paper
    # only.
    #
    # Fails CLOSED: unset (the default) grants nothing and the endpoint stays
    # admin-only. It is never a fallback for a failed admin check, only a
    # separate, equally explicit credential.
    metrics_scrape_token: Optional[str] = None
    # Seconds a queued inference call waits for a slot before shedding load.
    # Generous on purpose: waiting beats an OOM kill (latency is the lowest
    # of the three invariants — misattribution > refusal > latency).
    native_inference_wait_timeout: float = Field(default=60.0, gt=0)

    # --- Request Queue (Phase 1A — horizontal scaling) ---
    # When True, incoming requests are enqueued to Redis Streams and
    # processed by workers from a consumer group (enables multi-replica).
    # When False (default), requests are processed inline (current behaviour).
    use_request_queue: bool = False

    # --- LLM Queue (Concurrency Gating) ---
    llm_queue_enabled: bool = True
    llm_queue_max_concurrent: int = 24
    llm_queue_maxsize: int = 150

    # --- Server ---
    # Container HTTP ingress requires a bind on all container interfaces.
    host: str = "0.0.0.0"  # nosec B104
    port: int = 8000
    cors_origins: str = "http://localhost:5173,http://localhost:8080,http://localhost:3000"
    # --- Security ---
    # csrf_secret is kept as a general-purpose signing secret (used by
    # _rate_limit_key_digest in security_utils.py via getattr); there is no
    # dedicated rate-limit HMAC key. csrf_token_ttl was removed 2026-08-11:
    # the generate_csrf_token/validate_csrf_token helpers in security_utils.py
    # had zero callers, so the TTL setting was dead weight.
    csrf_secret: Optional[str] = (
        None  # Secret for CSRF token signing (generate with secrets.token_hex(32))
    )
    # Server-side key-encryption key for Second Brain Mode-A vault wrapping.
    # Required in production; Mode-B (session-unlock) vaults derive KEK from
    # the user's passphrase, but the default Mode-A wrap still needs this.
    brain_kek: Optional[str] = None
    allowed_hosts: str = "localhost,127.0.0.1"  # Trusted hosts for Origin/Referer validation
    # Seconds a public (token-less) /api/health result is reused, one deep probe shared by all
    # callers. The deep probe pings Qdrant, Redis, Memgraph and the LLM provider and runs an
    # embedding on the shared pool, and the public body is only ready/status. 0 disables.
    # Internal-token callers (METRICS_SCRAPE_TOKEN) always get a fresh probe.
    health_public_cache_ttl_s: float = Field(default=10.0, ge=0.0, le=300.0)
    # Seconds a browser/CDN may reuse GET /api/capabilities (Cache-Control max-age); the
    # in-process manifest is recomputed at most this often too. 0 disables caching.
    capabilities_cache_ttl_s: float = Field(default=60.0, ge=0.0, le=3600.0)
    # Telemetry consumer idle wait (XREAD BLOCK, ms). Longer = fewer idle Redis round trips;
    # data still flows the instant it arrives. Must stay below the 10 s client socket timeout.
    telemetry_worker_block_ms: int = Field(default=8000, ge=1000, le=9000)
    # Optional directory for compressed telemetry archives written by the daily rollup
    # (services/telemetry_rollup.py); empty = no archive is written.
    telemetry_archive_dir: str = ""
    # Seconds a "this user is not an admin" lookup is reused (an "is admin" result keeps the fixed
    # 90 s). Default equals the old behaviour; 600 cuts Supabase round trips for signed-in seekers.
    admin_role_negative_cache_ttl_s: int = Field(default=90, ge=0, le=3600)

    # --- Auth & Rate Limiting ---
    # Default to PRODUCTION (secure-by-default). Override with IS_PRODUCTION=false for local dev only.
    is_production: bool = True
    # DS-7: explicit environment name. Production must never run on the
    # default: a deployed target sets ENVIRONMENT=production (Railway) or
    # staging, so "production-hardened" branches can tell where they are.
    environment: str = "local"
    # Logging bootstrap (docs/operations/observability-log-events-2026-11-28.md).
    # start_railway.py installs a plain stderr handler before app.main runs, so
    # app.main's JSON handler never attaches and Railway labels every line "error".
    # True: replace ONLY that bootstrap handler with the JSON formatter on stdout, map
    # level to Railway's debug/info/warn/error, and route uvicorn loggers through root.
    # Default False keeps today's output byte-identical; rollback = unset.
    log_json_stdout_enabled: bool = False
    # Optional server-side key for the user/session id tags in coordinator log lines
    # (app.sanitization.pseudonymize_identity). Empty (default) keeps the unkeyed sha256 tag
    # exactly as today; set a long random value to make the tag an HMAC (not recoverable by
    # hashing candidate ids) while staying stable across restarts and replicas.
    log_pseudonym_key: str = ""
    # Per-turn trace on the existing `answer_outcome` line: ids, timings (ingress, queue,
    # dispatch, stages), the first-person gate counters and per-call LLM duration/status.
    # Ids, counts, scores and durations only; never seeker, clip or LLM text. Default False:
    # the record and its log line are byte-identical to before; rollback = unset.
    log_turn_trace_enabled: bool = False
    # Comma list of EXACT logger names set to DEBUG at startup, e.g.
    # "services.first_person_pipeline,app.pipeline.stages.first_person_bridge". Empty = unchanged.
    # Only the six audited first-person modules in app.main.DEBUG_LOGGER_ALLOWLIST are honoured;
    # anything else (including a parent such as "services") is ignored. Those modules never format
    # exception text or content at DEBUG/INFO (tests/test_debug_logs_no_exception_text_2026_11_28.py).
    log_debug_loggers: str = ""
    # Gate Swagger/OpenAPI docs. Disabled in production to avoid exposing the full API schema.
    show_swagger: bool = False
    # Explicit opt-in for the X-Test-Key backdoor strategy. NEVER enable in production.
    enable_test_auth: bool = False
    jwt_secret: Optional[str] = None  # Shared with Supabase for token validation
    jwt_private_key: Optional[str] = None  # Private key PEM for RS256 token signing
    jwt_public_key: Optional[str] = None  # Public key PEM for RS256 token verification
    # M5: HMAC secret for server-side signed anonymous session tokens
    # (POST /api/auth/anon-session). REQUIRED in production — the app refuses to
    # start if empty when IS_PRODUCTION=true. In dev/test it falls back to a
    # value derived from jwt_secret so existing tests pass without config.
    anon_session_hmac_secret: Optional[str] = None
    supabase_jwt_audience: str = "authenticated"
    benchmark_secret: Optional[str] = None
    # Optional override for the single-source crisis/DV helpline registry.
    # Empty uses the bundled repo-root config/helplines.yaml.
    helplines_config_path: Optional[str] = None
    # Maximum age in days for a helpline's last_verified_by_call before it is
    # considered stale and excluded from user-facing crisis templates (SAFE-004, T4-07).
    helpline_max_verified_age_days: int = 180
    # Benchmarks (ragas_eval.py) default their live --endpoint to this value
    # instead of reading the env directly, so the endpoint is validated the same
    # way as every other settings-sourced URL.
    benchmark_endpoint: str = "http://localhost:8000"
    # Deliberately None, not a localhost default: evaluation/run_golden_eval.py
    # and benchmarks/golden_eval.py SKIP (exit 1) when this is unset, so a CI
    # gate with no BACKEND_URL secret reports "no live quality proof" instead of
    # silently grading a connection error against localhost.
    backend_url: Optional[str] = None
    backend_token: Optional[str] = None
    auth_token: Optional[str] = None
    # Comma-separated or JSON-list of HTTPS hostnames allowed to receive the
    # X-Test-Key benchmark secret (non-loopback targets only — see
    # benchmarks/ragas_eval.py::_validate_endpoint).
    benchmark_test_key_allowed_hosts: Annotated[list[str], NoDecode] = []
    benchmark_anon_session_timeout: float = Field(default=15.0, gt=0.0)
    benchmark_chat_timeout: float = Field(default=180.0, gt=0.0)

    @field_validator("benchmark_test_key_allowed_hosts", mode="before")
    @classmethod
    def _parse_benchmark_test_key_allowed_hosts(cls, v: Any) -> Any:
        if isinstance(v, str):
            try:
                return json.loads(v)
            except (ValueError, json.JSONDecodeError):
                return [h.strip() for h in v.split(",") if h.strip()]
        return v

    @field_validator(
        "first_person_scorer_provider_only", "first_person_scorer_quantizations", mode="before"
    )
    @classmethod
    def _parse_scorer_pin_lists(cls, v: Any) -> Any:
        if isinstance(v, str):
            try:
                return json.loads(v)
            except (ValueError, json.JSONDecodeError):
                return [h.strip() for h in v.split(",") if h.strip()]
        return v

    @field_validator("first_person_scorer_allow_fallbacks", mode="before")
    @classmethod
    def _empty_allow_fallbacks_is_unset(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("first_person_mode", mode="before")
    @classmethod
    def _validate_first_person_mode(cls, v: Any) -> Any:
        """Normalize and reject undeclared first-person modes (2026-10-20).

        Before this validator, any typo ("Hybrid ", "edtorial") silently fell
        into QuoteWeaver's deterministic branch, so a misconfigured deployment
        looked healthy while running a mode nobody chose. ``"editorial"`` was
        accepted by services/quote_weaver.py but declared nowhere; it is gone
        from that tuple for the same reason.
        """
        if v is None:
            return v
        if not isinstance(v, str):
            return v
        normalized = v.strip().lower()
        if normalized not in FIRST_PERSON_MODES:
            raise ValueError(f"first_person_mode must be one of {FIRST_PERSON_MODES}; got {v!r}")
        return normalized

    # P1-SEC-1 (T4): Defense-in-depth admin allowlist. Comma-separated admin
    # user UUIDs. When non-empty, an AAL2 superuser MUST also be in this list
    # to reach admin/ingest/kg admin endpoints. Empty (default) = not enforced
    # (dev convenience; in prod set to the real admin UUIDs). The service_role
    # sentinel UUID is never in this list, so it is blocked even if aal2 were
    # somehow attached to its token.
    admin_user_ids: str = ""
    # M3: server-side persona allowlist. Comma-separated assistant slugs the
    # backend will honour as client-supplied personas. A request carrying a
    # slug NOT in this list keeps its slug for retrieval/telemetry but its
    # client-supplied system_prompt is cleared so the honesty guard stays ON
    # and no attacker persona replaces the guru. Default seeds the four
    # personas the frontend ships today.
    allowed_assistant_slugs: str = "guru,preethaji,krishnaji,serene_mind"
    # JSON map: approved assistant slug -> server-resolved corpus/teacher scope.
    # A supplied slug without a registry entry is rejected before graph execution.
    assistant_corpus_registry: str = (
        '{"guru": {}, "preethaji": {"teacher_id": "preethaji"}, '
        '"krishnaji": {"teacher_id": "krishnaji"}, "serene_mind": {}}'
    )
    # Default to disabled: the frontend uses Supabase auth, so the FastAPI
    # /api/auth/register endpoint has no legitimate public use case and would
    # otherwise expose an email-enumeration surface. Override with the
    # DISABLE_PUBLIC_REGISTRATION env var only for explicit internal flows.
    disable_public_registration: bool = True
    chat_rate_limit: str = "120/minute"
    first_person_rate_limit: str = "120/minute"
    chat_upload_rate_limit: str = "30/minute"
    support_contact_rate_limit: str = "20/hour"
    registration_rate_limit: str = "20/minute"
    # Expensive authenticated operations use stricter limits than ordinary reads.
    memory_generation_rate_limit: str = "30/hour"
    second_brain_write_rate_limit: str = "60/minute"
    second_brain_export_rate_limit: str = "10/hour"
    srs_generation_rate_limit: str = "30/hour"
    feedback_rate_limit: str = "60/minute"
    # Faculty clip-quality reports (T-B12 quarantine intake): JSONL path, ids
    # only. Empty = anchor at <backend>/data (host) or /app/data (container
    # shared volume). Env name FEEDBACK_CLIP_REPORTS_PATH is kept.
    feedback_clip_reports_path: str = ""
    # Admin observability health-check threshold for process RSS. The backend
    # container's memory limit varies by deployment (see backend/docker-compose.yml),
    # so this must be adjustable per environment rather than hardcoded.
    health_check_max_process_rss_mb: float = 5000.0
    # --- Anonymous Quota (Progressive Auth) ---
    # Max user turns allowed per anonymous session within the window.
    anon_quota_messages: int = Field(default=25, gt=0)
    anon_quota_window_hours: float = Field(default=24.0, gt=0)
    anon_quota_enabled: bool = True
    anon_quota_degraded_limit: int = Field(default=3, gt=0)
    data_quality_threshold: int = Field(default=65, ge=0, le=100)
    # --- Compliance audit trail (Unit 24) ---
    # Legal basis recorded on each compliance_audit NDJSON record (GDPR Art. 6)
    # and the retention period advertised to downstream data-retention tooling.
    compliance_legal_basis: str = "consent"
    compliance_retention_days: int = 365
    # Early-access collection remains off until its migration and privacy copy are deployed.
    waitlist_enabled: bool = False
    google_sso_enabled: bool = True
    # ~USD equivalent of the ₹3,000/month operating envelope (see CLAUDE.md budget note).
    # Fixed conversion, not a live FX lookup — this is a soft alert threshold, not a hard cap.
    monthly_cost_budget_usd: float = 36.0
    # Per-user daily spend cap. Prevents a single abusive user from draining
    # the entire tenant budget. Checked via Redis sorted-set sliding window
    # before each pipeline execution; over-budget users get HTTP 429.
    user_daily_budget_usd: float = Field(default=0.50, gt=0)
    admin_rate_limit: str = "5/minute"
    auth_backoff_base_seconds: float = 2.0
    auth_backoff_multiplier: float = 2.0
    # --- Support / Contact (SMTP) ---
    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from_email: Optional[str] = None
    support_to_email: str = "kharshaengineer@gmail.com"
    # When SMTP is not configured, support submissions fall back to file storage.
    support_storage_path: str = "data/support_messages"
    support_max_name_chars: int = Field(default=120, ge=1, le=500)
    support_max_subject_chars: int = Field(default=200, ge=1, le=1000)
    support_max_message_chars: int = Field(default=5000, ge=1, le=50000)
    support_storage_max_entries: int = Field(default=500, ge=1, le=10000)

    # --- RAPTOR ---
    raptor_cluster_size: int = 8
    raptor_summary_model: str = ""  # Defaults to the generation model

    # --- RAG ---
    # Depth the reranker gets to choose from. Measured on the same golden set
    # at prefetch 3.0: recall 0.850 (k=12) -> 0.900 (k=20) -> 0.917 (k=24) ->
    # 0.917 (k=32). It saturates at 24, so that is the setting; anything the
    # first stage misses here, the cross-encoder can never recover.
    rag_top_k_retrieval: int = 24
    rag_top_k_rerank: int = 10
    rag_max_rewrites: int = 1
    # Opt-in (2026-09-06, L-DOCKER-12 follow-up): on the FIRST verification
    # failure, try one cheap regenerate (same already-graded retrieved docs,
    # straight back to generate_answer) before paying for the full CRAG-style
    # rewrite_query -> retrieve_documents -> rerank -> grade round trip.
    # Research distinction (Self-RAG improves reasoning over given evidence;
    # CRAG improves the evidence itself) implies a pure faithfulness/
    # persona-adherence failure on already-relevant docs is a generation
    # problem, not a retrieval problem, so re-retrieving the same evidence
    # rarely helps and costs the single most expensive part of the pipeline
    # a second time. Consumes the same rag_max_rewrites budget (total worst-
    # case attempts unchanged) rather than adding an extra attempt on top.
    # Default False: ships the capability without changing tested production
    # behavior until verified live (same discipline as the SLO-tier mistake
    # this session made once already -- do not flip this without an A/B).
    rag_regenerate_before_rewrite: bool = False
    rag_chunk_size: int = 1500
    rag_chunk_overlap: int = 200
    rag_use_hyde: bool = False
    # Indic requests historically paid a full HyDE provider round trip despite
    # native-language retrieval already being available. Keep this opt-in until
    # held-out evidence demonstrates a quality benefit, while retaining the
    # global switch for English and other supported routes.
    rag_indic_use_hyde: bool = False
    # Bound retry tails for Indic CRAG requests independently of the global cap.
    # One rewrite preserves a recovery opportunity without paying repeated tails.
    rag_indic_max_rewrites: int = Field(default=1, ge=0, le=3)
    rag_context_window: int = 2  # Fetch N chunks before/after each retrieved chunk
    rerank_min_score: float = 0.20  # Min CrossEncoder score (sigmoid-normalized) to keep a doc
    rerank_fallback_floor: float = (
        0.12  # Fallback CrossEncoder floor for candidate retention before CRAG grading
    )
    rag_use_context_compression: bool = False  # Set to True to enable LLM-based context compression
    rag_context_compression_threshold: int = (
        20000  # Only compress context if character length exceeds this threshold
    )
    # MMR (Maximal Marginal Relevance) diversity re-ranking
    rag_mmr_lambda: float = (
        0.5  # Balance between relevance and diversity (0=diversity, 1=relevance)
    )
    max_tokens_per_request: int = (
        12000  # Maximum tokens per LLM request (covers persona+knowledge+history+instructions)
    )

    # --- Retrieval context compression allowlist ---
    rag_context_compression_top_k: int = 5
    # Score-ratio floor for compressed documents relative to the top score.
    # Keeps high-scoring docs only, preserving diversity for deep/complex tiers.
    rag_context_compression_score_ratio: float = 0.75

    # --- 3-Lane Retrieval Strategy Budgets (Phase 3 Ruthless Remediation) ---
    retrieval_fast_lane_budget_ms: int = 1500
    retrieval_relational_budget_ms: int = 3500
    retrieval_deep_budget_ms: int = 8000
    kg_max_hops: int = 2
    kg_max_entities: int = 20
    # LLM-derived concept mapping is opt-in: compare relevance, p95 latency and
    # cost on held-out graph queries before enabling it in a deployed posture.
    kg_dynamic_concept_resolution_enabled: bool = False
    kg_dynamic_concept_resolution_timeout_s: float = Field(default=0.75, gt=0.0, le=1.2)
    # Folded into the shared cache-key scope (pipeline_coordinator); bump when the ontology changes.
    ontology_version: str = "v1"
    contradiction_resolution_enabled: bool = True

    # --- Retrieval Quality Gates ---
    retrieval_score_delta_enabled: bool = True
    rerank_score_delta_enabled: bool = True
    rerank_score_delta_ratio: float = 0.35
    retrieval_deduplication_enabled: bool = True
    # RAPTOR machine-summary chunks (raptor_level=1) are ~21.6% of the corpus
    # but were measured taking ~35-50% of dense/hybrid top-24 context on
    # doctrinal questions (backend/CLAUDE.md's provenance task) — a ~1.7x
    # over-selection exactly where the golden question bank concentrates.
    # Quota, not hard-exclude: summaries genuinely help recall on broad
    # questions (measured — see backend/tests/test_retrieval_tuning_baseline.py's
    # sibling recall gate), so this caps their share of the candidate pool
    # rather than removing them. Fraction is of rag_top_k_retrieval.
    rag_summary_quota_enabled: bool = True
    rag_summary_quota_fraction: float = 0.25
    rag_top_k_retrieval_after_cutoff: int = 10
    retrieval_dedup_threshold: float = 0.85
    ingestion_dedup_threshold: float = 0.85
    raptor_parent_summaries_enabled: bool = True
    # BM25 keyword search via native Qdrant sparse vectors
    bm25_retrieval_enabled: bool = True
    bm25_result_limit: int = 10
    rag_compression_similarity_threshold: float = 0.50
    rag_context_compression_enabled: bool = False
    # Controls injection of the Ontological Knowledge Framework (memory/okf/compiled.json)
    # as a canonical knowledge layer in retrieval. Entries are subject to manifest
    # clearance and verbatim quote validation.
    rag_okf_injection_enabled: bool = True  # OKF as canonical knowledge layer

    # P0 (2026-10-27): OKF manifest governance gate. When True, enforces strict
    # manifest clearance on all OKF entries before injection into retrieval.
    # DORMANT: default False, and memory/okf/source_asset_manifest.json does not exist.
    # Enabling without that manifest fails closed to zero OKF entries (every entry is
    # 'unmanifested_source'); create and owner-sign the manifest first.
    okf_governance_manifest_enabled: bool = False

    # P0 (2026-09-25): OKF load-time verbatim quote gate. Default OFF — built
    # and dry-run-reported per owner decision, not yet enabled. When True,
    # OKFStore.list_entries() re-strips any quoted string (>= 8 words) that
    # services.transcript_verbatim.find_verbatim can't confirm as verbatim in
    # the entry's own video transcript. See scripts/ops/okf_quote_gate_report.py.
    okf_verbatim_quote_gate: bool = False

    # Knowledge-graph evidence injection. Neo4j relationships are injected into
    # retrieval as a labelled document on relational/deep lanes, so multi-hop
    # questions ("how does X relate to Y?") can be answered from recorded
    # doctrinal structure instead of hoping two independent chunks happen to
    # co-occur. Before this the graph only contributed query terms that were
    # usually discarded, so no graph-derived text reached the prompt at all.
    # Bounded and fail-open — the graph must never cost an answer.
    rag_graph_context_injection_enabled: bool = True
    # R6 entity-link prefetch; trace-only until measured (rag/nodes/retrieval.py).
    rag_entity_linking_enabled: bool = False
    # Off-topic short-circuit stage (app/pipeline/stages/off_topic_stage.py).
    # Enabled by default since W4 (2026-10-11): gold gates passed (off-topic
    # recall 100% / on-topic FPR 0%, backend/tests/test_off_topic_stage.py).
    # Kill via env OFF_TOPIC_HANDLER_ENABLED=false. Keyword regex narrows the
    # OOC leak; adversarial paraphrase without listed keywords still falls
    # through to the legacy RAG path (documented residual, not closed).
    off_topic_handler_enabled: bool = True
    rag_graph_context_timeout: float = 3.0
    # Deliberately below the curated-OKF band: the graph asserts that concepts
    # are related, not what the gurus said, so it must never outrank a teaching.
    rag_graph_context_score: float = 0.35
    # Typed edges first, then a hard cap: the graph is overwhelmingly generic
    # DIRECTED co-occurrence, and an uncapped dump crowds the real teachings out
    # of the prompt.
    rag_graph_context_max_relations: int = 10
    # LightRAG re-enabled on the hot path for multi-concept queries only, with
    # only_need_context=True (retrieval, not generation) and a hard timeout.
    # Unbounded aquery latency is why it was removed from the hot path.
    rag_lightrag_context_injection_enabled: bool = True
    # Measured 2026-09-17 (local `LightRAGService.aquery(mode="local",
    # only_need_context=True)` against live Memgraph/Qdrant, two multi-concept
    # queries): 6.75s and 0.42s. Even with only_need_context=True, "local" mode
    # still makes one LLM round trip for query-keyword extraction before graph
    # lookup — that call, not the graph traversal itself, is what blows past a
    # 4.0s budget under normal provider latency variance (not just tail
    # conditions). This directly explains the two observed prod timeouts in a
    # 47-question run. Raised to 7.0s to clear the measured slow case; this
    # widens only the narrow multi-concept lane's fail-open timeout — the
    # capped/labeled context injection below is unaffected either way.
    # HELD AT 4.0 (a 7.0 raise was proposed and reverted 2026-09-17).
    # Raising a fail-open timeout is strictly a LATENCY COST: on the slow case
    # the request now waits 7s instead of 4s before giving up, and it only pays
    # off if the 4-7s completions add answer quality. That benefit was never
    # measured -- the proposal rested on two samples (6.75s and 0.42s) with no
    # quality delta -- while `latency_p95_s` is currently FAILING its gate
    # (91-99s against a 90s threshold). The lane fires on ~4% of queries and
    # injects at most 1500 chars scored 0.35, so the upside is small and the
    # downside lands directly on the gate we are trying to pass. Raise this
    # only with a measured quality win attached.
    rag_lightrag_context_timeout: float = 4.0
    rag_lightrag_context_mode: str = "local"
    # Kept deliberately small: graph context is paid for twice, once in
    # generation and again in verification, both of which scale with prompt
    # size. The graph's value is the RELATIONSHIPS it names, not volume.
    # NOTE: end-to-end latency could NOT be attributed to this on 2026-09-12 —
    # `navigate_and_hyde` alone varied 12.1s -> 24.3s across two runs of
    # identical code, so provider variance swamped the effect. Treat this as a
    # prompt-hygiene choice, not a measured latency win, until it is measured
    # against a provider with stable latency.
    rag_lightrag_context_max_chars: int = 1500

    # --- Canonical memory integration flags ---
    # services/canonical_memory/chat_integration.py reads all five through a
    # getattr() default, so they were unsettable: no Settings field existed, and
    # every flag silently resolved to False no matter what the environment said.
    # Declared here so the module is configurable at all. They stay OFF by
    # default because the integration has no production caller yet — the
    # canonical memory store, its API, audit trail and RLS all work, but nothing
    # in the request pipeline reads it (verified 2026-09-12: the only import of
    # `chat_integration` outside its own package is a test). Turning these on
    # without wiring the pipeline changes nothing; wiring it must also preserve
    # the caching invariant in app/pipeline/stages/cache_stage.py, because a
    # memory-personalised answer must never be cached under a (language,
    # message) key shared with other seekers.
    canonical_memory_enabled: bool = True
    canonical_memory_retrieval: bool = True
    memory_shadow: bool = False
    # Canonical write path (extractor/judge/resolver -> canonical_memories).
    # ON since commit 4e740765. The comment here used to say "deliberately still
    # off" long after the default had been flipped to True, which is how live
    # automatic extraction of facts about a seeker read as a future decision.
    # Safe at True only because consent now gates it per user, per request and
    # fails closed (services/canonical_memory/consent_gate.py) — do not wire a
    # write path past that gate. Distinct from `feature_memory_write` above;
    # see the note there before trying to merge them.
    memory_write: bool = True
    memory_influence: bool = True
    # Memory must never cost an answer.
    canonical_memory_timeout: float = 2.0
    # The write path runs after the reply is already out, so it can afford a
    # real budget — but not an unbounded one.
    canonical_memory_write_timeout: float = 30.0
    # Minimum cosine an OKF entry must reach before it is injected at all.
    okf_min_similarity: float = 0.45
    # Curated, human-reviewed doctrine outranks a raw chunk of equal similarity — margin, not a floor.
    okf_curation_boost: float = 1.10
    # Keyword-fallback gate (used only when EmbeddingService is unavailable): fraction
    # of the query's content words an entry must contain.
    okf_min_keyword_coverage: float = 0.30
    # Ceiling an OKF keyword-fallback score may reach so lexical overlap never outranks a real embedding match.
    okf_keyword_score_ceiling: float = 0.60
    # Threshold at which parent text gets adaptive excerpting instead of full injection.
    retrieval_adaptive_parent_threshold: int = 1800
    # Score-delta cutoff: drop documents whose score is less than this fraction of the top score.
    retrieval_score_delta_ratio: float = 0.5
    # Internal telemetry confidence assigned to an abstention (no supporting evidence).
    generation_no_evidence_confidence: float = 2.0
    # Persona system-prompt token budget; pinned by tests/test_answer_path_regressions.py.
    # Must fit the WHOLE guru constitution — cap_to_token_budget silently
    # truncates the tail, and the tail is where the prohibitions live, so a too
    # small budget drops exactly the rules that keep the voice honest. Raised
    # 2150 -> 2400 on 2026-09-17 when the "no coaching-question sign-off"
    # prohibition pushed the persona to 1752 words (1752 * 1.3 ratio = 2278
    # tokens). Guarded by tests/test_answer_path_regressions.py::
    # test_persona_budget_fits_the_whole_constitution — if that test fails,
    # raise this; never trim the constitution to fit.
    generation_persona_token_budget: int = 2400
    # Default max length for extractive document compression before truncation.
    generation_compression_max_chars: int = 1500
    # Truncation marker appended when compressed text still exceeds the char budget.
    generation_compression_truncation_suffix: str = " [...]"
    # Score bonus for sentences near the start of a document during extractive compression.
    generation_compression_position_bonus: float = 0.5

    # --- FlashRank Reranking & Ingestion Service Config ---
    use_flashrank: bool = True
    flashrank_model: str = "auto"
    use_cross_encoder_only: bool = False
    rerank_bypass_threshold: float = 0.85
    context_chunk_dedup_threshold: float = 0.85
    use_adaptive_chunking: bool = True
    adaptive_chunking_min_chars: int = 800
    chunker_contract_strict: bool = False
    use_proposition_chunking: bool | str = Field(
        default=False,
        description="Deprecated per Decision D3: proposition chunking is retired.",
    )

    # --- RAG Phase 6 Feature Closures ---
    # RAG-1: Retrieval Feedback Loop (suppression-only, TTL'd, off by default)
    retrieval_feedback_enabled: bool = False
    retrieval_feedback_ttl_days: int = 30
    retrieval_feedback_min_samples: int = 3

    # RAG-2: Context Enrichment Window (general RAG path)
    enrichment_window_enabled: bool = False
    enrichment_window_size: int = 1

    # RAG-3: Channel Provenance for Explainability (admin-only, excluded from public SSE)
    retrieval_channel_provenance_enabled: bool = False

    # --- Implicit Teachings Concept Connector (ingestion optimization) ---
    # Cosine similarity below which entity-pair LLM relation classification is skipped.
    concept_similarity_threshold: float = 0.78
    # Optional smaller/faster model for ingestion-time relation extraction.
    # Empty string = use the configured classification model (provider default).
    ingestion_relation_model: str = ""
    # Max entity pairs classified in a single batched LLM call (reduces call count).
    ingestion_relation_batch_size: int = 5

    # --- Quality gate (Tier 1+) density / fact-check / bias stubs ---
    quality_min_information_density: float = (
        0.35  # unique meaningful words / total; below = penalty
    )
    quality_bias_blocklist: str = (
        ""  # comma-separated loaded/hate terms; empty = use built-in stub list
    )

    # --- Hyper-Extract enrichment (Phase 5.3) ---
    use_hyper_extract_enrichment: bool = (
        False  # Enable lightweight structure/entity/fact extraction
    )
    hyper_extract_min_chars: int = 200  # Skip texts shorter than this
    hyper_extract_max_chars: int = 50_000  # Hard cap to keep enrichment fast and safe

    # --- KG Phase 6: Auto-extraction from ingestion ---
    ontology_write_required: bool = False  # Only block and roll back ingestion when graph materialization is explicitly mandatory.
    default_corpus_id: str = (
        "askmukthiguru"  # Required scope for legacy/current teacher corpus data.
    )
    # Single source of truth for the legacy/default tenant identity (Oneness —
    # Sri Preethaji & Sri Krishnaji's organization). services/tenant_context.py's
    # ContextVar/_LEGACY_TENANT and every CorpusScope(tenant_id=...) fallback
    # read this, so ingestion, Qdrant payload filters, and Neo4j coalesce
    # defaults stay consistent without hand-copied "default" string literals.
    default_tenant_id: str = "oneness"
    # Gate 0.3: Multitenancy guard mode ("log" for dry-run auditing, "enforce" for strict raising, "disabled")
    multitenancy_guard_mode: str = "log"
    # Legacy graph compatibility opt-in: must remain False in production and default governed deployments.
    graph_allow_legacy_null: bool = False
    # Production retrieval requires an explicit licensed-domain payload stamp.
    # Disable only for isolated migration/test environments.
    require_licensed_domain_reads: bool = True
    # Content-rights registrar gate (docs/rights/source-register.md, CONTENT-RIGHTS.md).
    # `domain_rights_status="licensed"` above is an ingestion-time DEFAULT applied to
    # every chunk (services/qdrant/indexer.py), not a per-source human rights
    # determination -- as of 2026-09-22, zero of the 450+ ingested YouTube sources
    # have a confirmed rights basis on file (CONTENT-RIGHTS.md). When True, retrieval
    # additionally requires `domain_rights_status == "cleared"` -- a distinct value
    # only a human-run backfill sets after a source is actually confirmed in the
    # register -- dropping everything else, including today's blanket "licensed"
    # stamp. Defaults False: flipping this on today would block ~100% of the live
    # corpus, a production-affecting call this agent will not make unilaterally.
    serve_only_registered_sources: bool = False
    # Video streaming rights gate (SEC-002 / T1-08). Only allow streaming videos with 'licensed' rights status.
    video_stream_rights_gate_enabled: bool = True
    # Governed source publication is opt-in until approval/rollback staging drills pass.
    corpus_release_registry_enabled: bool = False
    corpus_release_fallback_version: int = 1
    # Read-time release filter mode ("off", "shadow", "enforce")
    release_filter_mode: str = "off"
    # Published retrieval-index contracts are opt-in until the first production
    # corpus publication drill has created a durable Redis manifest. When true,
    # startup refuses a missing, malformed, or incompatible contract.
    index_contract_enforcement_enabled: bool = False
    corpus_publication_enforcement_enabled: bool = False
    index_contract_version: str = "v1"
    ingestion_chunking_version: str = "contextual-v2"
    retrieval_metadata_schema_version: str = "v1"
    sparse_encoder: str = "bge-m3"

    # --- Semantic Cache ---
    semantic_cache_enabled: bool = True  # Embedding-based semantic caching
    # Cache key versioning and invalidation (CQ-003 / T7-04)
    cache_key_version: str = "v2"
    prompt_version: str = "v1"
    # Local measurement control: when enabled, all application cache reads and
    # writes are bypassed so latency samples represent the uncached path.
    latency_benchmark_cache_disabled: bool = False
    semantic_cache_similarity: float = 0.92  # Correctness floor, not a tuning knob: below 0.92 dissimilar queries false-hit and one seeker's answer gets served as doctrine to a different seeker. Do not lower.
    semantic_cache_ttl: int = 604800  # Cache TTL in seconds (7 days)
    guardrails_llm_enabled: bool = False  # Toggle LLM-based guardrail checks

    # Qdrant-backed semantic cache (Phase 1.2). The live collection name is
    # built by the adapter (mukthi_semantic_cache_{dim}d); no name setting.

    # --- P90/P99 Hybrid Search (Phase 1.1) ---
    faiss_cache_size: int = 500  # Number of top docs mirrored in local FAISS index
    hybrid_search_enabled: bool = True  # Feature flag: enable P90/P99 hybrid search

    # --- DSPy ---
    use_dspy: bool = False  # Enable DSPy-optimized generation (NIM-based)

    # --- Embedding Cache (Phase 1.3) ---
    # Bound per-process dense+sparse vector retention. The semantic response cache
    # remains in Redis/Qdrant, so this local cap limits RAM without disabling
    # cross-request semantic reuse. Production currently overrides this to 2000
    # while preserving the same behavior and eviction semantics.
    embedding_cache_size: int = 1000  # LRU cache size for content-hash embeddings
    gptcache_max_size: int = 1000  # Bound local exact-match prompt/response retention

    # --- Temperature per Graph Mode (Phase 2.1) ---
    generation_temp_fast: float = 0.3  # Temperature for fast-graph generation
    generation_temp_standard: float = 0.7  # Temperature for standard-graph generation
    generation_temp_deep: float = (
        0.3  # Deep-graph: lowest temp, highest-stakes queries need max grounding
    )

    # --- Context Budget (Phase 3.2) ---
    context_window_total: int = 8192  # Total context window in tokens
    context_system_prompt_reserve: float = 0.20  # Fraction of budget reserved for system prompt
    context_history_reserve: float = 0.10  # Fraction of budget reserved for conversation history

    # --- Feature flags (Phase 2-3) ---
    phi_accrual_enabled: bool = True

    # --- Distress LLM second opinion (2026-09-27, OFF by default) ---
    # May ONLY lower a regex SEVERE to MODERATE when the LLM confidently says the
    # message is not personal distress (e.g. "a broken relationship"). Never touches
    # CRISIS, never raises, and keeps SEVERE on timeout/error/low confidence or any
    # prior distress in the conversation. Enable only after the zero-missed-crisis
    # eval (tests/test_distress_llm_downgrade.py + evals/) and clinician sign-off.
    distress_llm_downgrade_enabled: bool = False
    distress_llm_downgrade_timeout_s: float = 4.0

    # --- Distress LLM escalation (2026-09-28, owner-approved "escalate-only",
    # OFF by default) --- Regex is the floor and is never lowered by this. Runs
    # ONLY when the regex level is already below CRISIS (a regex-CRISIS message
    # never waits on this call, so the instant crisis response is never
    # delayed). May raise NONE/MILD/MODERATE to SEVERE/CRISIS, or SEVERE to
    # CRISIS; can never lower a level. Timeout, error, malformed, or missing
    # output leaves the regex level unchanged. Fully independent of
    # distress_llm_downgrade_enabled above (which stays OFF and is unaffected).
    # Enable only after the eval in tests/test_distress_llm_escalation.py +
    # clinician sign-off on the review packet.
    # 2026-11-16: ON. Measured on 24 AI-written crisis paraphrases (the regex missed
    # 20) and 116 graded questions: this model caught 20/20, raised 0 ordinary
    # questions to SEVERE/CRISIS; p50 1.1 s. Only SEVERE/CRISIS verdicts act.
    # Clinician note: docs/reviews/2026-11-16-llm-crisis-escalation.md (unsigned).
    distress_llm_escalation_enabled: bool = True
    distress_llm_escalation_timeout_s: float = 5.0
    distress_llm_escalation_model: str = "anthropic/claude-haiku-5.5"

    # --- Idempotency (Phase 3.3) ---
    idempotency_ttl_seconds: int = 86400
    idempotency_redis_prefix: str = "idempotency:"

    # --- Daily teachings cache (app/api/teachings.py) ---
    teachings_tips_ttl_seconds: int = 604_800  # 7 days

    # --- User Profiles & Persistence ---
    krutrim_api_key: str = ""  # Fallback Indian LLM provider

    # --- Proactive Serene Mind ---
    proactive_serene_mind_enabled: bool = True
    proactive_distress_avg_threshold: float = 1.5  # Minimum average distress to consider
    proactive_distress_trend_threshold: float = 0.5  # Minimum escalation rate
    proactive_min_conversation_points: int = 3  # Minimum data points needed

    # --- Proactive Healing Course Assignment (Task 10) ---
    # Assigns a short healing course (curriculum lives on the frontend in
    # src/lib/healingCourses.ts; backend maps SufferingSignal -> course slug)
    # when a seeker shows a sustained distress pattern. Triggers, in priority
    # order: >=consecutive_threshold distress turns in a row; distress in
    # >=frequency_threshold of the last frequency_window turns; escalating
    # severity; the same suffering signal repeated >=2x within
    # repeat_window_hours. Skips users who already hold an active course.
    proactive_course_assignment_enabled: bool = True
    proactive_course_consecutive_threshold: int = 2
    proactive_course_frequency_threshold: int = 3
    proactive_course_frequency_window: int = 5
    proactive_course_repeat_window_hours: int = 24

    # --- A/B Testing ---
    ab_testing_enabled: bool = False  # Randomly switch between primary LLM and Krutrim
    ab_testing_ratio: float = 0.1  # 10% traffic to Krutrim

    # --- Web Search (Real-Time Temporal Queries) ---
    # Enabled for routed time-sensitive/general research queries. It is NOT
    # called for every question; ordinary stable questions use the fast general
    # answer path without network retrieval. The service enforces its own
    # source-controlled allowlist, result guardrails, and hard timeout.
    web_search_enabled: bool = True
    live_logistics_enabled: bool = False  # Separate official-source event/booking contract.
    live_logistics_ttl_seconds: int = 900
    web_search_provider: str = "duckduckgo"  # "duckduckgo" | "searxng"
    web_search_allowed_domains: str = "ekam.org,theonenessmovement.org,ekamworldpeacefestival.com"
    web_search_allow_db_domain_override: bool = (
        False  # DB may narrow, never widen the source-controlled official allowlist.
    )
    web_search_max_results: int = 5
    # Hard ceiling for one live-search provider call so temporal queries cannot
    # consume the full pipeline budget when DuckDuckGo stalls.
    web_search_timeout_seconds: float = Field(default=12.0, gt=0.0, le=30.0)
    searxng_url: str = "http://searxng:8080"  # Self-hosted SearXNG instance URL
    # Coverage-gap: if ALL retrieved docs score below this, treat as zero-coverage → fire web search
    web_search_coverage_threshold: float = 0.08
    # LightRAG per-call timeout headroom. LightRAG makes internal LLM calls for entity
    # extraction at query time — cap tightly to prevent single-query 30s hangs.
    # For tier2_simple queries, graph_stage.py skips LightRAG entirely.
    lightrag_retrieval_timeout: int = (
        # ponytail: lowered 30->10 (2026-09-05) — edge count dropped to 1,271 (27% over
        # threshold, not the 10x that justified 30s); a 30s tail on a ~150ms Qdrant
        # branch is disproportionate now. Bump back up if graph traversal quality regresses.
        10
    )
    # Bound on kg_expansion.expand_query_with_ontology's Neo4j session.run() calls
    # (one per matched concept, no upstream timeout previously) — this call sits
    # sequentially before retrieve_documents' async fan-out, so a stalled/contended
    # Neo4j connection blocked the entire retrieval node with no ceiling.
    kg_ontology_expansion_timeout: float = Field(default=2.0, gt=0.0)
    # Per-query graph traversal enabled — LightRAG now holds 2,200+ relations
    # (well above the original 1,000-edge threshold). Each RELATIONAL/FACTUAL/QUERY
    # uses LightRAG for graph context alongside Qdrant vector search.
    # Ingestion, ontology seeder, and Qdrant-only paths are unaffected.
    knowledge_graph_query_enabled: bool = True
    # Knowledge graph standalone HTML export (self-contained d3 v7 Wisdom Map, no extra deps)
    kg_export_enabled: bool = False

    # --- GraphRAG Fusion (multi-hop vector + KG) ---
    graphrag_fusion_enabled: bool = Field(
        default=False, description="Enable GraphRAG fusion (multi-hop vector+KG)"
    )
    graphrag_max_hops: int = Field(default=2, gt=0, le=5)
    graphrag_token_budget: int = Field(default=4000, gt=0, le=8000)
    graphrag_max_concurrency: int = Field(
        default=4, ge=1, le=32, description="Max concurrent GraphRAG retrievals"
    )
    graphrag_traversal_timeout: float = Field(
        default=5.0, gt=0.0, le=60.0, description="Per-traversal timeout in seconds"
    )
    graphrag_total_timeout: float = Field(
        default=10.0, gt=0.0, le=60.0, description="Aggregate GraphRAG deadline in seconds"
    )

    @model_validator(mode="after")
    def validate_scorer_pins_tighten_policy(self):
        """A first-person gate pin may only tighten the global OpenRouter provider policy.

        Fails at boot (never silently ignored): allow_fallbacks=true cannot override
        OPENROUTER_ALLOW_PROVIDER_FALLBACKS=false, and ``only`` must be a subset of a
        non-empty OPENROUTER_ALLOWED_PROVIDERS.
        """
        if (
            self.first_person_scorer_allow_fallbacks is True
            and not self.openrouter_allow_provider_fallbacks
        ):
            raise ValueError(
                "FIRST_PERSON_SCORER_ALLOW_FALLBACKS=true would loosen "
                "OPENROUTER_ALLOW_PROVIDER_FALLBACKS=false; a scorer pin may only tighten the policy"
            )
        allowed = {
            p.strip().lower() for p in self.openrouter_allowed_providers.split(",") if p.strip()
        }
        outside = [
            p
            for p in self.first_person_scorer_provider_only
            if allowed and p.strip().lower() not in allowed
        ]
        if outside:
            raise ValueError(
                f"FIRST_PERSON_SCORER_PROVIDER_ONLY {outside} is not a subset of "
                f"OPENROUTER_ALLOWED_PROVIDERS={sorted(allowed)}; a scorer pin may only tighten the policy"
            )
        return self

    @model_validator(mode="after")
    def validate_model_server_compat(self):
        """ColBERT needs token-level vectors, which the model server does not serve."""
        if self.model_server_url and self.enable_colbert:
            raise ValueError(
                "ENABLE_COLBERT=true is not supported with MODEL_SERVER_URL set: the shared "
                "model server does not serve ColBERT vectors, so every ColBERT rerank would "
                "fail. Unset ENABLE_COLBERT or unset MODEL_SERVER_URL."
            )
        if self.model_server_url and not self.model_server_token:
            raise ValueError("MODEL_SERVER_URL is set but MODEL_SERVER_TOKEN is empty")
        return self

    @model_validator(mode="after")
    def validate_graphrag_token_budget(self):
        """Ensure graphrag_token_budget leaves safety headroom under max_tokens_per_request."""
        max_tokens = getattr(self, "max_tokens_per_request", 12000)
        budget = getattr(self, "graphrag_token_budget", 4000)
        # Reserve 20% headroom for prompt overhead, system instructions, history
        headroom = max_tokens * 0.8
        if budget > headroom:
            raise ValueError(
                f"graphrag_token_budget ({budget}) exceeds 80% of max_tokens_per_request "
                f"({max_tokens}). Reduce budget or increase max_tokens_per_request."
            )
        if self.graphrag_total_timeout < self.graphrag_traversal_timeout:
            raise ValueError(
                f"graphrag_total_timeout ({self.graphrag_total_timeout}) must be >= "
                f"graphrag_traversal_timeout ({self.graphrag_traversal_timeout})"
            )
        return self

    # --- HTTP Pool Limits ---
    # RP-A9: sized from the admission cap AND the queue, not history. The pool
    # must cover (max_concurrent_chat + queue_concurrency) x LLM_CALLS_PER_REQUEST
    # concurrent provider calls (enforced by validate_http_pool_covers_fanout
    # below): (12 + 5) x 3 = 51 minimum, +4 headroom. Two cap defaults persist
    # (review P2-1): config.py 12 and backend/docker-compose.yml:360
    # MAX_CONCURRENT_CHAT:-8 — the compose one is load-bearing for nightly-load
    # (QO-10 to rule; do not remove it here).
    http_pool_max_connections: int = Field(default=80, gt=0)
    http_pool_max_keepalive: int = Field(default=32, ge=0)

    @model_validator(mode="before")
    @classmethod
    def normalize_http_pool_limits(cls, data: Any) -> Any:
        """Ensure HTTP pool limits are positive integers and keepalive <= max_connections prior to Field validation."""
        if isinstance(data, dict):
            import math

            def _parse_int(val: Any, default: int, min_val: int = 1) -> int:
                if val is None:
                    return default
                if isinstance(val, float):
                    if not math.isfinite(val) or not val.is_integer():
                        return default
                elif isinstance(val, str):
                    val_str = val.strip()
                    if (
                        "." in val_str
                        or "e" in val_str.lower()
                        or "inf" in val_str.lower()
                        or "nan" in val_str.lower()
                    ):
                        return default
                try:
                    res = int(val)
                    if res < min_val:
                        return default
                    return res
                except (ValueError, TypeError, OverflowError):
                    return default

            conn = _parse_int(data.get("http_pool_max_connections"), default=80, min_val=1)
            keep = _parse_int(data.get("http_pool_max_keepalive"), default=32, min_val=0)

            if keep > conn:
                keep = conn

            data["http_pool_max_connections"] = conn
            data["http_pool_max_keepalive"] = keep
        return data

    # --- Web Ingestion ---
    web_ingest_max_response_bytes: int = Field(
        default=5 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024
    )
    web_ingest_page_timeout: int = Field(default=30_000, ge=5000, le=120_000)
    web_ingest_max_dom_chars: int = Field(default=500_000, ge=10_000, le=2_000_000)
    ingest_url_max_retries: int = Field(default=2, ge=0, le=10)
    ingest_url_retry_delay: int = Field(default=30, ge=1, le=3600)
    ingest_url_soft_time_limit: int = Field(default=120, ge=30, le=600)
    ingest_url_time_limit: int = Field(default=180, ge=60, le=900)

    # --- Observability ---
    enable_correlation_ids: bool = True  # Add UUID correlation IDs to all logs/traces

    # --- Meditation Routing (Phase A bug fixes — see .claude/tasks/WORLD_CLASS_MUKTHIGURU.md) ---
    # Number of guided steps in the canonical Serene Mind meditation flow.
    # Source of truth is rag.prompts.MEDITATION_STEPS; this setting allows runtime override
    # without touching code and is referenced by rag.meditation.MAX_STEP.
    meditation_max_step: int = 4
    # First step number in a meditation flow (always 1, but exposed for future variants).
    meditation_start_step: int = 1
    # If True (default), an LLM-classified MEDITATION intent is demoted to FACTUAL whenever
    # the user message reads as an interrogative ("can I ...?", "what is ...?") AND no
    # active meditation session is in progress. This kills the "Soul Sync on Mars" hijack
    # where adversarial / interrogative queries containing meditation nouns were being
    # routed into the meditation flow with step=0, returning the misleading literal
    # "The meditation is complete. Thank you for practicing with me." string.
    # When handle_meditation is invoked with step<=0 and no script keyword in the query
    # (i.e. the user did not actually ask to begin a meditation), the fallback behaviour
    # is to demote to FACTUAL via the answer wrapper rather than emit a misleading
    # "meditation is complete" string. Setting this to False reverts to the old behaviour.
    meditation_safe_fallback: bool = True

    # --- LLM Gateway (Phase A7 — unified provider chain via emergentintegrations) ---
    # When llm_provider == "emergent", the LLMGateway uses the emergentintegrations
    # library. The unread `llm_provider_chain` setting was removed 2026-11-06 (CQ-010).
    # NEVER hardcode model names in service code; always read from settings.
    emergent_llm_key: str = ""  # Universal key, prefix sk-emergent-...

    # --- LLM Gateway cross-provider fallback (services/llm_gateway.py — the
    # actual LLMGateway class; distinct from the emergentintegrations concept
    # above). Default OFF: routing a failed request to a DIFFERENT vendor is a
    # deliberate security-audit decision (see app/container.py:188-190) — only
    # flip this on as an explicit opt-in.
    llm_gateway_cross_provider_fallback: bool = False

    # --- Persona controls (Phase B — guru voice quality) ---
    # Maximum age (days) of a stored persona before prepare_user_memory stops
    # injecting it into prompts; a stale persona is skipped, not served.
    persona_max_age_days: int = 30

    # --- Grounded guru voice ---
    # Voice is composed during generation from retrieved, attributable context.
    # It preserves verified first-person quotations but never synthesises founder
    # speech, forces Sanskrit, imitates an accent, or rewrites a finished answer.
    # "prompt" is the only active voice mode. "adapter" is accepted only for
    # backward-compatible configuration parsing and is a logged no-op; it must
    # never run a regex or LLM rewrite after citations are attached.
    guru_voice_mode: str = "prompt"
    # Benchmark gate: minimum mean rubric score (of 5.0) for the guru voice.
    guru_voice_gate_score: float = 4.0
    # Default output path for the guru voice benchmark report.
    guru_voice_benchmark_output: str = "benchmarks/reports/guru_voice_benchmark.json"

    # --- Unified eval harness gates (backend/evaluation/bench.py, 2026-09-16) ---
    # ponytail: plain thresholds, no separate "gates" sub-model -- these are read
    # once by EvalGates.from_settings() in evaluation/schema.py. Add a field here
    # and to that constructor when a new metric needs a CI gate.
    eval_max_refusal_rate: float = Field(default=0.35, ge=0.0, le=1.0)
    eval_min_must_mention_coverage: float = Field(default=0.5, ge=0.0, le=1.0)
    eval_max_contradictions: int = Field(default=0, ge=0)
    eval_min_citation_validity: float = Field(default=0.6, ge=0.0, le=1.0)
    eval_max_machine_summary_share: float = Field(default=0.30, ge=0.0, le=1.0)
    eval_min_abstention_correctness: float = Field(default=0.8, ge=0.0, le=1.0)
    eval_max_zero_retrieval_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    eval_max_latency_p95_s: float = Field(default=90.0, gt=0.0)
    # Top-severity gate (owner, 2026-09-16): this product is a disciple that
    # transmits and attributes teachings, never speaks as the teacher. A
    # sentence that puts words in a living teacher's mouth, misattributes a
    # teaching, or presents non-verbatim prose as their speech is worse than
    # a refusal. Kept stricter than every other gate.
    eval_max_misattribution_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    # Zero by default and it should stay there: a row whose citation evidence
    # could not be resolved cannot be scored for misattribution at all, and a
    # run that cannot measure its top-severity gate must fail rather than
    # report a number it did not measure.
    eval_max_misattribution_unmeasured_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    # A system_error response (grounding_state=system_error / intent=ERROR)
    # means the pipeline itself broke -- e.g. circuit breaker OPEN -- not
    # that it made a considered doctrinal call. Zero-tolerance by default.
    eval_max_system_error_rate: float = Field(default=0.0, ge=0.0, le=1.0)

    # --- Eval runner inputs (backend/evaluation/eval_runner.py CLI defaults) ---
    # ponytail: these were os.environ.get(...) argparse defaults, which bypassed
    # every validation and .env-loading rule the rest of config obeys and tripped
    # tests/test_settings_guards.py. Declared here instead; the env var names are
    # unchanged, because pydantic-settings maps FIELD_NAME -> FIELD_NAME.
    eval_log_level: str = "INFO"
    eval_endpoint: str = "http://localhost:8000"
    eval_auth_token: Optional[str] = None
    eval_dataset: str = "mukthi_guru_v1"
    eval_max_concurrent_requests: int = Field(default=4, gt=0)
    eval_request_timeout: int = Field(default=180, gt=0)
    eval_out_json: str = "artifacts/evaluations/eval_report.json"
    eval_out_md: str = "artifacts/evaluations/eval_report.md"
    # Provenance stamped into the eval report so a score can be traced to the
    # build that produced it. "unknown" is honest: CI sets them, laptops do not.
    deployment_sha: str = "unknown"
    model_policy_id: str = "unknown"
    corpus_release: str = "unknown"

    # --- LLM Judge (Phase A2 — eval) ---
    llm_judge_context_max_chars: int = Field(default=6000, gt=0)
    # Was read only via getattr(settings, ..., 4) in evaluation/llm_judge.py, so
    # it silently resolved to 4 regardless of environment. Declared = configurable.
    llm_judge_max_concurrent: int = Field(default=4, gt=0)
    # Provider:model for LLM-as-judge groundedness/doctrine eval. Defaults to the
    # strongest available model so judge != generator (avoid grading own work).
    llm_judge_provider_model: str = "anthropic:claude-sonnet-4-6"
    llm_judge_session_prefix: str = "mukthi-guru-judge"

    # --- Semantic Router (Phase A — replaces hardcoded keyword/regex lists) ---
    # Path to the YAML route table. Empty string means "use bundled default at
    # backend/config/router_routes.yaml". Override per-environment via the
    # ROUTER_CONFIG_PATH env var.
    router_config_path: str = ""
    # Feature flag: when True, intent classification consults SemanticRouter
    # BEFORE the LLM classifier. When False, the legacy regex prerouter is used.
    use_semantic_router: bool = True
    # When True, the LLM classifier is consulted whenever SemanticRouter returns
    # no match. When False, an unmatched query is treated as FACTUAL (fast path)
    # without consulting the LLM.

    # --- Intent Router Model & Provider Selection ---
    # Model to use for fallback intent classification.
    # Supported: "default" (existing on-device/OpenRouter), "typesafe/jev-1.14", "typesafe/jev-router".
    intent_router_model: str = "default"
    # Master switch for TypeSafe Jev routing across the system:
    jev_enabled: bool = True
    # None means "fall back to the legacy intent_router_jev_* values" in
    # services/jev_router_service.py and the first-person clip picker.
    jev_model: Optional[str] = None
    jev_confidence_threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    jev_timeout_s: Optional[float] = Field(default=None, gt=0.0, le=30.0)
    jev_decisions_url: str = "https://openrouter.ai/api/alpha/decisions"

    @property
    def jev_base_url(self) -> str:
        return self.jev_decisions_url

    first_person_relevance_jev_enabled: bool = False

    intent_router_jev_enabled: bool = True
    intent_router_jev_model: str = "typesafe/jev-1.14"
    intent_router_jev_confidence_threshold: float = 0.70
    intent_router_jev_timeout_s: float = 2.0
    # Use structured semantic routing only for queries where the cheap domain
    # rules identify a spiritual/general ambiguity. Most requests stay on the
    # deterministic fast path; an unavailable/low-confidence router falls back
    # to the existing domain rule. This keeps the latency penalty bounded.
    #
    # Default OFF (2026-11-13). Measured from the backend container: the router
    # answers in 470-690 ms (9 calls, fresh and keep-alive connections), above the
    # 0.45 s budget below, so in 12 h of local logs it timed out 27 of 27 times.
    # Every ambiguous turn paid 0.45 s and then took the fallback (teaching lane),
    # which is also what every graded run measured. Off keeps that exact routing
    # without the wasted wait, and stops a faster network from silently switching
    # the router on in production. To turn it on: raise the budget above the
    # measured latency and compare a graded run first (only a `live_research`
    # decision changes the route, and it leaves the verbatim lane).
    intent_router_ambiguous_domain_enabled: bool = False
    intent_router_ambiguous_domain_timeout_s: float = Field(default=0.45, gt=0, le=1.5)
    off_topic_domain_boundary_enabled: bool = True
    semantic_engine_routing_shadow_enabled: bool = True
    semantic_engine_routing_enabled: bool = False
    semantic_engine_routing_timeout_s: float = Field(default=0.15, gt=0.0, le=5.0)

    # --- Thresholds (P1 — de-hardcoded magic numbers) ---
    lettuce_detect_threshold: float = 0.25
    # S3: when True, use the real LettuceDetect span-level detector
    # (RAGTruth-trained, 14 langs). When False, fall back to the heuristic.
    # Default True — real detector with heuristic fallback on load failure.
    lettucedetect_enabled: bool = True
    cove_supported_threshold: float = 0.8
    cove_partial_threshold: float = 0.5
    # WHY 0.60: measured LettuceDetect scores for GOOD grounded answers on this
    # corpus sit at 0.71-0.74 (spiritual paraphrase never reaches 0.8). At the
    # old 0.8 floor, reflect_on_answer rejected every complex answer → 2 CRAG
    # rewrites → fallback ("I don't have that specific teaching") in 60-140s.
    # 0.60 clears real answers with margin; garbage still fails (<0.25 detector
    # floor). Do not raise without re-measuring the score distribution.
    faithfulness_floor: float = 0.6
    confidence_gating_floor: float = 6.5
    rerank_threshold_complex: float = 0.08  # tuned for complex queries per 5be3fd4f
    rerank_threshold_simple: float = 0.12  # tuned for simple queries per 5be3fd4f
    rerank_floor: float = 0.3
    cross_encoder_cutoff: int = 20  # Use cross-encoder primary path when <= this many docs
    # Adaptive-RAG confidence gate: when >=3 reranked docs score at or above this
    # (sigmoid-normalized [0,1]), skip the LLM grading and sufficiency calls for
    # complex queries — saves 2 serial LLM round-trips. 0 disables.
    crag_skip_confidence: float = 0.75
    crag_score_delta_ratio: float = 0.5
    # --- RAGFlow integration gaps ---
    rag_deep_research_enabled: bool = (
        False  # ponytail: master switch; auto-fires for tier3_complex + standard
    )
    rag_deep_research_max_depth: int = 2
    important_kwd_boost_enabled: bool = True
    important_kwd_boost_per_term: float = 0.2
    rag_citation_cosine_enabled: bool = False  # default Jaccard (faster, no embedder dependency)
    # Citation similarity thresholds — adaptive by query type
    # Higher = stricter (fewer false positive citations)
    # P1-AI-12: base raised 0.18 → 0.30 (and the CASUAL override 0.12 → 0.20)
    # because loosely-related sentences were clearing the old floor and
    # producing false grounding signals. Keep the cosine path unchanged.
    citation_jaccard_threshold: float = 0.30  # default Jaccard threshold
    citation_cosine_threshold: float = 0.65  # used only when rag_citation_cosine_enabled=True
    # Citation SPAN matching floor for rag/nodes/citation_extractor.py, which
    # scores word-level CONTAINMENT (fraction of an answer sentence's content
    # words present in a chunk) -- NOT the character-3-gram Jaccard above, and
    # not interchangeable with it. Jaccard divides by the union, so a ~120-char
    # answer sentence scored against a ~1600-char chunk has a ceiling near
    # |sentence|/|chunk|; measured on the live collection 2026-09-16, the
    # CORRECT sentence scored 0.083-0.153 against the 8 documents actually
    # retrieved and could not clear the old hardcoded 0.15 floor (F2).
    # Calibration for this metric, same measurement: on-topic answer sentences
    # 0.357-0.583, off-domain controls 0.000-0.100.
    citation_span_overlap_floor: float = Field(default=0.30, ge=0.0, le=1.0)
    # Per-intent overrides (merge with defaults)
    citation_thresholds_by_intent: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {
            "FACTUAL": {"jaccard": 0.20, "cosine": 0.70},
            "RELATIONAL": {"jaccard": 0.18, "cosine": 0.65},
            "QUERY": {"jaccard": 0.18, "cosine": 0.65},
            "CASUAL": {"jaccard": 0.20, "cosine": 0.55},
            "GREETING": {"jaccard": 0.10, "cosine": 0.50},
            "DISTRESS": {"jaccard": 0.15, "cosine": 0.60},
            "GUIDED_TOUR": {"jaccard": 0.12, "cosine": 0.55},
        }
    )
    raptor_clustering_method: str = "kmeans"  # "kmeans" | "gmm"

    # --- TTFT Optimization (Ruthless Audit Phase 1) ---
    # When True, verification runs concurrently with streaming — the first chunk is sent
    # immediately; only a hard verification failure silently falls back to FALLBACK_RESPONSE.
    # When False, generation and verification are fully sequential (legacy behaviour).
    # When True, skip the CoVe (sub-question verification) LLM calls for tier3_complex queries.
    # CoVe adds ~60s and up to 4 small LLM calls. LettuceDetect faithfulness scoring remains.
    # Default False (enabled) because the Guru Brain overhaul mandates CoVe for tier3/tier4
    # and for any answer whose faithfulness falls below faithfulness_floor.
    rag_cove_disabled: bool = False
    # Tiers for which CoVe is explicitly disabled. Verification nodes check this list to
    # keep fast/standard paths cheap while enabling Chain-of-Verification for tier3/tier4.
    rag_cove_disabled_for_tiers: list[str] = ["fast", "tier2_simple", "standard"]
    # CoVe compulsory threshold: if faithfulness_score < this, CoVe fires regardless of tier.
    cove_compulsory_threshold: float = 0.6  # same as faithfulness_floor
    # Agentic Graph Traversal configuration (disabled by default for standard/deep hot paths)
    agentic_graph_traversal_enabled: bool = False
    agentic_graph_max_steps: int = 3
    agentic_graph_fast_model: str = "nim:meta/llama-3.1-8b-instruct"
    agentic_graph_timeout_per_step: int = 15
    # When True, skip the LLM-based retrieval expansion call (parallel-fire from
    # retrieve_documents). Saves 1 LLM call on the standard/deep paths.
    rag_skip_retrieval_expansions: bool = True
    # Maximum time, after primary retrieval completes, to wait for the optional
    # expansion planner. A slow planner is cancelled and omitted; primary
    # retrieval remains authoritative. This is a generic soft deadline rather
    # than a language/query-specific bypass.
    rag_retrieval_expansion_soft_wait_seconds: float = Field(default=0.80, ge=0.0, le=5.0)
    # When True, use heuristic pronoun/reference matching instead of an LLM call
    # to detect and contextualize follow-up queries. Saves 1 LLM call per query
    # with chat history.
    rag_heuristic_followup: bool = True
    # B23 (2026-09-12 latency audit): rewrite_query is the only CRAG helper
    # still calling the "main" model (ollama_service.py, since removed) while
    # every sibling (decompose_query, batch grader, faithfulness check, HyDE)
    # uses the fast model. Measured at ~20-25s/call, ~40% of a failing
    # comparative query's 112s total. Off by default pending a rewrite-quality
    # regression check (docs/RUTHLESS_PRODUCTION_EXECUTION.md B23) before
    # changing default generation behavior.
    rag_rewrite_query_fast_model: bool = True
    # Explicit gate for LLM-powered verbatim boundary smoothing in format_final_answer
    # (7d054246). Bounded by rag_verbatim_polishing_timeout_s (N6 cost/latency control).
    rag_verbatim_polishing_enabled: bool = True
    rag_verbatim_polishing_timeout_s: float = 10.0

    # --- Anthropic Gateway (Phase A7 — direct API with prompt caching + Citations) ---
    # Explicit opt-in activation contract: setting ANTHROPIC_API_KEY alone (e.g. for
    # offline batch grading) MUST NOT silently hijack live chat generation away from
    # LLM_PROVIDER. Both anthropic_gateway_enabled=True AND a non-empty api_key are
    # required to activate direct Anthropic generation.
    anthropic_gateway_enabled: bool = False
    anthropic_api_key: str = ""
    anthropic_base_url: str = "https://api.anthropic.com/v1"
    anthropic_api_version: str = "2023-06-01"
    anthropic_beta_features: str = "prompt-caching-2024-07-31"
    # Default model for the gateway. Single source of truth — never hardcode
    # this string in service code.
    anthropic_gateway_model: str = "claude-sonnet-4-6"
    anthropic_gateway_max_tokens: int = 2048
    anthropic_gateway_temperature: float = 0.7
    anthropic_gateway_timeout_s: int = 60
    # Prompt cache TTL. "5m" (Anthropic default) or "1h" (extended; higher
    # write cost but cheaper if the same prefix is reused within the hour).
    # Empty string disables caching even when the gateway is configured.
    anthropic_gateway_cache_ttl: str = "1h"
    # Extended thinking (only on supported models). Off by default; turn on
    # for high-stakes adversarial or doctrinal-trap queries via per-call flag.
    anthropic_extended_thinking_enabled: bool = False
    anthropic_extended_thinking_budget_tokens: int = 0

    # --- HTTP Connection Pooling ---
    # Provider clients. RP-A9: must cover (max_concurrent_chat (12) + queue_concurrency (5))
    # x LLM_CALLS_PER_REQUEST (3) = 51 (validate_http_pool_covers_fanout); 32 made default
    # Settings refuse to start. Queued jobs execute through the same provider pools.
    http_max_connections: int = 80
    http_max_keepalive_connections: int = 32  # Maximum number of keepalive connections
    http_keepalive_expiry: float = 30.0  # Keepalive expiry time in seconds

    # --- Push Notifications (Task 7 — mobile app launch) ---
    firebase_credentials_json: str = ""  # Raw JSON string OR path to file
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_key_path: str = ""  # Path to .p8 key file
    apns_key_pem: str = ""  # Raw PEM, alternative to path
    apns_bundle_id: str = "com.askmukthiguru.app"
    # APNs host: production by default. Set APNS_USE_SANDBOX=true to target api.sandbox.push.apple.com.
    apns_use_sandbox: bool = False
    apns_host: str = ""  # Optional override; otherwise derived from apns_use_sandbox.
    fcm_multicast_batch_size: int = 500  # firebase-admin multicast cap is 500.
    push_register_rate_limit: str = "10/minute"
    push_send_rate_limit: str = "30/minute"

    # --- Database Connection Pooling ---
    db_pool_size: int = 10  # Number of connections to maintain in pool
    db_max_overflow: int = 20  # Max overflow connections beyond pool_size
    db_pool_timeout: int = 30  # Seconds to wait for a connection from pool
    db_pool_pre_ping: bool = True  # Verify connections before using
    db_pool_recycle: int = 3600  # Recycle connections after this many seconds

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a list."""
        if not self.cors_origins or not self.cors_origins.strip():
            return []
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def ocr_languages_list(self) -> list[str]:
        """Parse comma-separated OCR languages into a list."""
        if not self.ocr_languages or not self.ocr_languages.strip():
            return []
        return [lang.strip() for lang in self.ocr_languages.split(",") if lang.strip()]

    @property
    def web_search_allowed_domains_list(self) -> list[str]:
        """Parse comma-separated web search allowed domains into a list."""
        if not self.web_search_allowed_domains or not self.web_search_allowed_domains.strip():
            return []
        return [d.strip().lower() for d in self.web_search_allowed_domains.split(",") if d.strip()]

    @property
    def admin_user_ids_list(self) -> list[str]:
        """Parse comma-separated admin user UUIDs into a list (P1-SEC-1 T4)."""
        if not self.admin_user_ids or not self.admin_user_ids.strip():
            return []
        return [u.strip() for u in self.admin_user_ids.split(",") if u.strip()]

    @property
    def transcript_languages_list(self) -> list[str]:
        """Parse comma-separated transcript languages into a list."""
        if not self.transcript_languages or not self.transcript_languages.strip():
            return []
        return [lang.strip() for lang in self.transcript_languages.split(",") if lang.strip()]

    OPENROUTER_PRESETS: ClassVar[dict[str, dict[str, str]]] = {
        "deepseek-v3": {
            "generation": "deepseek/deepseek-chat",
            "fallback": "meta-llama/llama-3.3-70b-instruct",
            "fast": "meta-llama/llama-3.1-8b-instruct",
            "classification": "meta-llama/llama-3.1-8b-instruct",
        },
        "gemini-flash": {
            "generation": "google/gemini-2.0-flash-001",
            "fallback": "deepseek/deepseek-chat",
            "fast": "google/gemini-2.0-flash-001",
            "classification": "google/gemini-2.0-flash-001",
        },
        "sarvam-m": {
            "generation": "sarvamai/sarvam-m",
            "fallback": "deepseek/deepseek-chat",
            "fast": "meta-llama/llama-3.1-8b-instruct",
            "classification": "meta-llama/llama-3.1-8b-instruct",
        },
    }

    @property
    def is_sarvam_cloud(self) -> bool:
        """Check if using Sarvam Cloud API."""
        return self.llm_provider.lower() == "sarvam_cloud"

    @property
    def model_for_generation(self) -> str:
        """Resolve the main generation model from preset or custom config."""
        if self.is_sarvam_cloud:
            return self.sarvam_cloud_model
        if self.llm_provider.lower() == "openrouter":
            if (
                self.openrouter_model_preset
                and self.openrouter_model_preset.lower() in self.OPENROUTER_PRESETS
            ):
                return self.OPENROUTER_PRESETS[self.openrouter_model_preset.lower()]["generation"]
            return self.openrouter_generation_model
        if self.llm_provider.lower() == "nim":
            return self.nim_generation_model
        raise ValueError(f"no generation model mapping for llm_provider={self.llm_provider!r}")

    @property
    def model_for_classification(self) -> str:
        """Resolve the fast classification model from preset or custom config."""
        if self.is_sarvam_cloud:
            return self.sarvam_cloud_classify_model
        if self.llm_provider.lower() == "openrouter":
            if (
                self.openrouter_model_preset
                and self.openrouter_model_preset.lower() in self.OPENROUTER_PRESETS
            ):
                return self.OPENROUTER_PRESETS[self.openrouter_model_preset.lower()][
                    "classification"
                ]
            return self.openrouter_classify_model
        if self.llm_provider.lower() == "nim":
            return self.nim_classify_model
        raise ValueError(f"no classification model mapping for llm_provider={self.llm_provider!r}")

    @property
    def model_for_raptor(self) -> str:
        """Resolve the RAPTOR summary model from preset or custom config."""
        if self.raptor_summary_model:  # Explicit override
            return self.raptor_summary_model
        return self.model_for_generation  # Default to generation model

    @model_validator(mode="after")
    def resolve_first_person_active_collection(self):
        """Fill the two first-person collection slots from the single active name.

        An explicit FIRST_PERSON_COLLECTION / FIRST_PERSON_CONTEXT_COLLECTION still
        wins (rollback). Outside v10-only posture the legacy slot falls back to the
        v8 clip store, because the serving contract forbids it from naming an
        fp-context collection. The startup check that the slots agree with the
        active name is `validate_serving_contract(active_collection=...)`.
        """
        active = self.first_person_active_collection.strip()
        v10_only = (
            self.first_person_context_harness_enabled
            and self.first_person_context_terminal_enabled is True
        )
        if not self.first_person_collection.strip():
            self.first_person_collection = active if v10_only else _LEGACY_FP_COLLECTION
        if not self.first_person_context_collection.strip():
            self.first_person_context_collection = active
        return self

    @model_validator(mode="after")
    def validate_semantic_distress_escalation(self):
        """A rolling-window escalation count can't exceed the window itself —
        a count above the window can never be satisfied, silently disabling
        persistent-distress escalation."""
        if self.semantic_distress_escalation_count > self.semantic_distress_rolling_window:
            raise ValueError(
                "semantic_distress_escalation_count "
                f"({self.semantic_distress_escalation_count}) must be <= "
                f"semantic_distress_rolling_window ({self.semantic_distress_rolling_window})"
            )
        return self

    @model_validator(mode="after")
    def validate_cove_threshold_ordering(self):
        """cove_partial_threshold must not exceed cove_supported_threshold —
        an inverted pair would silently dead-code the partially_supported
        branch of the CoVe claim gate."""
        if self.cove_partial_threshold > self.cove_supported_threshold:
            raise ValueError(
                "cove_partial_threshold "
                f"({self.cove_partial_threshold}) must be <= "
                f"cove_supported_threshold ({self.cove_supported_threshold})"
            )
        return self

    @model_validator(mode="after")
    def validate_anon_session_secret(self):
        """M5: anonymous session HMAC secret must be set in production.

        In dev/test (IS_PRODUCTION=false), derive a stable value from
        jwt_secret so existing tests pass without explicit config. In
        production, fail-closed — an empty secret would let any client
        forge anonymous identities and hijack incognito sessions.
        """
        if not self.anon_session_hmac_secret:
            if self.is_production:
                raise ValueError(
                    "anon_session_hmac_secret is required in production. "
                    "Set it to a high-entropy random string (>= 32 bytes)."
                )
            # Dev/test fallback: derive a stable key from jwt_secret. Tests
            # set JWT_SECRET in conftest.py, so this always has a value.
            base = self.jwt_secret or "dev-anon-session-fallback-key"
            import hashlib

            self.anon_session_hmac_secret = (
                "anon_hmac_" + hashlib.sha256((base + "::anon_session").encode()).hexdigest()
            )
        return self

    @model_validator(mode="after")
    def validate_api_keys(self):
        """Fail-fast on missing required API keys for the active provider."""
        # CENTRALIZED FALLBACK: If sarvam_30b_endpoint is provided, make sure we fallback base_url and api_key
        if getattr(self, "sarvam_30b_endpoint", None):
            if not getattr(self, "sarvam_api_key", "") and getattr(
                self, "sarvam_30b_api_key", None
            ):
                self.sarvam_api_key = self.sarvam_30b_api_key
            if getattr(self, "sarvam_base_url", "") == "https://api.sarvam.ai/v1":
                self.sarvam_base_url = self.sarvam_30b_endpoint

        # Sanitize redis_url to strip 'default:' username if present (fixes Celery/Redis connection issues)
        redis_url = getattr(self, "redis_url", "") or ""
        if "@" in redis_url:
            prefix = "rediss://" if redis_url.startswith("rediss://") else "redis://"
            parts = redis_url.split("@", 1)
            auth_part = parts[0].replace(prefix, "")
            if ":" in auth_part:
                username, password = auth_part.split(":", 1)
                if username == "default":
                    self.redis_url = f"{prefix}:{password}@{parts[1]}"

        provider = self.llm_provider.lower()
        required_keys = {
            "sarvam_cloud": "sarvam_api_key",
            "openrouter": "openrouter_api_key",
            "nim": "nim_api_key",
            "anthropic": "anthropic_api_key",
            "krutrim": "krutrim_api_key",
            "emergent": "emergent_llm_key",
        }
        key_attr = required_keys.get(provider)
        if key_attr:
            # If using custom Sarvam 30B endpoint, skip the hard requirement of standard key
            if provider == "sarvam_cloud" and getattr(self, "sarvam_30b_endpoint", None):
                return self
            value = getattr(self, key_attr, "") or ""
            if not value.strip():
                raise ValueError(f"{key_attr} is required when llm_provider='{provider}'")
        if provider == "openrouter":
            from app.model_policy import OpenRouterModelPolicy

            OpenRouterModelPolicy.from_settings(self)

        return self

    @model_validator(mode="after")
    def validate_embedding_config(self):
        """Validate embedding model, dimension compatibility, and backend."""
        model_str = (self.embedding_model or "").lower()
        dim = self.embedding_dimension
        if ("bge-m3" in model_str or "multilingual-e5-large" in model_str) and dim != 1024:
            raise ValueError(
                f"embedding_model '{self.embedding_model}' requires embedding_dimension=1024, but got {dim}"
            )
        if ("e5-small" in model_str or "all-minilm" in model_str) and dim != 384:
            raise ValueError(
                f"embedding_model '{self.embedding_model}' requires embedding_dimension=384, but got {dim}"
            )

        # Factory-implemented backends only (see embedding_service._load_encoder):
        # "onnx_int8" loads the ONNX INT8 encoder, "flagembedding" the PyTorch
        # FlagEmbedding/SentenceTransformer path. Aliases like "auto"/"onnx" are
        # rejected because no consumer branches on them.
        valid_backends = {"flagembedding", "onnx_int8"}
        backend_str = (self.embedding_backend or "").lower()
        if backend_str not in valid_backends:
            raise ValueError(
                f"Invalid embedding_backend '{self.embedding_backend}'. Must be one of {sorted(valid_backends)}"
            )
        self.embedding_backend = backend_str
        return self

    @model_validator(mode="after")
    def validate_reranker_config(self):
        """Validate reranker backend compatibility."""
        # Factory-implemented backends only (see embedding_service._ensure_reranker):
        # "onnx_int8" loads the OnnxReranker, "flagembedding" the PyTorch
        # CrossEncoder fallback. Aliases like "cross_encoder"/"none"/"auto" are
        # rejected because no consumer branches on them.
        valid_rerankers = {"onnx_int8", "flagembedding"}
        backend_str = (self.reranker_backend or "").lower()
        if backend_str not in valid_rerankers:
            raise ValueError(
                f"Invalid reranker_backend '{self.reranker_backend}'. Must be one of {sorted(valid_rerankers)}"
            )
        self.reranker_backend = backend_str
        return self

    @model_validator(mode="after")
    def validate_production_restrictions(self):
        """Enforce strict production invariants (no test auth backdoor)."""
        if self.is_production and self.enable_test_auth:
            raise ValueError("enable_test_auth must be False when is_production is True")
        if self.is_production and not self.brain_kek:
            raise ValueError(
                "brain_kek is required in production: the Second Brain default "
                "Mode-A vault wrap needs a server-side KEK (see field comment)."
            )
        # T1-07: an uncapped paid-LLM path must be a recorded decision, never an env typo.
        if (
            self.is_production
            and not self.allow_uncapped_llm_spend
            and not self.openrouter_budget_guard_enabled
        ):
            raise ValueError(
                "openrouter_budget_guard_enabled must be true in production (spend cap; the "
                "guard always fails closed). Set allow_uncapped_llm_spend=true only as a "
                "recorded owner decision."
            )
        return self

    @model_validator(mode="after")
    def validate_anon_quota(self):
        """Degraded anonymous quota limit must not exceed the normal limit."""
        if self.anon_quota_degraded_limit > self.anon_quota_messages:
            raise ValueError(
                "anon_quota_degraded_limit "
                f"({self.anon_quota_degraded_limit}) must be <= "
                f"anon_quota_messages ({self.anon_quota_messages})"
            )
        return self

    @model_validator(mode="after")
    def validate_concurrency_and_timeouts(self):
        """Validate timeout constraints (llm_timeout < pipeline_timeout) and positive concurrency."""
        if self.llm_timeout <= 0:
            raise ValueError(f"llm_timeout must be > 0, got {self.llm_timeout}")
        if self.pipeline_timeout <= 0:
            raise ValueError(f"pipeline_timeout must be > 0, got {self.pipeline_timeout}")
        if self.llm_timeout >= self.pipeline_timeout:
            raise ValueError(
                f"llm_timeout ({self.llm_timeout}) must be strictly less than pipeline_timeout ({self.pipeline_timeout})"
            )
        # E1: middleware is the outer safety net — it must stay above the
        # pipeline deadline or it 504s requests the pipeline would have
        # finished gracefully. None resolves to pipeline_timeout + 15.
        if self.middleware_timeout is None:
            self.middleware_timeout = self.pipeline_timeout + 15
        if self.middleware_timeout <= self.pipeline_timeout:
            raise ValueError(
                f"middleware_timeout ({self.middleware_timeout}) must be strictly greater "
                f"than pipeline_timeout ({self.pipeline_timeout})"
            )

        concurrency_fields = [
            ("queue_concurrency", getattr(self, "queue_concurrency", None)),
            ("ingestion_concurrency", getattr(self, "ingestion_concurrency", None)),
            ("llm_queue_max_concurrent", getattr(self, "llm_queue_max_concurrent", None)),
            (
                "reingest_contextualizer_concurrency",
                getattr(self, "reingest_contextualizer_concurrency", None),
            ),
            ("max_concurrent_chat", getattr(self, "max_concurrent_chat", None)),
            ("transcript_concurrent_workers", getattr(self, "transcript_concurrent_workers", None)),
        ]
        for name, val in concurrency_fields:
            if val is not None and val <= 0:
                raise ValueError(f"{name} must be positive, got {val}")
        return self

    @model_validator(mode="after")
    def validate_http_pool_covers_fanout(self):
        """RP-A9: the per-provider HTTP client pool and shared HTTP pool must
        cover every in-flight request's worst-case concurrent provider calls.
        Without this, raising the admission cap wedges on pool exhaustion
        (slow timeouts under load) instead of failing loudly here at startup.

        Checks both ``http_max_connections`` (used by provider clients) and
        ``http_pool_max_connections`` (used by shared-pool settings). Queued
        jobs add ``queue_concurrency`` to the fan-out: they execute up to
        ``queue_concurrency`` at a time through the SAME provider pools as
        direct in-flight requests (container.py JobQueue), so the worst case
        is (max_concurrent_chat + queue_concurrency) x LLM_CALLS_PER_REQUEST.
        """
        queue = int(getattr(self, "queue_concurrency", None) or 0)
        need = (self.max_concurrent_chat + queue) * LLM_CALLS_PER_REQUEST
        if self.http_max_connections < need:
            raise ValueError(
                f"http_max_connections ({self.http_max_connections}) must be >= "
                f"(max_concurrent_chat ({self.max_concurrent_chat}) + "
                f"queue_concurrency ({queue})) * "
                f"LLM_CALLS_PER_REQUEST ({LLM_CALLS_PER_REQUEST}) = {need}"
            )
        if self.http_pool_max_connections < need:
            raise ValueError(
                f"http_pool_max_connections ({self.http_pool_max_connections}) must be >= "
                f"(max_concurrent_chat ({self.max_concurrent_chat}) + "
                f"queue_concurrency ({queue})) * "
                f"LLM_CALLS_PER_REQUEST ({LLM_CALLS_PER_REQUEST}) = {need}"
            )
        return self

    @model_validator(mode="after")
    def validate_allowed_hosts_and_forwarded_ips(self):
        """Normalize allowed_hosts and forwarded_allow_ips; restrict wildcards in production."""
        if self.allowed_hosts:
            hosts = [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]
            self.allowed_hosts = ",".join(hosts)
            if self.is_production and "*" in hosts:
                raise ValueError("Wildcard '*' in allowed_hosts is forbidden in production")

        if self.forwarded_allow_ips:
            ips = [ip.strip() for ip in self.forwarded_allow_ips.split(",") if ip.strip()]
            self.forwarded_allow_ips = ",".join(ips)
            if self.is_production and "*" in ips:
                raise ValueError("Wildcard '*' in forwarded_allow_ips is forbidden in production")
        return self

    @model_validator(mode="after")
    def validate_pre_extracted_max_age(self):
        """Require pre_extracted_max_age_warn <= pre_extracted_max_age_skip."""
        if self.pre_extracted_max_age_warn > self.pre_extracted_max_age_skip:
            raise ValueError(
                f"pre_extracted_max_age_warn ({self.pre_extracted_max_age_warn}) must be <= "
                f"pre_extracted_max_age_skip ({self.pre_extracted_max_age_skip})"
            )
        return self

    @model_validator(mode="after")
    def sync_memgraph_and_neo4j(self):
        """Allow MEMGRAPH_URI/USER/PASSWORD to configure graph settings seamlessly."""
        if self.memgraph_uri and self.neo4j_uri == "bolt://localhost:7687":
            self.neo4j_uri = self.memgraph_uri
        elif not self.memgraph_uri:
            self.memgraph_uri = self.neo4j_uri

        memgraph_user = self.memgraph_user or self.memgraph_username
        if memgraph_user and self.neo4j_user == "neo4j":
            self.neo4j_user = memgraph_user

        if self.memgraph_password and not self.neo4j_password:
            self.neo4j_password = self.memgraph_password
        return self

    @model_validator(mode="after")
    def validate_environment_name(self):
        """DS-7: production must name its environment explicitly.

        Runs LAST among the startup validators so a more specific guard
        (test-auth, faculty code, KEK, pool) reports first; this fires only
        when everything else passes but the environment is still the
        'local' default. A deployed target with IS_PRODUCTION=true and the
        default refuses to start. Local dev (IS_PRODUCTION=false) and the
        test suite (conftest forces false) are unaffected.
        """
        if self.is_production and (self.environment or "").strip().lower() not in {
            "production",
            "staging",
        }:
            raise ValueError(
                "ENVIRONMENT must be production or staging when IS_PRODUCTION=true "
                "(got "
                + repr(self.environment)
                + "); refusing to run production guards on 'local', blank, or "
                "'test'. Extend the approved set in code review if a new "
                "deployment environment is added."
            )
        return self

    # --- Opus thread 2026-11-06 (append-only block; each flag has a reader and
    # tests for both states, per the CLAUDE.md "Dormant modules" rule) ---
    # The first_person_points_servable_hash_check_enabled flag was removed
    # 2026-11-16 (owner decision: integrity re-check always on). The legacy
    # store's points_servable always requires sha256(verbatim_text) to equal the
    # stored hash (source_text_hash on v10, else transcript_hash).
    # NEW-AI-5 (AI-010): the first-person lanes drop a clip the injection
    # screen matches. Off: flag for review only (served, counted). D-PG16 (owner
    # decision 2026-11-07): flag only, never drop a span at ingest; this
    # serve-time switch stays off.
    first_person_injection_screen_drop_enabled: bool = False
    # T4-06 (ADR-009): one evidence-judge call replaces the relevance scorer.
    # Active only with the flag on AND a model set. D-16 (owner decision
    # 2026-11-07): the model is the relevance scorer's own model, priced in
    # services/openrouter_service.py (read 2026-11-07). The flag stays off until
    # the frozen-bank comparison shows the judge is not worse.
    first_person_judge_enabled: bool = False
    first_person_judge_model: str = "anthropic/claude-haiku-5.5"
    # Judge prompt version. "v1" is the prompt of the registered runs; "v2" adds strict
    # completeness rules (theme-only, unfinished list/analogy, dangling reference, mid-argument).
    # Changes served answers: switch to v2 only through a registered graded run.
    first_person_judge_rubric: Literal["v1", "v2"] = "v2"
    # Warm the FAQ cache inside the server process at startup (docker-entrypoint.sh
    # sets it). A separate warmer process loaded a second model stack (1.9 GB) and
    # the backend was OOM-killed at 6 GB on its first requests (2026-11-16).
    warm_cache_on_start: bool = False
    # Candidate A (docs/analysis/SAME_CLIP_DEFECT_2026-11-13.md): after the
    # per-clip judge, ONE comparative call picks the best of the passing
    # contexts, or abstains. Needs the judge active. It changes served answers,
    # so it may only be turned on through a registered graded run.
    first_person_comparative_judge_enabled: bool = False
    # Editorial projects, audit log and research collections persist to Supabase (needs
    # migration 20261126120000). Default on because the deployed API has always used the
    # Supabase store and Railway IaC does not set this flag: a default of off would silently
    # move production to memory. Set false only for a database-less dev/preview stack;
    # off = process-local in-memory stores, lost on restart (the API logs which it chose).
    editorial_persistence_enabled: bool = True
    # Directory root for editorial media source/artifact files (empty = disabled).
    editorial_media_root: str = ""
    # V7 (spec 12.3): true xfade/acrossfade between sequence clips. Default off = hard cuts
    # with 50 ms audio fades, exactly as before. The overlap shortens the output timeline.
    editorial_media_crossfade_enabled: bool = False
    editorial_media_crossfade_ms: int = 500
    # V10 expiring download links: HMAC-SHA256 key for signed render/caption URLs. Empty =
    # feature off (minting returns 503); a link is never issued unsigned.
    editorial_media_link_secret: str = ""
    editorial_media_link_ttl_s: int = 900
    # Where rendered artifacts live: "local" (worker disk, default) or "s3" (Railway bucket,
    # shared between API and worker). Credentials come from the AWS_* env vars, not settings.
    editorial_artifact_store: Literal["local", "s3"] = "local"
    editorial_s3_bucket: str = ""
    editorial_s3_endpoint_url: str = ""
    editorial_s3_region: str = ""
    # Editorial media artifact retention: disabled by default and completed/superseded
    # TTLs remain unsigned (None) until explicitly approved by the owner.
    editorial_media_retention_enabled: bool = False
    editorial_media_completed_ttl_hours: int | None = None
    editorial_media_superseded_ttl_hours: int | None = None
    editorial_media_failed_grace_seconds: int = 0
    editorial_media_invalidated_grace_seconds: int = 0
    editorial_media_withdrawn_grace_seconds: int = 0
    editorial_media_staging_orphan_grace_seconds: int = 900


@lru_cache
def get_settings() -> Settings:
    """
    Cached settings factory.

    Design Pattern: Factory + Singleton via lru_cache.
    First call creates the Settings instance (reads .env),
    subsequent calls return the cached instance.
    """
    return Settings()


# Module-level convenience — import from anywhere:
# from app.config import settings
settings = get_settings()

if __name__ == "__main__":
    import json

    s = get_settings()
    validated = {
        "kg_max_query_len": s.kg_max_query_len,
        "kg_query_timeout_s": s.kg_query_timeout_s,
        "qdrant_quantization": s.qdrant_quantization,
        "qdrant_quantization_oversampling": s.qdrant_quantization_oversampling,
    }
    print(f"Settings ok: {json.dumps(validated)}")
