from __future__ import annotations

"""
Mukthi Guru — Admin Telemetry Database (Supabase Version)

Provides a persistent cloud-backed database to store query traces,
evaluations, and user feedback via Supabase.
"""

import asyncio
import json
import logging
import math
import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

from app.config import get_settings
from app.route_taxonomy import canonicalize_route_decision
from app.sanitization import sanitize_log_input
from app.security_utils import validate_iso_date, validate_session_id, validate_user_id
from supabase import Client, create_client

try:
    from postgrest.exceptions import APIError as _PostgrestAPIError
except ImportError:  # pragma: no cover
    _PostgrestAPIError = RuntimeError

logger = logging.getLogger(__name__)

settings = get_settings()


class TelemetryBackendError(RuntimeError):
    """Raised when telemetry database queries fail (maps to HTTP 503, never 404)."""


def sanitize_for_log(value: Any, max_len: int = 128) -> str:
    """Strip CR/LF/control chars to remediate CodeQL #1945, #1946, #1951."""
    raw = "" if value is None else str(value)
    cleaned = "".join(ch if (ch >= " " and ch != "\x7f") else "_" for ch in raw)
    return cleaned[:max_len]


async def fetch_query_trace_concurrent(
    trace_id: str,
    table_fetcher: Any,
) -> Optional[dict[str, Any]]:
    """Remediates 6-table sequential N+1 query bottleneck and swallowed 5xx-as-404 bug."""
    tables = (
        "chat_queries",
        "chat_responses",
        "retrieval_events",
        "trace_spans",
        "trigger_events",
        "safety_events",
    )
    try:
        results = await asyncio.gather(*(table_fetcher(t, trace_id) for t in tables))
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        raise TelemetryBackendError(
            f"Telemetry storage unavailable for trace {sanitize_for_log(trace_id)}"
        ) from exc

    mapped = dict(zip(tables, results))
    if not mapped["chat_queries"] and not mapped["chat_responses"]:
        return None
    return mapped


_REFUSAL_PATTERN = re.compile(
    r"(?:i(?:'m| am) unable|i (?:can(?:not|'t)|don't|do not) have|"
    r"cannot provide|can't provide|not able to|no specific teaching)",
    re.IGNORECASE,
)


def _looks_like_refusal(text: Any) -> bool:
    """Classify explicit answer abstentions without treating safety guidance as errors."""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_REFUSAL_PATTERN.search(text[:1200]))


def _percentile(values: list[float], percentile: int) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    ordered = sorted(values)
    index = (len(ordered) - 1) * percentile / 100
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    weight = index - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * weight


def _fetch_daily_rollups(
    client: Any, safe_from: str | None, safe_to: str | None
) -> list[dict[str, Any]]:
    """Fetch persisted daily rollups within [safe_from, safe_to], failing closed to []."""
    try:
        rq = client.table("telemetry_daily_rollups").select("*")
        if safe_from:
            rq = rq.gte("bucket_date", safe_from[:10])
        if safe_to:
            rq = rq.lte("bucket_date", safe_to[:10])
        rows = rq.execute().data or []
        if not isinstance(rows, list):
            return []
        return [
            r
            for r in rows
            if isinstance(r, dict)
            and isinstance(r.get("bucket_date"), str)
            and isinstance(r.get("query_count"), (int, float))
        ]
    except Exception:
        return []


def _earliest_live_day(client: Any, safe_from: str | None, safe_to: str | None) -> str | None:
    """Return YYYY-MM-DD of the earliest live chat_queries row in range, if any."""
    try:
        q = client.table("chat_queries").select("created_at")
        if safe_from:
            q = q.gte("created_at", safe_from)
        if safe_to:
            q = q.lte("created_at", safe_to)
        rows = q.order("created_at", desc=False).limit(1).execute().data or []
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            ts = rows[0].get("created_at")
            if isinstance(ts, str) and len(ts) >= 10:
                return ts[:10]
    except Exception:
        return None
    return None


def _feedback_metadata(row: dict[str, Any]) -> dict[str, Any]:
    """Parse a feedback row's metadata_json (dict or JSON string) into a dict."""
    metadata = row.get("metadata_json") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            metadata = {}
    return metadata if isinstance(metadata, dict) else {}


def _is_clip_report(row: dict[str, Any]) -> bool:
    """Faculty clip reports are stored as rating -1 rows; they are not seeker thumbs."""
    return _feedback_metadata(row).get("kind") == "clip_report"


def _is_first_person_feedback(row: dict[str, Any]) -> bool:
    """True when a feedback row came from the first-person surface.

    TeacherWords clips submit via the generic /api/feedback loop with
    qualityMetadata.surface == 'first_person' (see TeacherWords.tsx ClipCard).
    """
    return _feedback_metadata(row).get("surface") == "first_person"


def _quality_snapshot(
    response_rows: list[dict[str, Any]], feedback_rows: list[dict[str, Any]]
) -> dict[str, Any]:
    """Build quality distributions from existing telemetry columns only.

    This intentionally returns aggregates, never raw answers or queries, so the
    admin surface can expose quality trends without widening the privacy boundary.
    """
    answers = [
        r.get("response_text") for r in response_rows if isinstance(r.get("response_text"), str)
    ]
    lengths = [float(len(answer)) for answer in answers]
    faithfulness = [
        float(r["faithfulness"])
        for r in response_rows
        if isinstance(r.get("faithfulness"), (int, float))
    ]
    faithfulness_nonzero = [value for value in faithfulness if value > 0.0]
    floor = float(getattr(settings, "faithfulness_floor", 0.6))
    feedback_rows = [row for row in feedback_rows if not _is_clip_report(row)]
    tag_counts: dict[str, int] = {}
    fp_tag_counts: dict[str, int] = {}
    for row in feedback_rows:
        metadata = _feedback_metadata(row)
        tags = metadata.get("feedback_tags", [])
        if isinstance(tags, list):
            for tag in tags:
                if isinstance(tag, str) and tag.strip():
                    tag_counts[tag.strip()] = tag_counts.get(tag.strip(), 0) + 1
                    if metadata.get("surface") == "first_person":
                        fp_tag_counts[tag.strip()] = fp_tag_counts.get(tag.strip(), 0) + 1

    feedback_count = len(feedback_rows)
    negative_feedback = sum(1 for row in feedback_rows if row.get("rating", 0) <= 0)
    fp_rows = [row for row in feedback_rows if _is_first_person_feedback(row)]
    fp_feedback_count = len(fp_rows)
    fp_thumbs = [f for f in fp_rows if f.get("rating") is not None]
    fp_up = sum(1 for f in fp_thumbs if f["rating"] > 0)
    fp_thumbs_up_rate = fp_up / len(fp_thumbs) if fp_thumbs else 0.0
    return {
        "refusal_rate": sum(1 for answer in answers if _looks_like_refusal(answer)) / len(answers)
        if answers
        else 0.0,
        "response_length_chars_p50": int(_percentile(lengths, 50)),
        "response_length_chars_p95": int(_percentile(lengths, 95)),
        "response_length_chars_min": int(min(lengths, default=0)),
        "response_length_chars_max": int(max(lengths, default=0)),
        "faithfulness_p50": round(_percentile(faithfulness_nonzero, 50), 4),
        "faithfulness_p95": round(_percentile(faithfulness_nonzero, 95), 4),
        "faithfulness_below_floor_rate": sum(1 for value in faithfulness_nonzero if value < floor)
        / len(faithfulness_nonzero)
        if faithfulness_nonzero
        else 0.0,
        "faithfulness_zero_rate": sum(1 for value in faithfulness if value <= 0.0)
        / len(faithfulness)
        if faithfulness
        else 0.0,
        "faithfulness_sample_size": len(faithfulness),
        "feedback_count": feedback_count,
        "feedback_coverage": feedback_count / len(response_rows) if response_rows else 0.0,
        "thumbs_down_rate": negative_feedback / feedback_count if feedback_count else 0.0,
        "feedback_tag_counts": tag_counts,
        "fp_feedback_count": fp_feedback_count,
        "fp_thumbs_up_rate": round(fp_thumbs_up_rate, 4),
        "fp_tag_counts": fp_tag_counts,
    }


from supabase.client import ClientOptions

_cached_supabase_client: Optional[Client] = None


def _telemetry_db_allowed() -> bool:
    """False under pytest unless a test explicitly opts back in.

    The backend suite loads ``backend/.env``, so ``SUPABASE_URL``/``SUPABASE_KEY``
    are real and every test that reaches a telemetry persistence path wrote rows
    into the **live** ``public.corpus_gate_rejections`` table: one suite run on
    2026-11-12 took it from 3,088 to 3,112 rows, and 23 of them carry a pytest
    ``MagicMock`` in ``gate_layer`` because a mocked verdict was formatted into the
    column. Tests that assert persistence patch ``_get_client`` itself (21 do), so
    this guard cannot weaken them: the patch replaces the function this gate lives in.

    Set ``ALLOW_TELEMETRY_DB_IN_TESTS=1`` for a deliberate integration run against a
    scratch database.
    """
    if str(os.environ.get("ALLOW_TELEMETRY_DB_IN_TESTS", "")).strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        return True
    return "PYTEST_CURRENT_TEST" not in os.environ


def _get_client() -> Optional[Client]:
    """Initialize Supabase client with a fast 4s timeout and singleton caching."""
    global _cached_supabase_client
    if not _telemetry_db_allowed():
        return None
    if _cached_supabase_client is not None:
        return _cached_supabase_client

    if not settings.supabase_key:
        logger.warning("SUPABASE_KEY is not set. Telemetry will be disabled.")
        return None
    try:
        opts = ClientOptions(postgrest_client_timeout=4, storage_client_timeout=4)
        url = settings.supabase_url
        if "host.docker.internal" in url:
            import socket

            try:
                socket.gethostbyname("host.docker.internal")
            except socket.gaierror:
                url = url.replace("host.docker.internal", "127.0.0.1")
        _cached_supabase_client = create_client(url, settings.supabase_key, options=opts)
        return _cached_supabase_client
    except Exception as e:
        logger.warning("Failed to initialize Supabase client: %s", e)
        return None


async def init_telemetry_db():
    """
    Supabase initialization.
    In this version, schema is managed by Supabase Migrations.
    """
    logger.info(f"Telemetry initialized using Supabase at {settings.supabase_url}")


class PIIScrubber:
    """Regex-based lightweight PII redaction utility."""

    # Common PII regex patterns
    EMAIL_REGEX = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
    # Matches international and local phone numbers
    PHONE_REGEX = re.compile(r"(\+\d{1,3}[\s-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
    # Matches 12-digit Indian Aadhaar or 16 digit credit cards
    ID_REGEX = re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}([\s-]?\d{4})?\b")

    @classmethod
    def scrub(cls, text: str) -> str:
        if not text:
            return text
        text = cls.EMAIL_REGEX.sub("[EMAIL]", text)
        text = cls.PHONE_REGEX.sub("[PHONE]", text)
        text = cls.ID_REGEX.sub("[ID_NUMBER]", text)
        return text


async def log_router_decision(
    query: str,
    tier: str,
    confidence: float,
    method: str,
    shadow_tier: str | None = None,
) -> str | None:
    """Log a routing decision to the router_decisions table.

    Args:
        query: Original user query (will be PII-scrubbed).
        tier: The selected tier (fast/standard/deep).
        confidence: Max cosine similarity (confidence score).
        method: 'semantic', 'heuristic', or 'fallback'.
        shadow_tier: Optional — when in shadow mode, the semantic router's tier for A/B comparison.

    Returns:
        The trace_id if logged successfully, None otherwise.
    """
    client = _get_client()
    if not client:
        return None

    import uuid
    from datetime import datetime

    trace_id = str(uuid.uuid4())
    decision_payload = {
        "id": trace_id,
        "query_text": PIIScrubber.scrub(query),
        "tier": tier,
        "confidence": round(confidence, 6),
        "method": method,
        "shadow_tier": shadow_tier,
        "created_at": datetime.now(UTC).isoformat(),
    }

    try:

        def _sync_insert():
            client.table("router_decisions").insert(decision_payload).execute()

        await asyncio.wait_for(asyncio.to_thread(_sync_insert), timeout=2.0)
        logger.debug(f"Logged router decision {sanitize_log_input(str(trace_id))} to telemetry")
        return trace_id
    except Exception as e:
        logger.debug(f"Failed to log router decision to telemetry (non-fatal): {e}")
        return None


async def log_query_trace(query_data: dict, response_data: dict) -> None:
    """Log a complete query and response trace to Supabase."""
    client = _get_client()
    if not client:
        return

    try:
        # Validate session_id before any DB use
        raw_session_id = query_data.get("session_id")
        safe_session_id = validate_session_id(raw_session_id)
        safe_user_id = validate_user_id(query_data.get("user_id"))

        # 1. Insert into chat_queries
        query_payload = {
            "id": query_data["id"],
            "session_id": safe_session_id,
            "user_id": safe_user_id,
            "anon_user_id": query_data.get("anon_user_id"),
            "query_text": PIIScrubber.scrub(query_data["query_text"]),
            "model": query_data.get("model"),
            "latency_ms": query_data.get("latency_ms", 0),
            "status": query_data.get("status", "ok"),
            "created_at": query_data["created_at"],
            "route_decision": query_data.get("route_decision"),
            "query_tier": query_data.get("query_tier"),
        }

        # Filter out None values to let Postgres defaults kick in
        query_payload = {k: v for k, v in query_payload.items() if v is not None}

        # 0. Ensure session exists in chat_sessions
        try:
            if safe_session_id:
                session_payload = {
                    "id": safe_session_id,
                    "user_id": safe_user_id,
                    "anon_user_id": query_data.get("anon_user_id"),
                    "started_at": query_payload["created_at"],
                }
                session_payload = {k: v for k, v in session_payload.items() if v is not None}
                client.table("chat_sessions").upsert(session_payload).execute()
        except Exception as e:
            logger.warning(f"Upserting session failed: {e}")

        client.table("chat_queries").insert(query_payload).execute()

        # 2. Insert into chat_responses
        response_payload = {
            "id": response_data["id"],
            "query_id": query_data["id"],
            "response_text": response_data["response_text"],
            "citations": response_data.get("citations", []),
            "faithfulness": response_data.get("faithfulness", 0.0),
            "answer_relevancy": response_data.get("answer_relevancy", 0.0),
            "context_precision": response_data.get("context_precision", 0.0),
            "context_recall": response_data.get("context_recall", 0.0),
            "hallucination_flag": bool(response_data.get("hallucination_flag")),
            "judge_reasoning": response_data.get("judge_reasoning", ""),
            "created_at": response_data.get("created_at", query_data["created_at"]),
        }

        response_payload = {k: v for k, v in response_payload.items() if v is not None}

        client.table("chat_responses").insert(response_payload).execute()

        # 3. Log Retrieval Event (if any)
        retrieval = query_data.get("retrieval_metadata")
        if retrieval:
            retrieval_payload = {
                "query_id": query_data["id"],
                "chunk_ids": retrieval.get("chunk_ids", []),
                "source_docs": retrieval.get("source_docs", []),
                "scores": retrieval.get("scores", []),
                "top_k": retrieval.get("top_k", 0),
                "retrieval_hit": retrieval.get("hit", False),
            }
            client.table("retrieval_events").insert(retrieval_payload).execute()

        # 4. Log Triggers (e.g. Distress Detection)
        triggers = query_data.get("trigger_events", [])
        if triggers:
            trigger_payloads = []
            for t in triggers:
                trigger_payloads.append(
                    {
                        "query_id": query_data["id"],
                        "trigger_name": t.get("name")
                        or t.get("trigger_name")
                        or t.get("type")
                        or "unknown",
                        "metadata": t.get("metadata", {}),
                        "created_at": query_data["created_at"],
                    }
                )
            client.table("trigger_events").insert(trigger_payloads).execute()

        logger.debug(
            f"Successfully logged trace {sanitize_log_input(str(query_data.get('id')))} to Supabase"
        )

    except Exception as e:
        logger.error(f"Failed to log telemetry trace to Supabase: {e}")


async def get_recent_traces(
    limit: int = 50,
    *,
    search: Optional[str] = None,
    prompt_version_id: Optional[str] = None,
    model: Optional[str] = None,
    min_judge_score: Optional[float] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Fetch recent traces for Admin UI from Supabase.

    QueriesPage.tsx's filter bar (search/prompt-version/model/judge-score)
    used to be forwarded nowhere — the endpoint only ever accepted `limit`,
    so every filter control silently no-opped against the real backend.
    Filtering happens in Python after the join+flatten below rather than as
    embedded PostgREST filters on the nested chat_responses table, which
    supabase-py doesn't support cleanly. When a filter is active we fetch a
    wider pool before truncating to `limit` so filtered results aren't
    starved by the row cap.
    """
    client = _get_client()
    if not client:
        raise TelemetryBackendError("Telemetry storage unavailable")

    any_filter = bool(
        search or prompt_version_id or model or min_judge_score is not None or from_date or to_date
    )
    fetch_limit = min(500, max(limit * 5, limit)) if any_filter else limit

    try:
        # Join chat_queries with chat_responses and trace_spans
        query = (
            client.table("chat_queries")
            .select("*, chat_responses(*), trace_spans(*)")
            .order("created_at", desc=True)
        )
        if from_date:
            query = query.gte("created_at", validate_iso_date(from_date))
        if to_date:
            query = query.lte("created_at", validate_iso_date(to_date))
        response = query.limit(fetch_limit).execute()

        traces = []
        for row in response.data:
            # Flatten response data for UI compatibility, preserving query id and created_at
            res_data = row.pop("chat_responses", [])
            if res_data and len(res_data) > 0:
                response_item = res_data[0]
                for k, v in response_item.items():
                    if k not in ("id", "created_at"):
                        row[k] = v
                    else:
                        row[f"response_{k}"] = v

            # Map trace_spans
            spans = row.pop("trace_spans", [])
            for span in spans:
                if "name" not in span and span.get("span_name"):
                    span["name"] = span["span_name"]
            row["spans"] = sorted(spans, key=lambda s: s.get("start_ms", 0))

            if model and row.get("model") != model:
                continue
            if prompt_version_id and row.get("prompt_version_id") != prompt_version_id:
                continue
            if min_judge_score is not None:
                faithfulness = row.get("faithfulness")
                if faithfulness is None or float(faithfulness) < min_judge_score:
                    continue
            if search:
                needle = search.lower()
                haystack = f"{row.get('query_text') or ''} {row.get('response_text') or ''}".lower()
                if needle not in haystack:
                    continue

            traces.append(row)
            if len(traces) >= limit:
                break

        return traces
    except Exception as e:
        logger.error(f"Failed to fetch traces from Supabase: {e}")
        raise TelemetryBackendError("Telemetry storage unavailable") from e


async def get_kpis(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> dict[str, Any]:
    """Fetch aggregated KPI snapshot from Supabase."""
    client = _get_client()
    if not client:
        return {
            "total_queries": 0,
            "total_seekers": 0,
            "p50_latency_ms": 0,
            "p95_latency_ms": 0,
            "p99_latency_ms": 0,
            "hallucination_rate": 0,
            "serene_mind_trigger_rate": 0,
            "thumbs_up_rate": 0,
            "total_tokens_in": 0,
            "total_tokens_out": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "estimated_cost_inr": 0.0,
            "error_rate": 0,
            **_quality_snapshot([], []),
        }

    try:
        # Validate date parameters before use in DB queries
        safe_from = validate_iso_date(from_date)
        safe_to = validate_iso_date(to_date)

        # 1. Total queries
        query = client.table("chat_queries").select("id", count="exact")
        if safe_from:
            query = query.gte("created_at", safe_from)
        if safe_to:
            query = query.lte("created_at", safe_to)
        total_queries = query.execute().count or 0

        # 2. Total seekers (unique anon_user_id or user_id)
        seeker_query = client.table("chat_queries").select("user_id, anon_user_id")
        if safe_from:
            seeker_query = seeker_query.gte("created_at", safe_from)
        if safe_to:
            seeker_query = seeker_query.lte("created_at", safe_to)
        seeker_rows = seeker_query.execute().data or []
        unique_seekers = {r.get("user_id") or r.get("anon_user_id") for r in seeker_rows}
        unique_seekers.discard(None)
        total_seekers = len(unique_seekers)

        # 3. Latency, Errors, and fallback token/cost totals
        # We fetch last 1000 to compute percentiles locally (Supabase free tier lacks complex agg)
        metric_query = client.table("chat_queries").select(
            "latency_ms, status, prompt_tokens, completion_tokens, cost_estimate"
        )
        if safe_from:
            metric_query = metric_query.gte("created_at", safe_from)
        if safe_to:
            metric_query = metric_query.lte("created_at", safe_to)
        metric_query = metric_query.order("created_at", desc=True).limit(1000)
        metrics = metric_query.execute().data or []

        latencies = [m["latency_ms"] for m in metrics if m.get("latency_ms") is not None]
        errors = [m for m in metrics if m.get("status") == "error"]

        import statistics

        sorted_latencies = sorted(latencies)
        p50 = statistics.median(latencies) if latencies else 0
        p95 = (
            statistics.quantiles(latencies, n=20)[18]
            if len(latencies) >= 20
            else (max(latencies) if latencies else 0)
        )
        p99 = (
            sorted_latencies[min(len(sorted_latencies) - 1, int(len(sorted_latencies) * 0.99))]
            if sorted_latencies
            else 0
        )
        error_rate = len(errors) / len(metrics) if metrics else 0

        # 4. Hallucination rate from chat_responses
        resp_query = client.table("chat_responses").select(
            "hallucination_flag, response_text, faithfulness"
        )
        if safe_from:
            resp_query = resp_query.gte("created_at", safe_from)
        resps = resp_query.execute().data or []
        hallucinations = [r for r in resps if r.get("hallucination_flag")]
        hallucination_rate = len(hallucinations) / len(resps) if resps else 0

        # 5. Serene Mind trigger rate
        trigger_query = (
            client.table("trigger_events")
            .select("id", count="exact")
            .eq("trigger_name", "DISTRESS")
        )
        if safe_from:
            trigger_query = trigger_query.gte("created_at", safe_from)
        total_triggers = trigger_query.execute().count or 0
        trigger_rate = total_triggers / total_queries if total_queries > 0 else 0

        # 5b. Real token and USD cost aggregation from public.token_usage (with chat_queries fallback)
        total_tokens_in = 0
        total_tokens_out = 0
        estimated_cost_usd = 0.0
        token_usage_rows: list[dict[str, Any]] = []
        try:
            tu_query = client.table("token_usage").select(
                "tokens_in, tokens_out, cost_usd, created_at"
            )
            if safe_from:
                tu_query = tu_query.gte("created_at", safe_from)
            if safe_to:
                tu_query = tu_query.lte("created_at", safe_to)
            token_usage_rows = tu_query.execute().data or []
        except (
            _PostgrestAPIError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
        ) as e:
            logger.debug(f"token_usage query unavailable in get_kpis (using chat_queries): {e}")

        if token_usage_rows:
            total_tokens_in = sum(int(r.get("tokens_in") or 0) for r in token_usage_rows)
            total_tokens_out = sum(int(r.get("tokens_out") or 0) for r in token_usage_rows)
            estimated_cost_usd = sum(float(r.get("cost_usd") or 0.0) for r in token_usage_rows)
        else:
            total_tokens_in = sum(int(m.get("prompt_tokens") or 0) for m in metrics)
            total_tokens_out = sum(int(m.get("completion_tokens") or 0) for m in metrics)
            estimated_cost_usd = sum(float(m.get("cost_estimate") or 0.0) for m in metrics)

        total_tokens = total_tokens_in + total_tokens_out
        estimated_cost_usd = round(float(estimated_cost_usd), 6)
        estimated_cost_inr = round(estimated_cost_usd * 84.0, 4)

        # 6. Feedback and structured quality signals from feedback_events.
        feedback_rows: list[dict[str, Any]] = []
        try:
            fb_query = client.table("feedback_events").select("rating, metadata_json")
            if safe_from:
                fb_query = fb_query.gte("created_at", safe_from)
            if safe_to:
                fb_query = fb_query.lte("created_at", safe_to)
            feedback_rows = fb_query.execute().data or []
            if feedback_rows:
                thumbs = [
                    f
                    for f in feedback_rows
                    if f.get("rating") is not None and not _is_clip_report(f)
                ]
                up = sum(1 for f in thumbs if f["rating"] > 0)
                thumbs_up_rate = up / len(thumbs) if thumbs else 0.0
            else:
                thumbs_up_rate = 0.0
        except Exception as e:
            logger.error(f"Failed to fetch feedback_events in KPIs: {e}")
            thumbs_up_rate = 0.0

        # 7. Merge historical pre-purge rollups for dates strictly older than live rows.
        hist_rollups = _fetch_daily_rollups(client, safe_from, safe_to)
        if hist_rollups and (total_queries > 0 or resps):
            earliest_day = _earliest_live_day(client, safe_from, safe_to)
            if earliest_day:
                hist_rollups = [r for r in hist_rollups if r["bucket_date"] < earliest_day]

        quality = _quality_snapshot(resps, feedback_rows)
        if hist_rollups:
            r_queries = sum(int(r.get("query_count") or 0) for r in hist_rollups)
            r_errors = sum(int(r.get("error_count") or 0) for r in hist_rollups)
            r_seekers = sum(int(r.get("unique_seekers_estimate") or 0) for r in hist_rollups)
            r_triggers = sum(int(r.get("distress_trigger_count") or 0) for r in hist_rollups)
            r_hallucinations = sum(int(r.get("hallucination_count") or 0) for r in hist_rollups)
            r_refusals = sum(int(r.get("refusal_count") or 0) for r in hist_rollups)
            r_up = sum(int(r.get("thumbs_up_count") or 0) for r in hist_rollups)
            r_down = sum(int(r.get("thumbs_down_count") or 0) for r in hist_rollups)
            r_tok_in = sum(int(r.get("total_tokens_in") or 0) for r in hist_rollups)
            r_tok_out = sum(int(r.get("total_tokens_out") or 0) for r in hist_rollups)
            r_cost = sum(float(r.get("estimated_cost_usd") or 0.0) for r in hist_rollups)

            live_queries = total_queries
            total_queries += r_queries
            total_seekers += r_seekers
            live_err_denom = len(metrics) if metrics else live_queries
            total_err_denom = live_err_denom + r_queries
            error_rate = (len(errors) + r_errors) / total_err_denom if total_err_denom > 0 else 0.0

            live_resp_count = len(resps)
            comb_resp_count = live_resp_count + r_queries
            hallucination_rate = (
                (len(hallucinations) + r_hallucinations) / comb_resp_count
                if comb_resp_count > 0
                else 0.0
            )
            total_triggers += r_triggers
            trigger_rate = total_triggers / total_queries if total_queries > 0 else 0.0

            total_tokens_in += r_tok_in
            total_tokens_out += r_tok_out
            total_tokens = total_tokens_in + total_tokens_out
            estimated_cost_usd = round(float(estimated_cost_usd) + r_cost, 6)
            estimated_cost_inr = round(estimated_cost_usd * 84.0, 4)

            live_thumbs = [
                f for f in feedback_rows if f.get("rating") is not None and not _is_clip_report(f)
            ]
            live_up = sum(1 for f in live_thumbs if f["rating"] > 0)
            live_down = sum(1 for f in live_thumbs if f["rating"] <= 0)
            comb_fb = len(live_thumbs) + r_up + r_down
            thumbs_up_rate = (live_up + r_up) / comb_fb if comb_fb > 0 else thumbs_up_rate

            r_lat_cnt = sum(int(r.get("latency_count") or 0) for r in hist_rollups)
            if r_lat_cnt > 0:
                live_lat_cnt = len(latencies)
                tot_lat_cnt = live_lat_cnt + r_lat_cnt
                p50 = (
                    (p50 * live_lat_cnt)
                    + sum(
                        int(r.get("p50_latency_ms") or 0) * int(r.get("latency_count") or 0)
                        for r in hist_rollups
                    )
                ) / tot_lat_cnt
                p95 = (
                    (p95 * live_lat_cnt)
                    + sum(
                        int(r.get("p95_latency_ms") or 0) * int(r.get("latency_count") or 0)
                        for r in hist_rollups
                    )
                ) / tot_lat_cnt
                p99 = (
                    (p99 * live_lat_cnt)
                    + sum(
                        int(r.get("p99_latency_ms") or 0) * int(r.get("latency_count") or 0)
                        for r in hist_rollups
                    )
                ) / tot_lat_cnt

            live_answers = [
                r.get("response_text") for r in resps if isinstance(r.get("response_text"), str)
            ]
            live_refusals = sum(1 for a in live_answers if _looks_like_refusal(a))
            if comb_resp_count > 0:
                quality["refusal_rate"] = (live_refusals + r_refusals) / comb_resp_count
            if comb_fb > 0:
                quality["feedback_count"] = comb_fb
                quality["thumbs_down_rate"] = (live_down + r_down) / comb_fb

        return {
            "total_queries": total_queries,
            "total_seekers": total_seekers,
            "p50_latency_ms": int(p50),
            "p95_latency_ms": int(p95),
            "p99_latency_ms": int(p99),
            "hallucination_rate": hallucination_rate,
            "serene_mind_trigger_rate": trigger_rate,
            "thumbs_up_rate": round(thumbs_up_rate, 2),
            "total_tokens_in": total_tokens_in,
            "total_tokens_out": total_tokens_out,
            "total_tokens": total_tokens,
            "estimated_cost_usd": estimated_cost_usd,
            "estimated_cost_inr": estimated_cost_inr,
            "error_rate": error_rate,
            **quality,
        }
    except Exception as e:
        logger.error(f"Failed to aggregate KPIs from Supabase: {e}")
        return {
            "total_queries": 0,
            "total_seekers": 0,
            "p50_latency_ms": 0,
            "p95_latency_ms": 0,
            "p99_latency_ms": 0,
            "hallucination_rate": 0,
            "serene_mind_trigger_rate": 0,
            "thumbs_up_rate": 0,
            "total_tokens_in": 0,
            "total_tokens_out": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "estimated_cost_inr": 0.0,
            "error_rate": 0,
            **_quality_snapshot([], []),
        }


async def log_ingestion_run(run_data: dict) -> None:
    """Log an ingestion run attempt and result to Supabase."""
    client = _get_client()
    if not client:
        return

    try:
        raw_status = str(run_data.get("status") or "ok").strip().lower()
        normalized_status = (
            "ok"
            if raw_status in ("ok", "success", "completed", "succeeded")
            else ("failed" if raw_status in ("failed", "error") else raw_status)
        )
        payload = {
            "id": run_data.get("id"),
            "source": run_data.get("source"),
            "chunks_added": int(run_data.get("chunks_added") or 0),
            "embedding_model": run_data.get("embedding_model"),
            "duration_ms": int(run_data.get("duration_ms") or 0),
            "status": normalized_status,
            "error_log": run_data.get("error_log"),
            "created_at": run_data.get("created_at"),
        }
        # Filter out None values to let Postgres defaults kick in
        payload = {k: v for k, v in payload.items() if v is not None}
        client.table("ingestion_runs").insert(payload).execute()
        logger.info(
            f"Successfully logged ingestion run {sanitize_log_input(str(run_data.get('id')))} to Supabase"
        )
    except Exception as e:
        logger.error(f"Failed to log ingestion run to Supabase: {e}")


async def get_available_models() -> list[str]:
    """Get list of available LLM models."""
    # For now, return hardcoded list based on what's configured
    # In a real implementation, this might check available models
    models = []
    if settings.sarvam_cloud_model:
        models.append(settings.sarvam_cloud_model)
    # Add some defaults if none configured
    if not models:
        models = ["sarvam-30b"]
    return models


async def get_timeseries_data(
    metric: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    buckets: int = 24,
) -> list[dict[str, Any]]:
    """Get timeseries data for a specific metric."""
    client = _get_client()
    if not client:
        return []

    # Provide safe fallback window (past 7 days to now) if missing or empty
    if not to_date:
        to_date = datetime.now(UTC).isoformat()
    if not from_date:
        try:
            to_dt = datetime.fromisoformat(to_date.replace("Z", "+00:00"))
            from_date = (to_dt - timedelta(days=7)).isoformat()
        except Exception:
            from_date = (datetime.now(UTC) - timedelta(days=7)).isoformat()

    try:
        # Validate date parameters
        safe_from = (
            validate_iso_date(from_date) or (datetime.now(UTC) - timedelta(days=7)).isoformat()
        )
        safe_to = validate_iso_date(to_date) or datetime.now(UTC).isoformat()

        # Build query based on metric type
        data: list[dict[str, Any]] = []
        if metric == "cost_usd":
            try:
                tu_q = client.table("token_usage").select("cost_usd, created_at")
                if safe_from:
                    tu_q = tu_q.gte("created_at", safe_from)
                if safe_to:
                    tu_q = tu_q.lte("created_at", safe_to)
                data = tu_q.order("created_at", desc=True).execute().data or []
            except (
                _PostgrestAPIError,
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                AttributeError,
            ):
                data = []
            if not data:
                cq_q = client.table("chat_queries").select("cost_estimate, created_at")
                if safe_from:
                    cq_q = cq_q.gte("created_at", safe_from)
                if safe_to:
                    cq_q = cq_q.lte("created_at", safe_to)
                data = cq_q.order("created_at", desc=True).execute().data or []
        else:
            if metric == "queries":
                query = client.table("chat_queries").select("created_at")
            elif metric == "p50_latency_ms" or metric == "p95_latency_ms":
                query = (
                    client.table("chat_queries").select("latency_ms, created_at").eq("status", "ok")
                )
            elif metric == "hallucination_rate":
                query = client.table("chat_responses").select("hallucination_flag, created_at")
            elif metric == "thumbs_up_rate":
                query = client.table("feedback_events").select("rating, created_at, metadata_json")
            elif metric == "retrieval_hit_rate":
                # Would need to check if citations exist
                query = client.table("chat_responses").select("citations, created_at")
            else:
                # Default fallback
                query = client.table("chat_queries").select("created_at")

            # Apply date filters
            if safe_from:
                query = query.gte("created_at", safe_from)
            if safe_to:
                query = query.lte("created_at", safe_to)

            # Execute query
            response = query.order("created_at", desc=True).execute()
            data = response.data or []

        # Ensure valid timestamps for window
        parsed_from = datetime.fromisoformat(safe_from.replace("Z", "+00:00"))
        parsed_to = datetime.fromisoformat(safe_to.replace("Z", "+00:00"))
        start_time = parsed_from.timestamp()
        end_time = parsed_to.timestamp()
        bucket_size = (end_time - start_time) / buckets if buckets > 0 else 0

        buckets_data = []
        for i in range(buckets):
            bucket_start = start_time + (i * bucket_size)
            bucket_time = datetime.fromtimestamp(
                bucket_start + (bucket_size / 2), tz=UTC
            ).isoformat()
            buckets_data.append({"bucket": bucket_time, "value": 0, "count": 0})

        rollups = _fetch_daily_rollups(client, safe_from, safe_to)
        live_days = [
            str(item["created_at"])[:10]
            for item in data
            if isinstance(item, dict) and isinstance(item.get("created_at"), str)
        ]
        earliest_day = min(live_days) if live_days else None
        hist_rollups = [
            r for r in rollups if earliest_day is None or r["bucket_date"] < earliest_day
        ]

        if not data and not hist_rollups:
            return [{"bucket": b["bucket"], "value": 0} for b in buckets_data]

        for r in hist_rollups:
            r_time = datetime.fromisoformat(f"{r['bucket_date']}T12:00:00+00:00").timestamp()
            if start_time <= r_time <= end_time:
                b_idx = int((r_time - start_time) / bucket_size) if bucket_size > 0 else 0
                b_idx = max(0, min(b_idx, buckets - 1))
                q_cnt = int(r.get("query_count") or 0)
                if metric == "queries":
                    buckets_data[b_idx]["value"] += q_cnt
                    buckets_data[b_idx]["count"] += q_cnt
                elif metric == "cost_usd":
                    buckets_data[b_idx]["value"] += float(r.get("estimated_cost_usd") or 0.0)
                    buckets_data[b_idx]["count"] += q_cnt
                elif metric == "p50_latency_ms" or metric == "p95_latency_ms":
                    l_cnt = int(r.get("latency_count") or 0)
                    lat_val = int(r.get(metric) or 0)
                    if l_cnt > 0:
                        buckets_data[b_idx]["rollup_lat_sum"] = (
                            buckets_data[b_idx].get("rollup_lat_sum", 0) + lat_val * l_cnt
                        )
                        buckets_data[b_idx]["rollup_lat_cnt"] = (
                            buckets_data[b_idx].get("rollup_lat_cnt", 0) + l_cnt
                        )
                        buckets_data[b_idx]["count"] += l_cnt
                elif metric == "hallucination_rate" and q_cnt > 0:
                    buckets_data[b_idx]["value"] += int(r.get("hallucination_count") or 0)
                    buckets_data[b_idx]["count"] += q_cnt
                elif metric == "retrieval_hit_rate" and q_cnt > 0:
                    buckets_data[b_idx]["value"] += int(r.get("retrieval_hit_count") or 0)
                    buckets_data[b_idx]["count"] += q_cnt
                elif metric == "thumbs_up_rate":
                    up = int(r.get("thumbs_up_count") or 0)
                    down = int(r.get("thumbs_down_count") or 0)
                    buckets_data[b_idx]["rollup_up"] = buckets_data[b_idx].get("rollup_up", 0) + up
                    buckets_data[b_idx]["rollup_fb"] = (
                        buckets_data[b_idx].get("rollup_fb", 0) + up + down
                    )
                    buckets_data[b_idx]["count"] += up + down

        # Process data points
        for item in data:
            item_time = datetime.fromisoformat(
                item["created_at"].replace("Z", "+00:00")
            ).timestamp()
            if start_time <= item_time <= end_time:
                bucket_index = int((item_time - start_time) / bucket_size) if bucket_size > 0 else 0
                bucket_index = max(0, min(bucket_index, buckets - 1))

                if metric == "queries":
                    buckets_data[bucket_index]["value"] += 1
                    buckets_data[bucket_index]["count"] += 1
                elif metric == "p50_latency_ms" or metric == "p95_latency_ms":
                    latency = item.get("latency_ms")
                    if latency is not None:
                        buckets_data[bucket_index]["latencies"] = buckets_data[bucket_index].get(
                            "latencies", []
                        ) + [latency]
                        buckets_data[bucket_index]["count"] += 1
                elif metric == "hallucination_rate":
                    hallucination = item.get("hallucination_flag", False)
                    buckets_data[bucket_index]["value"] += 1 if hallucination else 0
                    buckets_data[bucket_index]["count"] += 1
                elif metric == "cost_usd":
                    raw_cost = (
                        item.get("cost_usd")
                        if item.get("cost_usd") is not None
                        else item.get("cost_estimate")
                    )
                    cost = float(raw_cost or 0.0)
                    buckets_data[bucket_index]["value"] += cost
                    buckets_data[bucket_index]["count"] += 1
                elif metric == "thumbs_up_rate":
                    rating = item.get("rating")
                    if rating is not None and not _is_clip_report(item):
                        buckets_data[bucket_index]["ratings"] = buckets_data[bucket_index].get(
                            "ratings", []
                        ) + [rating]
                        buckets_data[bucket_index]["count"] += 1
                elif metric == "retrieval_hit_rate":
                    citations = item.get("citations", [])
                    hit = len(citations) > 0 if isinstance(citations, list) else False
                    buckets_data[bucket_index]["value"] += 1 if hit else 0
                    buckets_data[bucket_index]["count"] += 1

        # Calculate final values for each bucket
        result = []
        for bucket in buckets_data:
            if bucket["count"] == 0:
                bucket["value"] = 0
            elif metric == "p50_latency_ms":
                latencies = sorted(bucket.get("latencies", []))
                r_cnt = bucket.get("rollup_lat_cnt", 0)
                if latencies and r_cnt:
                    live_p50 = latencies[len(latencies) // 2]
                    bucket["value"] = (live_p50 * len(latencies) + bucket["rollup_lat_sum"]) / (
                        len(latencies) + r_cnt
                    )
                elif latencies:
                    bucket["value"] = latencies[len(latencies) // 2]
                elif r_cnt:
                    bucket["value"] = bucket["rollup_lat_sum"] / r_cnt
                else:
                    bucket["value"] = 0
            elif metric == "p95_latency_ms":
                latencies = sorted(bucket.get("latencies", []))
                r_cnt = bucket.get("rollup_lat_cnt", 0)
                if latencies and r_cnt:
                    live_p95 = latencies[int(len(latencies) * 0.95)]
                    bucket["value"] = (live_p95 * len(latencies) + bucket["rollup_lat_sum"]) / (
                        len(latencies) + r_cnt
                    )
                elif latencies:
                    index = int(len(latencies) * 0.95)
                    bucket["value"] = latencies[index]
                elif r_cnt:
                    bucket["value"] = bucket["rollup_lat_sum"] / r_cnt
                else:
                    bucket["value"] = 0
            elif metric in ["hallucination_rate", "thumbs_up_rate", "retrieval_hit_rate"]:
                if metric == "thumbs_up_rate":
                    ratings = bucket.get("ratings", [])
                    up = sum(1 for r in ratings if r > 0) + bucket.get("rollup_up", 0)
                    tot_fb = len(ratings) + bucket.get("rollup_fb", 0)
                    bucket["value"] = up / tot_fb if tot_fb else 0.0
                else:
                    bucket["value"] = (
                        bucket["value"] / bucket["count"] if bucket["count"] > 0 else 0
                    )
            # For queries and cost_usd, value is already summed

            # Remove temporary fields
            bucket.pop("latencies", None)
            bucket.pop("ratings", None)
            bucket.pop("rollup_lat_sum", None)
            bucket.pop("rollup_lat_cnt", None)
            bucket.pop("rollup_up", None)
            bucket.pop("rollup_fb", None)
            result.append({"bucket": bucket["bucket"], "value": bucket["value"]})

        return result
    except Exception as e:
        logger.error(f"Failed to get timeseries data: {e}")
        return []


async def get_trigger_events(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> list[dict[str, Any]]:
    """Get trigger events."""
    client = _get_client()
    if not client:
        return []

    try:
        query = client.table("trigger_events").select("*")

        if from_date:
            safe_from = validate_iso_date(from_date)
            query = query.gte("created_at", safe_from)
        if to_date:
            safe_to = validate_iso_date(to_date)
            query = query.lte("created_at", safe_to)

        response = query.order("created_at", desc=True).execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get trigger events: {e}")
        return []


async def get_safety_events(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> list[dict[str, Any]]:
    """Get safety events."""
    client = _get_client()
    if not client:
        return []

    try:
        query = client.table("safety_events").select("*")

        if from_date:
            safe_from = validate_iso_date(from_date)
            query = query.gte("created_at", safe_from)
        if to_date:
            safe_to = validate_iso_date(to_date)
            query = query.lte("created_at", safe_to)

        response = query.order("created_at", desc=True).execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get safety events: {e}")
        return []


# Common English stopwords plus a few chat-specific filler words that would
# otherwise dominate every cluster ("what", "does", "teach") without being a
# real topic signal.
_TOPIC_STOPWORDS = frozenset(
    """
    the a an and or but if then than so is are was were be been being
    do does did done have has had having will would could should can may
    might must shall this that these those it its it's i you he she we they
    what which who whom whose when where why how there here not no yes
    with without about into onto from for of on in at by as to
    teach teaches teaching teacher explain explains tell tells me my your
    please help
    """.split()
)


def _cluster_keyword(text: str) -> Optional[str]:
    """Pick the single most distinctive word in a query as a cheap, honest
    topic proxy — no embedding/ML dependency. Most short natural-language
    questions never repeat a word, so frequency alone rarely breaks a tie;
    ties go to the longest candidate, since a longer word is reliably more
    topic-specific than a short grammatical leader ("return", "after") —
    this is what makes two different phrasings of the same question (e.g.
    "what is the beautiful state" / "how do I return to the beautiful
    state") land in the same cluster instead of splitting on whichever verb
    happened to come first."""
    if not isinstance(text, str):
        return None
    words = re.findall(r"[a-zA-Z']+", text.lower())
    counts: dict[str, int] = {}
    for word in words:
        if len(word) < 4 or word in _TOPIC_STOPWORDS:
            continue
        counts[word] = counts.get(word, 0) + 1
    if not counts:
        return None
    return max(counts, key=lambda w: (counts[w], len(w)))


async def get_topic_clusters(limit: int = 500) -> list[dict[str, Any]]:
    """Group recent queries by their most distinctive keyword.

    A simple, honest topic proxy rather than real embedding-based clustering
    (no ML dependency, no pre-computed data pipeline to maintain) — good
    enough to show an admin which subjects seekers are actually asking about
    and whether faithfulness dips for any of them, which is what this page
    is for. Real semantic clustering would need a background job and a
    vector index; this needed neither.
    """
    client = _get_client()
    if not client:
        return []

    try:
        rows = (
            client.table("chat_queries")
            .select("id, query_text, chat_responses(faithfulness)")
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
            .data
            or []
        )

        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            query_text = row.get("query_text")
            keyword = _cluster_keyword(query_text)
            if not keyword:
                continue
            faith_rows = row.get("chat_responses") or []
            faithfulness = None
            if faith_rows and isinstance(faith_rows[0].get("faithfulness"), (int, float)):
                faithfulness = float(faith_rows[0]["faithfulness"])

            group = groups.setdefault(
                keyword,
                {"size": 0, "faith_sum": 0.0, "faith_count": 0, "centroid_query": query_text},
            )
            group["size"] += 1
            if faithfulness is not None:
                group["faith_sum"] += faithfulness
                group["faith_count"] += 1
            # Shortest example query reads best as a representative label.
            if query_text and len(query_text) < len(group["centroid_query"] or ""):
                group["centroid_query"] = query_text

        clusters = [
            {
                "cluster_id": i,
                "cluster_label": keyword.capitalize(),
                "size": group["size"],
                "avg_faithfulness": (
                    round(group["faith_sum"] / group["faith_count"], 4)
                    if group["faith_count"]
                    else 0.0
                ),
                "centroid_query": group["centroid_query"],
            }
            for i, (keyword, group) in enumerate(
                sorted(groups.items(), key=lambda kv: kv[1]["size"], reverse=True)[:15]
            )
        ]
        return clusters
    except Exception as e:
        logger.error(f"Failed to get topic clusters: {e}")
        return []


async def get_retrieval_health(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> dict[str, Any]:
    """Get retrieval health metrics."""
    client = _get_client()
    if not client:
        return {
            "total_retrievals": 0,
            "hit_rate": 0,
            "empty_retrievals": 0,
            "avg_top_score": 0,
            "avg_precision": 0,
            "avg_recall": 0,
            "miss_rate": 0,
            "avg_chunks_per_query": 0,
            "top_missing_topics": [],
            "sources": [],
        }

    try:
        # Validate date parameters
        if from_date:
            safe_from = validate_iso_date(from_date)
        if to_date:
            safe_to = validate_iso_date(to_date)

        # Build query for retrieval events with joins
        query = client.table("retrieval_events").select("*, chat_queries!inner(created_at)")

        if from_date:
            query = query.gte("chat_queries.created_at", safe_from)
        if to_date:
            query = query.lte("chat_queries.created_at", safe_to)

        response = query.execute()
        retrievals = response.data or []

        # Note: even when `retrievals` is empty, chat_responses fallback computes citation hits/sources.

        # Calculate metrics
        responses_rows: list[dict[str, Any]] = []
        try:
            resp_q = client.table("chat_responses").select(
                "query_id, citations, faithfulness, created_at"
            )
            if from_date:
                resp_q = resp_q.gte("created_at", safe_from)
            if to_date:
                resp_q = resp_q.lte("created_at", safe_to)
            responses_rows = resp_q.order("created_at", desc=True).limit(1000).execute().data or []
        except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
            responses_rows = []

        faith_by_query: dict[str, float] = {}
        for r in responses_rows:
            qid = r.get("query_id")
            fval = r.get("faithfulness")
            if qid and isinstance(fval, int | float):
                faith_by_query[str(qid)] = float(fval)

        sources_agg: dict[str, dict[str, Any]] = {}
        if retrievals:
            total_retrievals = len(retrievals)
            hit_count = sum(1 for r in retrievals if r.get("retrieval_hit"))
            hit_rate = hit_count / total_retrievals if total_retrievals > 0 else 0.0

            scores = [r.get("scores", []) for r in retrievals if r.get("scores")]
            avg_top_score = 0.0
            top_scores = []
            for sublist in scores:
                numeric = [float(s) for s in sublist if isinstance(s, int | float)]
                if numeric:
                    top_scores.append(max(numeric))
            if top_scores:
                avg_top_score = sum(top_scores) / len(top_scores)

            chunk_counts = [len(r.get("chunk_ids", [])) for r in retrievals if r.get("chunk_ids")]
            avg_chunks_per_query = sum(chunk_counts) / len(chunk_counts) if chunk_counts else 0.0

            for row in retrievals:
                docs = row.get("source_docs") or []
                row_scores = row.get("scores") or []
                qid = str(row.get("query_id") or "")
                faith = faith_by_query.get(qid)
                if not isinstance(docs, list):
                    continue
                for idx, doc in enumerate(docs):
                    if not doc:
                        continue
                    key = str(doc)
                    entry = sources_agg.setdefault(
                        key, {"count": 0, "scores": [], "faithfulness": []}
                    )
                    entry["count"] += 1
                    if idx < len(row_scores) and isinstance(row_scores[idx], int | float):
                        entry["scores"].append(float(row_scores[idx]))
                    if faith is not None:
                        entry["faithfulness"].append(faith)
            empty_retrievals = total_retrievals - hit_count
        else:
            # Fallback to chat_responses.citations if retrieval_events table is sparse
            total_retrievals = len(responses_rows)
            hit_count = sum(
                1
                for r in responses_rows
                if isinstance(r.get("citations"), list) and len(r["citations"]) > 0
            )
            hit_rate = hit_count / total_retrievals if total_retrievals > 0 else 0.0
            avg_top_score = 0.0
            empty_retrievals = total_retrievals - hit_count
            cit_counts = [
                len(r.get("citations") or [])
                for r in responses_rows
                if isinstance(r.get("citations"), list) and r.get("citations")
            ]
            avg_chunks_per_query = sum(cit_counts) / len(cit_counts) if cit_counts else 0.0

        # Enrich/fallback sources from chat_responses.citations when retrieval_events had no source_docs
        if not sources_agg and responses_rows:
            for r in responses_rows:
                cits = r.get("citations") or []
                faith = r.get("faithfulness")
                if not isinstance(cits, list):
                    continue
                for c in cits:
                    if isinstance(c, dict):
                        src = str(c.get("title") or c.get("url") or c.get("video_id") or "").strip()
                    else:
                        src = str(c or "").strip()
                    if not src:
                        continue
                    entry = sources_agg.setdefault(
                        src, {"count": 0, "scores": [], "faithfulness": []}
                    )
                    entry["count"] += 1
                    if isinstance(faith, int | float):
                        entry["faithfulness"].append(float(faith))

        sources = [
            {
                "source": src,
                "count": info["count"],
                "avg_score": (
                    round(sum(info["scores"]) / len(info["scores"]), 4) if info["scores"] else None
                ),
                "avg_faithfulness": (
                    round(sum(info["faithfulness"]) / len(info["faithfulness"]), 4)
                    if info["faithfulness"]
                    else None
                ),
            }
            for src, info in sorted(
                sources_agg.items(), key=lambda kv: kv[1]["count"], reverse=True
            )[:25]
        ]

        avg_precision = 0.0
        avg_recall = 0.0
        miss_rate = 1.0 - hit_rate if total_retrievals > 0 else 0.0
        top_missing_topics: list[Any] = []

        return {
            "total_retrievals": total_retrievals,
            "hit_rate": round(hit_rate, 4),
            "empty_retrievals": empty_retrievals,
            "avg_top_score": round(avg_top_score, 4),
            "avg_precision": avg_precision,
            "avg_recall": avg_recall,
            "miss_rate": round(miss_rate, 4),
            "avg_chunks_per_query": round(avg_chunks_per_query, 2),
            "top_missing_topics": top_missing_topics,
            "sources": sources,
        }
    except Exception as e:
        logger.error(f"Failed to get retrieval health: {e}")
        return {
            "total_retrievals": 0,
            "hit_rate": 0,
            "empty_retrievals": 0,
            "avg_top_score": 0,
            "avg_precision": 0,
            "avg_recall": 0,
            "miss_rate": 0,
            "avg_chunks_per_query": 0,
            "top_missing_topics": [],
            "sources": [],
        }


async def get_quality_data(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> dict[str, Any]:
    """Get quality data metrics."""
    client = _get_client()
    if not client:
        return {
            "faithfulness": 0.0,
            "relevancy": 0.0,
            "safety_score": 0.0,
            "manual_review_score": 0.0,
            "disagreements": [],
            "low_confidence": [],
        }

    try:
        # Validate date parameters
        if from_date:
            safe_from = validate_iso_date(from_date)
        if to_date:
            safe_to = validate_iso_date(to_date)

        # Build query for responses with joins
        query = client.table("chat_responses").select("*, chat_queries!inner(created_at)")

        if from_date:
            query = query.gte("chat_queries.created_at", safe_from)
        if to_date:
            query = query.lte("chat_queries.created_at", safe_to)

        response = query.execute()
        responses = response.data or []

        if not responses:
            return {
                "faithfulness": 0.0,
                "relevancy": 0.0,
                "safety_score": 0.0,
                "manual_review_score": 0.0,
                "disagreements": [],
                "low_confidence": [],
            }

        # Calculate average faithfulness and relevancy
        faithfulness_scores = [
            r.get("faithfulness", 0)
            for r in responses
            if isinstance(r.get("faithfulness"), int | float)
        ]
        relevancy_scores = [
            r.get("answer_relevancy", 0)
            for r in responses
            if isinstance(r.get("answer_relevancy"), int | float)
        ]

        avg_faithfulness = (
            sum(faithfulness_scores) / len(faithfulness_scores) if faithfulness_scores else 0.0
        )
        avg_relevancy = sum(relevancy_scores) / len(relevancy_scores) if relevancy_scores else 0.0

        # Parse evaluation_trace JSON for verdicts, safety, low confidence, and abstentions
        disagreements: list[dict[str, Any]] = []
        low_confidence: list[dict[str, Any]] = []
        safety_verdicts: list[bool] = []
        abstentions = {
            "crisis_redirect": 0,
            "serving_contract_violation": 0,
            "unverified_speaker": 0,
            "empty_retrieval": 0,
            "total": 0,
        }
        for r in responses:
            raw_eval = r.get("evaluation_trace")
            eval_trace: dict[str, Any] = {}
            if isinstance(raw_eval, dict):
                eval_trace = raw_eval
            elif isinstance(raw_eval, str) and raw_eval.strip():
                try:
                    parsed = json.loads(raw_eval)
                    if isinstance(parsed, dict):
                        eval_trace = parsed
                except ValueError:
                    eval_trace = {}

            if "safety_passed" in eval_trace:
                safety_verdicts.append(bool(eval_trace["safety_passed"]))
            elif "blocked" in eval_trace:
                safety_verdicts.append(not bool(eval_trace["blocked"]))
            elif isinstance(eval_trace.get("verdict"), str):
                v = eval_trace["verdict"].lower()
                if v in ("safe", "ok", "pass", "passed"):
                    safety_verdicts.append(True)
                elif v in ("blocked", "unsafe", "fail", "failed"):
                    safety_verdicts.append(False)

            conf_val = r.get("confidence")
            faith_val = r.get("faithfulness")
            if (isinstance(conf_val, int | float) and float(conf_val) < 0.6) or (
                isinstance(faith_val, int | float) and float(faith_val) < 0.6
            ):
                if len(low_confidence) < 20:
                    low_confidence.append(
                        {
                            "query_id": r.get("query_id"),
                            "confidence": conf_val,
                            "faithfulness": faith_val,
                            "created_at": r.get("created_at"),
                        }
                    )

            reason = str(
                eval_trace.get("abstain_reason")
                or eval_trace.get("block_reason")
                or eval_trace.get("reason")
                or ""
            ).lower()
            if reason:
                abstentions["total"] += 1
                if any(k in reason for k in ("crisis", "distress", "self_harm", "safety")):
                    abstentions["crisis_redirect"] += 1
                elif any(k in reason for k in ("contract", "violation", "serving")):
                    abstentions["serving_contract_violation"] += 1
                elif any(k in reason for k in ("speaker", "voice", "unverified")):
                    abstentions["unverified_speaker"] += 1
                elif any(k in reason for k in ("empty", "relevance", "withheld")):
                    abstentions["empty_retrieval"] += 1

        safety_score = (
            round(sum(1 for ok_flag in safety_verdicts if ok_flag) / len(safety_verdicts), 4)
            if safety_verdicts
            else 0.99
        )
        manual_review_score = round(avg_faithfulness, 4) if faithfulness_scores else 0.0

        return {
            "faithfulness": avg_faithfulness,
            "relevancy": avg_relevancy,
            "safety_score": safety_score,
            "manual_review_score": manual_review_score,
            "disagreements": disagreements,
            "low_confidence": low_confidence,
            "abstentions": abstentions,
        }
    except Exception as e:
        logger.error(f"Failed to get quality data: {e}")
        return {
            "faithfulness": 0.0,
            "relevancy": 0.0,
            "safety_score": 0.0,
            "manual_review_score": 0.0,
            "disagreements": [],
            "low_confidence": [],
        }


async def get_eval_runs() -> list[dict[str, Any]]:
    """Get evaluation runs."""
    client = _get_client()
    if not client:
        return []

    try:
        response = client.table("eval_runs").select("*").order("started_at", desc=True).execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get eval runs: {e}")
        return []


async def get_golden_questions() -> list[dict[str, Any]]:
    """Get golden questions."""
    client = _get_client()
    if not client:
        return []

    try:
        response = client.table("golden_questions").select("*").execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get golden questions: {e}")
        return []


async def get_ingestion_runs() -> list[dict[str, Any]]:
    """Get ingestion runs."""
    client = _get_client()
    if not client:
        return []

    try:
        response = (
            client.table("ingestion_runs").select("*").order("created_at", desc=True).execute()
        )
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get ingestion runs: {e}")
        return []


async def get_alert_rules() -> list[dict[str, Any]]:
    """Get alert rules."""
    client = _get_client()
    if not client:
        return []

    try:
        response = client.table("alert_rules").select("*").execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get alert rules: {e}")
        return []


async def get_alert_events() -> list[dict[str, Any]]:
    """Get alert events."""
    client = _get_client()
    if not client:
        return []

    try:
        response = client.table("alert_events").select("*").order("fired_at", desc=True).execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get alert events: {e}")
        return []


async def get_annotations() -> list[dict[str, Any]]:
    """Get annotations."""
    client = _get_client()
    if not client:
        return []

    try:
        response = client.table("annotations").select("*").order("created_at", desc=True).execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get annotations: {e}")
        return []


def _list_auth_users_sync(client: Client) -> list[Any]:
    """List auth users via Supabase Auth Admin API across paginated responses."""
    auth_admin = getattr(getattr(client, "auth", None), "admin", None)
    list_fn = getattr(auth_admin, "list_users", None)
    if not callable(list_fn):
        return []
    users: list[Any] = []
    page = 1
    while page <= 20:
        try:
            batch = list_fn(page=page, per_page=200)
        except TypeError:
            batch = list_fn()
            if isinstance(batch, list):
                users.extend(batch)
            elif hasattr(batch, "users"):
                users.extend(batch.users or [])
            break
        items = batch if isinstance(batch, list) else (getattr(batch, "users", None) or [])
        if not items:
            break
        users.extend(items)
        if len(items) < 200:
            break
        page += 1
    return users


async def get_admins() -> list[dict[str, Any]]:
    """Get admin users via user_roles joined with Supabase Auth Admin API (no auth_users table)."""
    client = _get_client()
    if not client:
        raise RuntimeError("Telemetry DB client is not configured; cannot list admins")
    try:
        roles_response = (
            client.table("user_roles")
            .select("id, user_id, role")
            .eq("role", "admin")
            .limit(200)
            .execute()
        )
        roles = [row for row in (roles_response.data or []) if isinstance(row, dict)]
        user_ids = {str(row["user_id"]) for row in roles if row.get("user_id")}
        user_meta: dict[str, tuple[str, str | None]] = {}
        if user_ids:
            auth_users = await asyncio.to_thread(_list_auth_users_sync, client)
            for u in auth_users:
                uid = str(u.get("id") if isinstance(u, dict) else getattr(u, "id", "") or "")
                email = u.get("email") if isinstance(u, dict) else getattr(u, "email", None)
                created = (
                    u.get("created_at") if isinstance(u, dict) else getattr(u, "created_at", None)
                )
                if uid and uid in user_ids:
                    user_meta[uid] = (str(email or "Unknown"), str(created) if created else None)
        result: list[dict[str, Any]] = []
        for row in roles:
            user_id = str(row.get("user_id") or "")
            email, created_at = user_meta.get(user_id, ("Unknown", None))
            if created_at is None:
                created_at = row.get("created_at")
            result.append(
                {
                    "id": user_id,
                    "email": email,
                    "role": row.get("role"),
                    "created_at": created_at,
                }
            )
        return result
    except Exception as e:
        logger.error(f"Failed to get admins: {e}")
        raise


async def get_model_pricing() -> list[dict[str, Any]]:
    """Get model pricing."""
    client = _get_client()
    if not client:
        return []

    try:
        response = client.table("model_pricing").select("*").execute()
        return response.data or []
    except Exception as e:
        logger.error(f"Failed to get model pricing: {e}")
        return []


async def get_top_failures(
    from_date: Optional[str] = None, to_date: Optional[str] = None, limit: int = 8
) -> list[dict[str, Any]]:
    """Get top failures by faithfulness."""
    client = _get_client()
    if not client:
        return []

    try:
        # Build query for responses with joins
        query = client.table("chat_responses").select("*, chat_queries!inner(*)")

        if from_date:
            safe_from = validate_iso_date(from_date)
            query = query.gte("chat_queries.created_at", safe_from)
        if to_date:
            safe_to = validate_iso_date(to_date)
            query = query.lte("chat_queries.created_at", safe_to)

        # Filter for low faithfulness and relevancy, then sort
        response = query.execute()
        responses = response.data or []

        # Filter out entries with null faithfulness or relevancy
        valid_responses = [
            r
            for r in responses
            if r.get("faithfulness") is not None and r.get("answer_relevancy") is not None
        ]

        # Sort by combined score (faithfulness + relevancy) ascending
        valid_responses.sort(key=lambda x: x.get("faithfulness", 0) + x.get("answer_relevancy", 0))

        # Take top limit
        top_failures = valid_responses[:limit]

        # Format for frontend
        result = []
        for failure in top_failures:
            query_data = failure.get("chat_queries", {})
            result.append(
                {
                    "query_id": failure.get("query_id"),
                    "query_text": query_data.get("query_text", "Unknown query"),
                    "faithfulness": failure.get("faithfulness", 0),
                    "answer_relevancy": failure.get("answer_relevancy", 0),
                    "created_at": failure.get("created_at"),
                    "reason": "Low faithfulness score",
                }
            )

        return result
    except Exception as e:
        logger.error(f"Failed to get top failures: {e}")
        return []


def _parse_dt(value: Optional[str]) -> datetime | None:
    if not value:
        return None
    safe = validate_iso_date(value)
    return datetime.fromisoformat(safe.replace("Z", "+00:00"))


def _parse_range_start(value: Optional[str], days: int) -> datetime:
    parsed = _parse_dt(value)
    if parsed:
        return parsed
    return datetime.now(UTC) - timedelta(days=days)


def _parse_range_end(value: Optional[str]) -> datetime:
    parsed = _parse_dt(value)
    if parsed:
        return parsed
    return datetime.now(UTC)


def _bucket_rows(
    rows: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    buckets: int,
    time_key: str,
) -> list[dict[str, Any]]:
    buckets = max(1, buckets)
    width = max((end - start).total_seconds() / buckets, 1)
    out = [
        {"bucket": (start + timedelta(seconds=i * width)).isoformat(), "items": []}
        for i in range(buckets)
    ]
    for row in rows:
        raw = row.get(time_key)
        if not raw:
            continue
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        idx = int((ts - start).total_seconds() / width)
        idx = min(max(idx, 0), buckets - 1)
        out[idx]["items"].append(row)
    return out


async def get_ragas_heatmap(
    from_date: Optional[str] = None, to_date: Optional[str] = None, buckets: int = 8
) -> list[dict[str, Any]]:
    """Get RAGAS heatmap data."""
    client = _get_client()
    if not client:
        return []

    metrics = ("faithfulness", "answer_relevancy", "context_precision", "context_recall")
    try:
        start = _parse_range_start(from_date, days=7)
        end = _parse_range_end(to_date)
        query = (
            client.table("chat_responses")
            .select("faithfulness, answer_relevancy, context_precision, context_recall, created_at")
            .gte("created_at", start.isoformat())
            .lte("created_at", end.isoformat())
        )
        rows = query.execute().data or []
        bucketed = _bucket_rows(rows, start, end, buckets, "created_at")
        out: list[dict[str, Any]] = []
        for bucket in bucketed:
            for metric in metrics:
                vals = [
                    float(r.get(metric) or 0) for r in bucket["items"] if r.get(metric) is not None
                ]
                out.append(
                    {
                        "bucket": bucket["bucket"],
                        "metric": metric,
                        "value": sum(vals) / len(vals) if vals else 0,
                        "count": len(vals),
                    }
                )
        return out
    except Exception as e:
        logger.error(f"Failed to get RAGAS heatmap: {e}")
        return []


async def get_trigger_trend(
    from_date: Optional[str] = None, to_date: Optional[str] = None, buckets: int = 14
) -> list[dict[str, Any]]:
    """Get trigger trend data."""
    client = _get_client()
    if not client:
        return []

    try:
        start = _parse_range_start(from_date, days=buckets)
        end = _parse_range_end(to_date)
        rows = (
            client.table("trigger_events")
            .select("trigger_name, trigger_type, created_at")
            .gte("created_at", start.isoformat())
            .lte("created_at", end.isoformat())
            .execute()
            .data
            or []
        )
        bucketed = _bucket_rows(rows, start, end, buckets, "created_at")
        out = []
        for bucket in bucketed:
            point: dict[str, Any] = {"bucket": bucket["bucket"]}
            for row in bucket["items"]:
                name = row.get("trigger_name") or row.get("trigger_type") or "unknown"
                point[name] = point.get(name, 0) + 1
            out.append(point)
        return out
    except Exception as e:
        logger.error(f"Failed to get trigger trend: {e}")
        return []


async def get_similarity_trend(
    from_date: Optional[str] = None, to_date: Optional[str] = None, buckets: int = 14
) -> list[dict[str, Any]]:
    """Get similarity trend data."""
    client = _get_client()
    if not client:
        return []

    try:
        start = _parse_range_start(from_date, days=buckets)
        end = _parse_range_end(to_date)
        rows = (
            client.table("retrieval_events")
            .select("scores, chat_queries!inner(created_at)")
            .gte("chat_queries.created_at", start.isoformat())
            .lte("chat_queries.created_at", end.isoformat())
            .execute()
            .data
            or []
        )
        for row in rows:
            row["bucket_created_at"] = (row.get("chat_queries") or {}).get("created_at")
        bucketed = _bucket_rows(rows, start, end, buckets, "bucket_created_at")
        out = []
        for bucket in bucketed:
            scores = []
            for row in bucket["items"]:
                row_scores = row.get("scores") or []
                if row_scores:
                    scores.append(float(row_scores[0] or 0))
            out.append(
                {
                    "bucket": bucket["bucket"],
                    "avg_top_score": sum(scores) / len(scores) if scores else 0,
                }
            )
        return out
    except Exception as e:
        logger.error(f"Failed to get similarity trend: {e}")
        return []


async def get_dead_docs(
    from_date: Optional[str] = None, to_date: Optional[str] = None
) -> list[dict[str, Any]]:
    """Get active registered/canonical sources never surfaced in retrieval_events."""
    client = _get_client()
    if not client:
        return []

    candidate_docs: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    try:
        sr_rows = (
            client.table("source_releases")
            .select("source_identity, source_url, status")
            .limit(500)
            .execute()
            .data
            or []
        )
        for row in sr_rows:
            if not isinstance(row, dict):
                continue
            src = str(row.get("source_identity") or row.get("source_url") or "").strip()
            if src and src not in seen_keys:
                seen_keys.add(src)
                candidate_docs.append(
                    {
                        "source": src,
                        "source_url": str(row.get("source_url") or ""),
                        "status": str(row.get("status") or ""),
                    }
                )
    except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        pass

    try:
        ce_rows = (
            client.table("canonical_evidence")
            .select("evidence_id, source_id, source_title, canonical_uri")
            .limit(500)
            .execute()
            .data
            or []
        )
        for row in ce_rows:
            if not isinstance(row, dict):
                continue
            src = str(
                row.get("canonical_uri")
                or row.get("source_title")
                or row.get("source_id")
                or row.get("evidence_id")
                or ""
            ).strip()
            if src and src not in seen_keys:
                seen_keys.add(src)
                candidate_docs.append(
                    {
                        "source": src,
                        "source_title": str(row.get("source_title") or ""),
                        "canonical_uri": str(row.get("canonical_uri") or ""),
                    }
                )
    except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        pass

    if not candidate_docs:
        return []

    try:
        if from_date or to_date:
            query = client.table("retrieval_events").select(
                "source_docs, chat_queries!inner(created_at)"
            )
            if from_date:
                safe_from = validate_iso_date(from_date)
                if safe_from:
                    query = query.gte("chat_queries.created_at", safe_from)
            if to_date:
                safe_to = validate_iso_date(to_date)
                if safe_to:
                    query = query.lte("chat_queries.created_at", safe_to)
        else:
            query = client.table("retrieval_events").select("source_docs")
        rows = query.limit(1000).execute().data or []
        retrieved = {str(src) for row in rows for src in (row.get("source_docs") or []) if src}
        dead: list[dict[str, Any]] = []
        for doc in candidate_docs:
            identifiers = {
                v
                for v in (
                    doc.get("source"),
                    doc.get("source_url"),
                    doc.get("source_title"),
                    doc.get("canonical_uri"),
                )
                if v
            }
            if identifiers and not (identifiers & retrieved):
                dead.append(doc)
        return dead
    except Exception as e:
        logger.error(f"Failed to get dead docs: {e}")
        return []


async def get_empty_retrievals(
    from_date: Optional[str] = None, to_date: Optional[str] = None, limit: int = 20
) -> list[dict[str, Any]]:
    """Get queries where retrieval missed or returned zero citations, with top retrieval score."""
    client = _get_client()
    if not client:
        return []

    try:
        # Build query for responses
        query = client.table("chat_responses").select("*, chat_queries!inner(*)")

        if from_date:
            safe_from = validate_iso_date(from_date)
            if safe_from:
                query = query.gte("chat_queries.created_at", safe_from)
        if to_date:
            safe_to = validate_iso_date(to_date)
            if safe_to:
                query = query.lte("chat_queries.created_at", safe_to)

        response = query.order("created_at", desc=True).limit(max(limit * 5, 100)).execute()
        responses = response.data or []

        retrieval_by_query: dict[str, dict[str, Any]] = {}
        query_ids = [str(r["query_id"]) for r in responses if r.get("query_id")]
        if query_ids:
            try:
                re_rows = (
                    client.table("retrieval_events")
                    .select("query_id, scores, retrieval_hit")
                    .in_("query_id", query_ids[:200])
                    .execute()
                    .data
                    or []
                )
                for row in re_rows:
                    if isinstance(row, dict) and row.get("query_id"):
                        retrieval_by_query[str(row["query_id"])] = row
            except (
                _PostgrestAPIError,
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                AttributeError,
            ):
                retrieval_by_query = {}

        # Filter for empty citations OR retrieval_hit == False
        empty_responses = []
        for r in responses:
            cits = r.get("citations")
            has_no_citations = not cits or (isinstance(cits, list) and len(cits) == 0)
            re_row = retrieval_by_query.get(str(r.get("query_id") or ""))
            retrieval_missed = re_row is not None and re_row.get("retrieval_hit") is False
            if has_no_citations or retrieval_missed:
                empty_responses.append(r)

        top_empty = empty_responses[:limit]

        result = []
        for empty in top_empty:
            query_data = empty.get("chat_queries") or {}
            qid = str(empty.get("query_id") or "")
            re_row = retrieval_by_query.get(qid) or {}
            raw_scores = re_row.get("scores") or []
            numeric_scores = [float(s) for s in raw_scores if isinstance(s, int | float)]
            top_score = round(max(numeric_scores), 4) if numeric_scores else None
            result.append(
                {
                    "query_id": empty.get("query_id"),
                    "query_text": query_data.get("query_text", "Unknown query"),
                    "created_at": empty.get("created_at"),
                    "top_score": top_score,
                    "retrieval_hit": re_row.get("retrieval_hit"),
                }
            )

        return result
    except Exception as e:
        logger.error(f"Failed to get empty retrievals: {e}")
        return []


async def get_ingestion_health() -> dict[str, Any]:
    """Get ingestion health status."""
    client = _get_client()
    if not client:
        return {
            "status": "unknown",
            "last_run": "",
            "indexed_docs": 0,
            "failed_docs": 0,
            "total_runs": 0,
            "ok": 0,
            "partial": 0,
            "failed": 0,
            "total_chunks": 0,
        }

    try:
        response = client.table("ingestion_runs").select("*").execute()
        runs = response.data or []

        indexed_docs = 0
        failed_docs = 0
        total_runs = len(runs)
        ok = 0
        partial = 0
        failed = 0
        total_chunks = 0
        last_run = ""

        for run in runs:
            status = run.get("status", "").lower()
            chunks = run.get("chunks_added", 0)
            run_time = run.get("created_at", "")

            total_chunks += chunks

            if status in ("ok", "success", "completed", "succeeded"):
                ok += 1
                indexed_docs += chunks
            elif status == "partial":
                partial += 1
                indexed_docs += chunks
            elif status in ("failed", "error"):
                failed += 1
                failed_docs += chunks

            if run_time and (not last_run or run_time > last_run):
                last_run = run_time

        # Determine overall status
        if failed > 0:
            status = "degraded"
        elif total_runs > 0:
            status = "healthy"
        else:
            status = "unknown"

        if not last_run:
            last_run = datetime.now().isoformat()

        return {
            "status": status,
            "last_run": last_run,
            "indexed_docs": indexed_docs,
            "failed_docs": failed_docs,
            "total_runs": total_runs,
            "ok": ok,
            "partial": partial,
            "failed": failed,
            "total_chunks": total_chunks,
        }
    except Exception as e:
        logger.error(f"Failed to get ingestion health: {e}")
        return {
            "status": "unknown",
            "last_run": "",
            "indexed_docs": 0,
            "failed_docs": 0,
            "total_runs": 0,
            "ok": 0,
            "partial": 0,
            "failed": 0,
            "total_chunks": 0,
        }


async def get_prompt_metrics_by_version() -> Any:
    """Get prompt metrics by version."""
    client = _get_client()
    if not client:
        return []

    try:
        prompts = client.table("prompt_versions").select("*").execute().data or []
        queries = (
            client.table("chat_queries")
            .select(
                "prompt_version_id, latency_ms, "
                "chat_responses(faithfulness, answer_relevancy, hallucination_flag)"
            )
            .execute()
            .data
            or []
        )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in queries:
            key = row.get("prompt_version_id")
            if key:
                grouped.setdefault(key, []).append(row)

        out = []
        for prompt in prompts:
            rows = grouped.get(prompt.get("id"), [])
            faith = []
            rel = []
            latencies = []
            responses = []
            for row in rows:
                if row.get("latency_ms") is not None:
                    latencies.append(float(row["latency_ms"]))
                for response in row.get("chat_responses") or []:
                    responses.append(response)
                    if response.get("faithfulness") is not None:
                        faith.append(float(response["faithfulness"]))
                    if response.get("answer_relevancy") is not None:
                        rel.append(float(response["answer_relevancy"]))
            hallucination_rate = (
                sum(1 for r in responses if r.get("hallucination_flag")) / len(responses)
                if responses
                else 0
            )
            avg_faithfulness = sum(faith) / len(faith) if faith else 0
            avg_answer_relevancy = sum(rel) / len(rel) if rel else 0
            out.append(
                {
                    "prompt_version_id": prompt.get("id"),
                    "name": prompt.get("name"),
                    "version": prompt.get("version"),
                    "active": prompt.get("active"),
                    "query_count": len(rows),
                    "avg_latency_ms": sum(latencies) / len(latencies) if latencies else 0,
                    "avg_faithfulness": avg_faithfulness,
                    "avg_answer_relevancy": avg_answer_relevancy,
                    # PromptsPage.tsx's bar chart reads these — mirrors
                    # mockData.ts::getPromptMetricsByVersion's shape exactly,
                    # since that's the dev-fallback the frontend was actually
                    # built and tested against.
                    "label": f"{prompt.get('name')} v{prompt.get('version')}",
                    "faithfulness": avg_faithfulness,
                    "answer_relevancy": avg_answer_relevancy,
                    "hallucination_rate": hallucination_rate,
                }
            )
        return out
    except Exception as e:
        logger.error(f"Failed to get prompt metrics: {e}")
        return []


async def get_live_feed() -> list[dict[str, Any]]:
    """Get live feed (recent queries)."""
    return await get_recent_traces(limit=10)


async def get_query_trace(query_id: str) -> Optional[dict[str, Any]]:
    """Fetch a complete query trace by query_id from Supabase."""
    client = _get_client()
    if not client:
        raise TelemetryBackendError("Telemetry storage unavailable")

    try:
        # Fetch the query
        query_resp = client.table("chat_queries").select("*").eq("id", query_id).execute()
        if not query_resp.data:
            return None
        query = query_resp.data[0]

        # Fetch the prompt version this query was generated with (old traces
        # that predate prompt versioning have no prompt_version_id — prompt
        # stays None for those, matching prior behavior).
        prompt = None
        prompt_version_id = query.get("prompt_version_id")
        if prompt_version_id:
            prompt_resp = (
                client.table("prompt_versions").select("*").eq("id", prompt_version_id).execute()
            )
            prompt = prompt_resp.data[0] if prompt_resp.data else None

        # Fetch corresponding response
        response_resp = (
            client.table("chat_responses").select("*").eq("query_id", query_id).execute()
        )
        response = response_resp.data[0] if response_resp.data else None

        # Fetch retrieval events
        retrieval_resp = (
            client.table("retrieval_events").select("*").eq("query_id", query_id).execute()
        )
        retrieval = retrieval_resp.data[0] if retrieval_resp.data else None

        # Fetch spans
        spans_resp = (
            client.table("trace_spans")
            .select("*")
            .eq("query_id", query_id)
            .order("start_ms")
            .execute()
        )
        spans = []
        for span in spans_resp.data or []:
            if "name" not in span and span.get("span_name"):
                span["name"] = span["span_name"]
            spans.append(span)

        # Fetch triggers
        triggers_resp = (
            client.table("trigger_events").select("*").eq("query_id", query_id).execute()
        )
        triggers = triggers_resp.data or []

        # Fetch safety events
        safety_resp = client.table("safety_events").select("*").eq("query_id", query_id).execute()
        safety = safety_resp.data or []

        return {
            "query": query,
            "prompt": prompt,
            "retrieval": retrieval,
            "response": response,
            "spans": spans,
            "triggers": triggers,
            # feedback_events.query_id exists in the schema (migration
            # 20260615044110) but is never populated: feedback_service.py's
            # create_feedback() and schemas/feedback.py's FeedbackCreate have
            # no query_id field, and the frontend (submitFeedbackToBackend in
            # src/lib/chat/transport.ts) never sends one. Every row's
            # query_id is NULL, so there is nothing real to join against yet
            # — wiring this up needs a coordinated API-contract + frontend
            # change to populate query_id at feedback-submission time, not a
            # fuzzy match on query/answer text here.
            "feedback": None,
            "safety": safety,
        }
    except Exception as e:
        logger.error(f"Failed to get query trace {sanitize_log_input(str(query_id))}: {e}")
        raise TelemetryBackendError(f"Database error fetching trace {query_id}: {e}") from e


async def get_node_latencies(limit: int = 1000) -> list[dict[str, Any]]:
    """Fetch average latencies of trace spans aggregated by node name."""
    client = _get_client()
    if not client:
        return []
    try:
        resp = (
            client.table("trace_spans")
            .select("name, duration_ms")
            .order("start_ms", desc=True)
            .limit(limit)
            .execute()
        )
        if not resp.data:
            return []

        # Aggregate in Python
        node_latencies = {}
        for row in resp.data:
            name = row.get("name")
            dur = row.get("duration_ms") or 0.0
            if name:
                if name not in node_latencies:
                    node_latencies[name] = []
                node_latencies[name].append(dur)

        averages = []
        for name, durs in node_latencies.items():
            averages.append(
                {
                    "node": name,
                    "avg_latency_ms": round(sum(durs) / len(durs), 2) if durs else 0.0,
                    "count": len(durs),
                }
            )
        return averages
    except Exception as e:
        logger.error(f"Failed to query node latencies: {e}")
        return []


async def get_routing_distribution(hours: int = 24) -> list[dict]:
    """Route decision distribution from chat_queries over the given window."""
    client = _get_client()
    if not client:
        return []
    from datetime import datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    try:

        def _query():
            # Query chat_queries for route_decision distribution
            resp = (
                client.table("chat_queries")
                .select("route_decision, latency_ms")
                .gte("created_at", cutoff)
                .not_.is_("route_decision", "null")
                .execute()
            )
            return resp.data or []

        rows = await asyncio.wait_for(asyncio.to_thread(_query), timeout=5.0)
        # Aggregate in Python (Supabase REST doesn't support GROUP BY)
        from collections import defaultdict

        agg = defaultdict(lambda: {"count": 0, "total_latency": 0, "latencies": []})
        for row in rows:
            raw_rd = row.get("route_decision") or "unknown"
            rd = canonicalize_route_decision(raw_rd)
            latency = row.get("latency_ms") or 0
            agg[rd]["count"] += 1
            agg[rd]["total_latency"] += latency
            agg[rd]["latencies"].append(latency)
        result = []
        for rd, data in sorted(agg.items(), key=lambda x: x[1]["count"], reverse=True):
            latencies = sorted(data["latencies"])
            p95_idx = (
                max(0, min(math.ceil(0.95 * len(latencies)) - 1, len(latencies) - 1))
                if latencies
                else 0
            )
            result.append(
                {
                    "route_decision": rd,
                    "count": data["count"],
                    "avg_latency_ms": round(data["total_latency"] / data["count"], 1)
                    if data["count"]
                    else 0,
                    "p95_latency_ms": latencies[p95_idx] if latencies else 0,
                }
            )
        return result
    except Exception as e:
        logger.warning("get_routing_distribution failed: %s", e)
        return []


async def get_routing_tier_distribution(hours: int = 24) -> list[dict]:
    """Query tier distribution from router_decisions table."""
    client = _get_client()
    if not client:
        return []
    from datetime import datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    try:

        def _query():
            resp = (
                client.table("router_decisions")
                .select("tier, method, confidence, shadow_tier")
                .gte("created_at", cutoff)
                .execute()
            )
            return resp.data or []

        rows = await asyncio.wait_for(asyncio.to_thread(_query), timeout=5.0)
        from collections import defaultdict

        agg = defaultdict(
            lambda: {"count": 0, "total_confidence": 0.0, "shadow_tiers": defaultdict(int)}
        )
        for row in rows:
            key = (row.get("tier") or "unknown", row.get("method") or "unknown")
            agg[key]["count"] += 1
            agg[key]["total_confidence"] += row.get("confidence") or 0.0
            st = row.get("shadow_tier")
            if st:
                agg[key]["shadow_tiers"][st] += 1
        result = []
        for (tier, method), data in sorted(agg.items(), key=lambda x: x[1]["count"], reverse=True):
            entry = {
                "tier": tier,
                "method": method,
                "count": data["count"],
                "avg_confidence": round(data["total_confidence"] / data["count"], 4)
                if data["count"]
                else 0,
            }
            if data["shadow_tiers"]:
                entry["shadow_tier_distribution"] = dict(data["shadow_tiers"])
            result.append(entry)
        return result
    except Exception as e:
        logger.warning("get_routing_tier_distribution failed: %s", e)
        return []


async def get_routing_timeseries(hours: int = 24, bucket_minutes: int = 60) -> list[dict]:
    """Time-bucketed route_decision distribution for chart rendering."""
    client = _get_client()
    if not client:
        return []
    from datetime import datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    try:

        def _query():
            resp = (
                client.table("chat_queries")
                .select("created_at, route_decision")
                .gte("created_at", cutoff)
                .not_.is_("route_decision", "null")
                .order("created_at")
                .execute()
            )
            return resp.data or []

        rows = await asyncio.wait_for(asyncio.to_thread(_query), timeout=10.0)
        from collections import defaultdict

        buckets = defaultdict(lambda: defaultdict(int))
        for row in rows:
            ts = row.get("created_at", "")
            raw_rd = row.get("route_decision") or "unknown"
            rd = canonicalize_route_decision(raw_rd)
            # Truncate to bucket using full epoch flooring
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                epoch_sec = int(dt.timestamp())
                bucket_sec = max(1, bucket_minutes * 60)
                floored_sec = (epoch_sec // bucket_sec) * bucket_sec
                bucket_dt = datetime.fromtimestamp(floored_sec, tz=UTC)
                bucket_key = bucket_dt.isoformat()
            except (ValueError, AttributeError):
                continue
            buckets[bucket_key][rd] += 1
        result = []
        for bucket_key in sorted(buckets.keys()):
            for rd, count in buckets[bucket_key].items():
                result.append(
                    {
                        "bucket": bucket_key,
                        "route_decision": rd,
                        "count": count,
                    }
                )
        return result
    except Exception as e:
        logger.warning("get_routing_timeseries failed: %s", e)
        return []


async def get_routing_layer_stats(hours: int = 24) -> list[dict]:
    """Per-layer routing statistics from route_metadata in chat_queries."""
    client = _get_client()
    if not client:
        return []
    from datetime import datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    try:

        def _query():
            resp = (
                client.table("chat_queries")
                .select("route_decision, latency_ms")
                .gte("created_at", cutoff)
                .not_.is_("route_decision", "null")
                .execute()
            )
            return resp.data or []

        rows = await asyncio.wait_for(asyncio.to_thread(_query), timeout=5.0)
        # Categorize route_decisions into layers
        layer_map = {
            "hot_cache": "cache_check",
            "vector_cache_p90": "cache_check",
            "semantic_cache": "cache_check",
            "doctrine_cache": "doctrine_cache",
            "instant_greeting": "casual_short_circuit",
            "crisis_preempted": "distress_stage",
            "bounded_comparison_short_circuit": "bounded_comparison",
            "blocked": "input_guardrails",
            "safety_violation": "input_guardrails",
            "distress": "distress_stage",
            "query": "graph_generation",
            "factual": "graph_generation",
            "comparative": "graph_generation",
            "meditation": "graph_generation",
            "grounded_partial_evidence": "graph_generation",
            "limited_comparison_fallback": "graph_generation",
            "reflective_fallback": "graph_generation",
            "no_context_short_circuit": "graph_generation",
            "official_live_web_results": "graph_generation",
            "casual": "graph_intent_router",
            "adversarial": "graph_intent_router",
            "error": "pipeline_coordinator",
            "timeout": "pipeline_coordinator",
        }
        from collections import defaultdict

        agg = defaultdict(lambda: {"count": 0, "total_latency": 0, "decisions": defaultdict(int)})
        for row in rows:
            raw_rd = row.get("route_decision") or "unknown"
            rd = canonicalize_route_decision(raw_rd)
            layer = layer_map.get(rd, "graph_intent_router")
            latency = row.get("latency_ms") or 0
            agg[layer]["count"] += 1
            agg[layer]["total_latency"] += latency
            agg[layer]["decisions"][rd] += 1
        result = []
        for layer, data in sorted(agg.items(), key=lambda x: x[1]["count"], reverse=True):
            top_decisions = sorted(data["decisions"].items(), key=lambda x: x[1], reverse=True)[:5]
            result.append(
                {
                    "layer": layer,
                    "decision_count": data["count"],
                    "avg_latency_ms": round(data["total_latency"] / data["count"], 1)
                    if data["count"]
                    else 0,
                    "top_decisions": [{"decision": d, "count": c} for d, c in top_decisions],
                }
            )
        return result
    except Exception as e:
        logger.warning("get_routing_layer_stats failed: %s", e)
        return []


async def get_routing_confidence_heatmap(hours: int = 24) -> list[dict]:
    """Confidence score distribution per tier/method for calibration monitoring."""
    client = _get_client()
    if not client:
        return []
    from datetime import datetime, timedelta

    cutoff = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    try:

        def _query():
            resp = (
                client.table("router_decisions")
                .select("tier, method, confidence")
                .gte("created_at", cutoff)
                .execute()
            )
            return resp.data or []

        rows = await asyncio.wait_for(asyncio.to_thread(_query), timeout=5.0)
        from collections import defaultdict

        heatmap = defaultdict(lambda: defaultdict(int))
        low_confidence_count = 0
        total_count = len(rows)
        for row in rows:
            tier = row.get("tier") or "unknown"
            method = row.get("method") or "unknown"
            conf = row.get("confidence") or 0.0
            # Bucket confidence into 0.1 increments
            bucket = f"{int(conf * 10) / 10:.1f}-{int(conf * 10 + 1) / 10:.1f}"
            key = f"{tier}|{method}"
            heatmap[key][bucket] += 1
            if conf < 0.5:
                low_confidence_count += 1
        result = []
        for key, buckets in sorted(heatmap.items()):
            tier, method = key.split("|", 1)
            result.append(
                {
                    "tier": tier,
                    "method": method,
                    "buckets": dict(buckets),
                }
            )
        # Add alert metadata
        alert = None
        if total_count > 0 and (low_confidence_count / total_count) > 0.30:
            alert = {
                "level": "warning",
                "message": f"Confidence drift detected: {low_confidence_count}/{total_count} ({round(low_confidence_count / total_count * 100, 1)}%) routing decisions have confidence < 0.5",
                "low_confidence_pct": round(low_confidence_count / total_count * 100, 1),
            }
        return {"heatmap": result, "alert": alert, "total_decisions": total_count}
    except Exception as e:
        logger.warning("get_routing_confidence_heatmap failed: %s", e)
        return {"heatmap": [], "alert": None, "total_decisions": 0}


async def get_recent_hour_stats() -> dict[str, Any]:
    """Return query count and USD spend for the trailing 60 minutes (fail-open)."""
    client = _get_client()
    if not client:
        return {"queries_last_hour": 0, "cost_last_hour_usd": 0.0}
    cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    queries_last_hour = 0
    cost_last_hour = 0.0
    query_rows: list[dict[str, Any]] = []
    try:
        q_resp = (
            client.table("chat_queries")
            .select("cost_estimate", count="exact")
            .gte("created_at", cutoff)
            .limit(1000)
            .execute()
        )
        query_rows = q_resp.data or []
        queries_last_hour = int(q_resp.count or len(query_rows) or 0)
    except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        query_rows = []

    try:
        tu_rows = (
            client.table("token_usage")
            .select("cost_usd")
            .gte("created_at", cutoff)
            .limit(1000)
            .execute()
            .data
            or []
        )
    except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        tu_rows = []

    if tu_rows:
        cost_last_hour = sum(float(r.get("cost_usd") or 0.0) for r in tu_rows)
    elif query_rows:
        cost_last_hour = sum(float(r.get("cost_estimate") or 0.0) for r in query_rows)

    return {
        "queries_last_hour": queries_last_hour,
        "cost_last_hour_usd": round(float(cost_last_hour), 6),
    }


async def get_cost_summary(
    days: int = 30,
    tenant_id: Optional[str] = None,
) -> dict[str, Any]:
    """Aggregate token and USD cost totals (with model & endpoint breakdowns) for admin API."""
    client = _get_client()
    window_days = max(1, min(int(days), 365))
    empty = {
        "days": window_days,
        "tenant_id": tenant_id,
        "total_tokens_in": 0,
        "total_tokens_out": 0,
        "total_tokens": 0,
        "total_cost_usd": 0.0,
        "total_cost_inr": 0.0,
        "by_model": [],
        "by_endpoint": [],
    }
    if not client:
        return empty

    cutoff = (datetime.now(UTC) - timedelta(days=window_days)).isoformat()
    rows: list[dict[str, Any]] = []
    try:
        q = (
            client.table("token_usage")
            .select("tenant_id, model, tokens_in, tokens_out, cost_usd, endpoint, created_at")
            .gte("created_at", cutoff)
        )
        if tenant_id:
            q = q.eq("tenant_id", tenant_id)
        rows = q.order("created_at", desc=True).limit(5000).execute().data or []
    except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        rows = []

    if not rows:
        try:
            cq = (
                client.table("chat_queries")
                .select("model, prompt_tokens, completion_tokens, cost_estimate, created_at")
                .gte("created_at", cutoff)
                .order("created_at", desc=True)
                .limit(5000)
                .execute()
                .data
                or []
            )
            rows = [
                {
                    "model": r.get("model") or "unknown",
                    "tokens_in": r.get("prompt_tokens") or 0,
                    "tokens_out": r.get("completion_tokens") or 0,
                    "cost_usd": r.get("cost_estimate") or 0.0,
                    "endpoint": "/api/chat",
                }
                for r in cq
            ]
        except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
            return empty

    total_in = 0
    total_out = 0
    total_cost = 0.0
    model_agg: dict[str, dict[str, Any]] = {}
    ep_agg: dict[str, dict[str, Any]] = {}
    for row in rows:
        tin = int(row.get("tokens_in") or 0)
        tout = int(row.get("tokens_out") or 0)
        cost = float(row.get("cost_usd") or 0.0)
        m_name = str(row.get("model") or "unknown")
        ep_name = str(row.get("endpoint") or "/api/chat")
        total_in += tin
        total_out += tout
        total_cost += cost
        mb = model_agg.setdefault(
            m_name, {"model": m_name, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "calls": 0}
        )
        mb["tokens_in"] += tin
        mb["tokens_out"] += tout
        mb["cost_usd"] += cost
        mb["calls"] += 1
        eb = ep_agg.setdefault(
            ep_name,
            {"endpoint": ep_name, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "calls": 0},
        )
        eb["tokens_in"] += tin
        eb["tokens_out"] += tout
        eb["cost_usd"] += cost
        eb["calls"] += 1

    total_cost_rounded = round(total_cost, 6)
    by_model = sorted(
        ({**v, "cost_usd": round(v["cost_usd"], 6)} for v in model_agg.values()),
        key=lambda x: x["cost_usd"],
        reverse=True,
    )
    by_endpoint = sorted(
        ({**v, "cost_usd": round(v["cost_usd"], 6)} for v in ep_agg.values()),
        key=lambda x: x["cost_usd"],
        reverse=True,
    )
    return {
        "days": window_days,
        "tenant_id": tenant_id,
        "total_tokens_in": total_in,
        "total_tokens_out": total_out,
        "total_tokens": total_in + total_out,
        "total_cost_usd": total_cost_rounded,
        "total_cost_inr": round(total_cost_rounded * 84.0, 4),
        "by_model": by_model,
        "by_endpoint": by_endpoint,
    }


async def promote_admin(email: str) -> dict[str, Any]:
    """Promote an existing Supabase Auth user to admin by email via auth.admin.list_users()."""
    client = _get_client()
    if not client:
        raise TelemetryBackendError("Telemetry DB client is not configured")
    clean_email = (email or "").strip().lower()
    if not clean_email:
        raise ValueError("Email is required")

    auth_users = await asyncio.to_thread(_list_auth_users_sync, client)
    target_user_id: Optional[str] = None
    for u in auth_users:
        u_email = (u.get("email") if isinstance(u, dict) else getattr(u, "email", None)) or ""
        if str(u_email).strip().lower() == clean_email:
            uid = u.get("id") if isinstance(u, dict) else getattr(u, "id", None)
            if uid:
                target_user_id = str(uid)
                break

    if not target_user_id:
        raise LookupError(f"User not found: {clean_email}")

    existing = (
        client.table("user_roles")
        .select("id")
        .eq("user_id", target_user_id)
        .eq("role", "admin")
        .limit(1)
        .execute()
    )
    if getattr(existing, "data", None):
        return {
            "ok": True,
            "message": "User is already an admin",
            "user_id": target_user_id,
            "email": clean_email,
            "already_admin": True,
        }

    client.table("user_roles").insert({"user_id": target_user_id, "role": "admin"}).execute()
    return {
        "ok": True,
        "message": "User promoted to admin",
        "user_id": target_user_id,
        "email": clean_email,
        "already_admin": False,
    }


async def add_trace_annotation(
    response_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    label: str = "",
    notes: str = "",
    promoted_to_golden: bool = False,
    *,
    query_id: Optional[str] = None,
) -> dict[str, Any]:
    """Persist a trace quality annotation to public.annotations."""
    client = _get_client()
    if not client:
        raise TelemetryBackendError("Telemetry DB client is not configured")

    clean_label = (label or "").strip()
    if not clean_label:
        raise ValueError("Annotation label is required")

    resolved_response_id = (response_id or "").strip() or None
    if not resolved_response_id and query_id:
        rows = (
            client.table("chat_responses")
            .select("id")
            .eq("query_id", str(query_id).strip())
            .limit(1)
            .execute()
            .data
            or []
        )
        if rows and isinstance(rows[0], dict) and rows[0].get("id"):
            resolved_response_id = str(rows[0]["id"])

    if not resolved_response_id:
        raise ValueError("response_id (or resolvable query_id) is required")

    payload: dict[str, Any] = {
        "response_id": resolved_response_id,
        "reviewer_id": (str(reviewer_id).strip() or None) if reviewer_id else None,
        "label": clean_label,
        "notes": (notes or "").strip(),
        "promoted_to_golden": bool(promoted_to_golden),
    }
    resp = client.table("annotations").insert(payload).execute()
    rows = resp.data or []
    return rows[0] if rows and isinstance(rows[0], dict) else payload


async def list_ingest_jobs(limit: int = 50) -> list[dict[str, Any]]:
    """List durable ingest jobs from public.ingest_jobs newest-first."""
    client = _get_client()
    if not client:
        return []
    bounded = max(1, min(int(limit), 500))
    try:
        resp = (
            client.table("ingest_jobs")
            .select("*")
            .order("created_at", desc=True)
            .limit(bounded)
            .execute()
        )
        return list(resp.data or [])
    except (_PostgrestAPIError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
        logger.warning("Failed to list ingest_jobs: %s", e)
        return []
