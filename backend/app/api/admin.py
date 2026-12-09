"""
Admin dashboard API routes.

Unit 13 — moved from `routers/admin.py` into `app.api`.
"""

import asyncio
import inspect
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, Optional, cast

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app import telemetry_db
from app.admin_telemetry import operations_snapshot, trace_detail, trace_summary
from app.config import settings
from app.dependencies import ServiceContainer, get_container, get_container_async
from app.runtime_budget import read_spend_ledger
from app.sanitization import sanitize_log_input
from app.telemetry_db import (
    TelemetryBackendError,
    get_admins,
    get_alert_events,
    get_alert_rules,
    get_annotations,
    get_available_models,
    get_dead_docs,
    get_empty_retrievals,
    get_eval_runs,
    get_golden_questions,
    get_ingestion_health,
    get_ingestion_runs,
    get_kpis,
    get_live_feed,
    get_model_pricing,
    get_node_latencies,
    get_prompt_metrics_by_version,
    get_quality_data,
    get_query_trace,
    get_ragas_heatmap,
    get_recent_traces,
    get_retrieval_health,
    get_routing_confidence_heatmap,
    get_routing_distribution,
    get_routing_layer_stats,
    get_routing_tier_distribution,
    get_routing_timeseries,
    get_safety_events,
    get_similarity_trend,
    get_timeseries_data,
    get_top_failures,
    get_topic_clusters,
    get_trigger_events,
    get_trigger_trend,
)
from celery_config import celery_app
from schemas.feedback import FeedbackResponse
from services.auth_service import require_aal2, require_admin
from services.feedback_service import FeedbackService


class _AdminActionResult(BaseModel):
    ok: bool = True
    message: Optional[str] = None


async def _require_admin(user: dict = Depends(require_aal2)) -> dict:
    """Compatibility wrapper for the canonical auth-service admin dependency."""
    return await require_admin(user)


logger = logging.getLogger(__name__)

admin_router = APIRouter(tags=["admin"])


def _project_trace_summary(trace: dict[str, Any]) -> dict[str, Any]:
    if "privileged" in inspect.signature(trace_summary).parameters:
        return trace_summary(trace, privileged=True)
    return trace_summary(trace)


def _project_trace_detail(trace: dict[str, Any]) -> dict[str, Any]:
    if "privileged" in inspect.signature(trace_detail).parameters:
        return trace_detail(trace, privileged=True)
    return trace_detail(trace)


@admin_router.get("/traces")
async def fetch_telemetry_traces(
    limit: int = 50,
    search: Optional[str] = None,
    prompt_version_id: Optional[str] = None,
    model: Optional[str] = None,
    min_judge_score: Optional[float] = Query(None, ge=0.0, le=1.0),
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Fetch recent traces for Admin UI. Requires admin authentication."""
    try:
        traces = await get_recent_traces(
            min(limit, 200),
            search=search,
            prompt_version_id=prompt_version_id,
            model=model,
            min_judge_score=min_judge_score,
            from_date=from_date,
            to_date=to_date,
        )
    except TelemetryBackendError as e:
        raise HTTPException(status_code=503, detail="Telemetry storage unavailable") from e
    return [_project_trace_summary(trace) for trace in traces]


@admin_router.get("/traces/{trace_id}")
async def fetch_query_trace(
    trace_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Fetch a single detailed trace by query ID. Requires admin authentication."""
    from app.telemetry_db import TelemetryBackendError

    try:
        trace = await get_query_trace(trace_id)
    except TelemetryBackendError as e:
        raise HTTPException(status_code=503, detail="Telemetry storage unavailable") from e
    if not trace:
        raise HTTPException(status_code=404, detail=f"Trace {trace_id} not found")
    return _project_trace_detail(trace)


@admin_router.get("/operations/snapshot")
async def get_operations_snapshot(
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Return bounded aggregate evidence for the privacy-safe operations view."""
    try:
        traces = await get_recent_traces(200)
    except TelemetryBackendError as e:
        raise HTTPException(status_code=503, detail="Telemetry storage unavailable") from e
    return operations_snapshot(
        traces,
        model_policy_id=settings.openrouter_policy_id,
        budget_guard_enabled=settings.openrouter_budget_guard_enabled,
        release_readiness=_source_release_readiness(),
    )


@admin_router.get("/prompts")
async def fetch_prompts(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        return []
    try:
        res = client.table("prompt_versions").select("*").execute()
        return [r for r in (res.data or []) if isinstance(r, dict)]
    except Exception as e:
        logger.error(f"Failed to fetch prompts: {e}")
        return []


@admin_router.get("/feedback", response_model=list[FeedbackResponse])
async def fetch_admin_feedback(
    limit: int = 100,
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Fetch real seeker feedback (feedback_events table) for the admin dashboard."""
    service = FeedbackService()
    return await service.get_feedback_history(limit=min(limit, 200))


class DoctrineTermUpdate(BaseModel):
    canonical: str = Field(..., min_length=1)
    variants: list[str] = Field(default_factory=list)
    enabled: bool = True


@admin_router.get("/doctrine-terms")
async def fetch_doctrine_terms(
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Effective doctrine-term correction map (code defaults + admin overrides)."""
    from services.doctrine_terms import load_doctrine_terms

    return {"terms": load_doctrine_terms()}


@admin_router.post("/doctrine-terms")
async def upsert_doctrine_term(
    body: DoctrineTermUpdate,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Add/update a canonical term + its mis-transcription variants. Applies without a restart —
    the whisper bias, ingest corrector and output cleanup all read the shared source of truth."""
    from app.telemetry_db import _get_client
    from services.doctrine_terms import reload as reload_doctrine_terms

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        await asyncio.to_thread(
            lambda: (
                client.table("doctrine_terms")
                .upsert(
                    {
                        "canonical": body.canonical.strip(),
                        "variants": body.variants,
                        "enabled": body.enabled,
                        "updated_by": user.get("email") or user.get("id"),
                    },
                    on_conflict="canonical",
                )
                .execute()
            )
        )
    except Exception as e:
        logger.error(f"Failed to upsert doctrine term: {e}")
        raise HTTPException(
            status_code=500, detail="Failed to save doctrine term. Please try again."
        )
    reload_doctrine_terms()  # hot-reload the correction map (no restart needed)
    return {"ok": True, "canonical": body.canonical.strip()}


@admin_router.get("/rag-flow-graph")
async def get_rag_flow_graph(
    strategy: str = "standard",
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """
    Expose the active RAG graph strategy nodes and edges, merged with average timing latencies.
    Requires admin authentication.
    """

    try:
        if strategy == "first_person":
            latencies = await get_node_latencies(limit=1000)
            latency_map = {item["node"]: item for item in latencies}

            fp_nodes_def = [
                {"id": "fp_input", "label": "Seeker Query Intake", "fallback_ms": 12.0},
                {
                    "id": "fp_directness_gate",
                    "label": "FP Directness & Relevance Gate",
                    "fallback_ms": 48.0,
                },
                {"id": "fp_asr_resolver", "label": "ASR Timestamp Resolver", "fallback_ms": 32.0},
                {
                    "id": "fp_ecapa_verify",
                    "label": "ECAPA Acoustic Attribution",
                    "fallback_ms": 110.0,
                },
                {"id": "fp_rights_gate", "label": "B5 Rights Clearing Gate", "fallback_ms": 15.0},
                {
                    "id": "fp_context_harness",
                    "label": "Context Harness Assembler",
                    "fallback_ms": 65.0,
                },
                {
                    "id": "fp_schema_contract",
                    "label": "B4 Serving Contract Guard",
                    "fallback_ms": 8.0,
                },
                {
                    "id": "fp_audio_output",
                    "label": "Verbatim Audio & Citation",
                    "fallback_ms": 18.0,
                },
            ]
            fp_edges_def = [
                ("fp_input", "fp_directness_gate"),
                ("fp_directness_gate", "fp_asr_resolver"),
                ("fp_asr_resolver", "fp_ecapa_verify"),
                ("fp_ecapa_verify", "fp_rights_gate"),
                ("fp_rights_gate", "fp_context_harness"),
                ("fp_context_harness", "fp_schema_contract"),
                ("fp_schema_contract", "fp_audio_output"),
            ]
            nodes = [
                {
                    "id": item["id"],
                    "label": item["label"],
                    "avg_latency_ms": latency_map.get(item["id"], {}).get(
                        "avg_latency_ms", item["fallback_ms"]
                    ),
                    "invocation_count": latency_map.get(item["id"], {}).get("count", 1),
                }
                for item in fp_nodes_def
            ]
            edges = [
                {"id": f"e-{s}-{t}", "source": s, "target": t, "animated": True}
                for s, t in fp_edges_def
            ]
            return {
                "strategy": "first_person",
                "nodes": nodes,
                "edges": edges,
            }

        container = get_container()

        # Choose the correct graph based on strategy param
        graph_obj = container.standard_graph
        if strategy == "fast":
            graph_obj = container.fast_graph
        elif strategy == "deep":
            graph_obj = container.deep_graph

        compiled_graph = graph_obj.get_graph()

        # 1. Fetch latency averages from Supabase (last 1000 spans)
        latencies = await get_node_latencies(limit=1000)
        latency_map = {item["node"]: item for item in latencies}

        # 2. Extract nodes
        nodes = []
        for key, node in compiled_graph.nodes.items():
            avg_metrics = latency_map.get(key, {"avg_latency_ms": 0.0, "count": 0})
            nodes.append(
                {
                    "id": key,
                    "label": getattr(node, "name", key) or key,
                    "avg_latency_ms": avg_metrics["avg_latency_ms"],
                    "invocation_count": avg_metrics["count"],
                }
            )

        # 3. Extract edges
        edges = []
        for edge in compiled_graph.edges:
            edges.append(
                {
                    "id": f"e-{edge.source}-{edge.target}",
                    "source": edge.source,
                    "target": edge.target,
                    "animated": True,
                }
            )

        return {
            "strategy": strategy,
            "nodes": nodes,
            "edges": edges,
        }
    except Exception as e:
        logger.error(f"Failed to extract RAG flow graph: {e}")
        raise HTTPException(status_code=500, detail="Failed to generate graph. Please try again.")


@admin_router.get("/evaluations")
async def fetch_evaluations(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    return await get_eval_runs()


@admin_router.get("/kpis")
async def fetch_kpis(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None, alias="to"),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Fetch aggregated KPIs for Admin UI. Requires admin authentication."""
    effective_from = from_date or from_
    effective_to = to_date or to
    return await get_kpis(effective_from, effective_to)


@admin_router.get("/models")
async def list_models(
    user: dict = Depends(_require_admin),
) -> list[str]:
    """List available LLM models. Requires admin authentication."""
    return await get_available_models()


@admin_router.get("/timeseries")
async def get_timeseries(
    metric: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None, alias="to"),
    buckets: int = 24,
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get timeseries data for a metric. Requires admin authentication."""
    effective_from = from_date or from_
    effective_to = to_date or to
    return await get_timeseries_data(metric, effective_from, effective_to, buckets)


@admin_router.get("/triggers")
async def list_triggers(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    from_: Optional[str] = Query(None, alias="from"),
    to: Optional[str] = Query(None, alias="to"),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List trigger events. Requires admin authentication."""
    effective_from = from_date or from_
    effective_to = to_date or to
    return await get_trigger_events(effective_from, effective_to)


@admin_router.get("/safety-events")
async def list_safety_events(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List safety events. Requires admin authentication."""
    return await get_safety_events(from_date, to_date)


@admin_router.get("/topic-clusters")
async def list_topic_clusters(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List topic clusters. Requires admin authentication."""
    return await get_topic_clusters()


@admin_router.get("/retrieval-health")
async def get_retrieval_health_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Get retrieval health metrics. Requires admin authentication."""
    return await get_retrieval_health(from_date, to_date)


@admin_router.get("/data-stores")
async def get_data_stores_endpoint(
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Get data quality stats for Qdrant, Neo4j, and LightRAG. Admin only."""

    result: dict[str, Any] = {
        "qdrant": {},
        "neo4j": {},
        "lightrag": {},
    }

    # ── Qdrant ──────────────────────────────────────────────────────────
    try:
        result["qdrant"] = await asyncio.to_thread(container.qdrant.get_stats)
    except Exception as e:
        result["qdrant"]["error"] = "Failed to query Qdrant"
        logger.exception("Failed to query Qdrant: %s", e)

    # ── Neo4j ───────────────────────────────────────────────────────────
    try:
        driver = getattr(container, "memgraph_driver", None) or container.neo4j_driver
        if driver:

            def _query_graph():
                with driver.session(default_access_mode="READ") as session:
                    node_rows = session.run(
                        "MATCH (n) UNWIND labels(n) AS label RETURN label, count(*) AS cnt ORDER BY cnt DESC"
                    ).data()
                    rel_rows = session.run(
                        "MATCH ()-[r]->() RETURN type(r) AS type, count(*) AS cnt ORDER BY cnt DESC"
                    ).data()
                    total = session.run("MATCH (n) RETURN count(n) AS cnt").single()
                    return node_rows, rel_rows, total["cnt"] if total else 0

            node_rows, rel_rows, total_nodes = await asyncio.to_thread(_query_graph)
            graph_data = {
                "nodes_by_label": {},
                "total_nodes": total_nodes,
                "relationships_by_type": {r["type"]: r["cnt"] for r in rel_rows},
                "total_relationships": sum(r["cnt"] for r in rel_rows),
            }
            for r in node_rows:
                label = r["label"]
                graph_data["nodes_by_label"][label] = (
                    graph_data["nodes_by_label"].get(label, 0) + r["cnt"]
                )
            result["memgraph"] = graph_data
            result["neo4j"] = graph_data  # Backward-compatible alias
        else:
            result["memgraph"] = {"error": "Memgraph driver not available"}
            result["neo4j"] = {"error": "Memgraph driver not available"}
    except Exception as e:
        result["memgraph"] = {"error": "Failed to query Memgraph"}
        result["neo4j"] = {"error": "Failed to query Memgraph"}
        logger.exception("Failed to query Memgraph: %s", e)

    # ── LightRAG ────────────────────────────────────────────────────────
    try:
        lr = container.lightrag
        result["lightrag"]["initialized"] = lr._initialized
        if lr._initialized and lr.rag:
            result["lightrag"]["embedding_dim"] = getattr(lr.rag, "embedding_dim", None)
            result["lightrag"]["max_embed_tokens"] = getattr(lr.rag, "max_embed_tokens", None)
            result["lightrag"]["chunk_token_size"] = getattr(lr.rag, "chunk_token_size", None)
            result["lightrag"]["cache_size"] = len(lr._query_cache)
    except Exception as e:
        result["lightrag"]["error"] = "Failed to query LightRAG"
        logger.exception("Failed to query LightRAG: %s", e)

    return result


@admin_router.get("/quality-data")
async def get_quality_data_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Get quality data metrics. Requires admin authentication."""
    return await get_quality_data(from_date, to_date)


@admin_router.get("/eval-runs")
async def list_eval_runs(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List evaluation runs. Requires admin authentication."""
    return await get_eval_runs()


@admin_router.get("/golden-questions")
async def list_golden_questions(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List golden questions. Requires admin authentication."""
    return await get_golden_questions()


class GoldenQuestionUpsert(BaseModel):
    id: Optional[str] = None
    question: str = Field(..., min_length=1)
    expected_answer: Optional[str] = None
    expected_sources: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    active: bool = Field(default=True)


@admin_router.post("/golden-questions")
async def upsert_golden_question(
    body: GoldenQuestionUpsert,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Create or update a golden question. Requires admin authentication + AAL2."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        payload = {
            "question": body.question.strip(),
            "expected_answer": body.expected_answer,
            "expected_sources": body.expected_sources,
            "tags": body.tags,
            "active": body.active,
        }
        clean_id = (body.id or "").strip()
        if clean_id:
            client.table("golden_questions").update(payload).eq("id", clean_id).execute()
            return {"ok": True, "id": clean_id, "message": "Golden question updated"}
        else:
            result = client.table("golden_questions").insert(payload).execute()
            new_id = (getattr(result, "data", None) or [{}])[0].get("id")
            return {"ok": True, "id": new_id, "message": "Golden question created"}
    except Exception as e:
        logger.error(f"Failed to upsert golden question: {e}")
        raise HTTPException(status_code=500, detail="Failed to save golden question")


@admin_router.delete("/golden-questions/{question_id}")
async def delete_golden_question(
    question_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Delete a golden question. Requires admin authentication + AAL2."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        client.table("golden_questions").delete().eq("id", question_id).execute()
        return {"ok": True, "message": "Golden question deleted", "id": question_id}
    except Exception as e:
        logger.error(f"Failed to delete golden question: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete golden question")


@admin_router.get("/ingestion-runs")
async def list_ingestion_runs(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List ingestion runs. Requires admin authentication."""
    return await get_ingestion_runs()


@admin_router.get("/ingest-jobs")
async def list_ingest_jobs_endpoint(
    limit: int = Query(100, ge=1, le=500),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List durable Celery ingest jobs from public.ingest_jobs."""
    helper = getattr(telemetry_db, "list_ingest_jobs", None)
    if callable(helper):
        return await helper(limit=limit)
    client = telemetry_db._get_client()
    if not client:
        return []
    try:
        resp = (
            client.table("ingest_jobs")
            .select("*")
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return [r for r in (resp.data or []) if isinstance(r, dict)]
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        logger.warning("Failed to fetch ingest_jobs: %s", exc)
        return []


@admin_router.get("/alert-rules")
async def list_alert_rules(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List alert rules. Requires admin authentication."""
    return await get_alert_rules()


class AlertRuleUpsert(BaseModel):
    id: Optional[str] = None
    name: str = Field(..., min_length=1)
    metric: str = Field(..., min_length=1)
    comparator: str = Field(..., pattern=r"^(>|>=|<|<=)$")
    threshold: float
    window_minutes: int = Field(default=15, ge=1)
    channel: str = Field(default="email")
    target: str = Field(default="")
    active: bool = Field(default=True)


@admin_router.post("/alert-rules")
async def upsert_alert_rule(
    body: AlertRuleUpsert,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Create or update an alert rule. Requires admin authentication + AAL2."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        payload = {
            "name": body.name.strip(),
            "metric": body.metric,
            "comparator": body.comparator,
            "threshold": body.threshold,
            "window_minutes": body.window_minutes,
            "channel": body.channel,
            "target": body.target,
            "active": body.active,
        }
        clean_id = (body.id or "").strip()
        if clean_id:
            client.table("alert_rules").update(cast(Any, payload)).eq("id", clean_id).execute()
            return {"ok": True, "id": clean_id, "message": "Alert rule updated"}
        else:
            result = client.table("alert_rules").insert(cast(Any, payload)).execute()
            new_id = (getattr(result, "data", None) or [{}])[0].get("id")
            return {"ok": True, "id": new_id, "message": "Alert rule created"}
    except Exception as e:
        logger.error(f"Failed to upsert alert rule: {e}")
        raise HTTPException(status_code=500, detail="Failed to save alert rule")


@admin_router.delete("/alert-rules/{rule_id}")
async def delete_alert_rule(
    rule_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Delete an alert rule. Requires admin authentication + AAL2."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        client.table("alert_rules").delete().eq("id", rule_id).execute()
        return {"ok": True, "message": "Alert rule deleted", "id": rule_id}
    except Exception as e:
        logger.error(f"Failed to delete alert rule: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete alert rule")


@admin_router.get("/alert-events")
async def list_alert_events(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List alert events. Requires admin authentication."""
    return await get_alert_events()


@admin_router.get("/annotations")
async def list_annotations(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List annotations. Requires admin authentication."""
    return await get_annotations()


class AnnotationCreate(BaseModel):
    response_id: Optional[str] = None
    query_id: Optional[str] = None
    label: str = Field(..., pattern=r"^(good|bad|needs_review)$")
    notes: str = Field(default="", max_length=4000)
    promoted_to_golden: bool = False


@admin_router.post("/annotations")
async def create_annotation(
    body: AnnotationCreate,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Persist an admin annotation on a response/trace to public.annotations."""
    helper = getattr(telemetry_db, "add_trace_annotation", None)
    if callable(helper):
        created = await helper(
            response_id=body.response_id,
            query_id=body.query_id,
            reviewer_id=user.get("id"),
            label=body.label,
            notes=body.notes,
            promoted_to_golden=body.promoted_to_golden,
        )
        return {"ok": True, "annotation": created}

    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")

    resolved_response_id = (body.response_id or "").strip() or None
    if not resolved_response_id and body.query_id:
        try:
            resp_rows = (
                client.table("chat_responses")
                .select("id")
                .eq("query_id", body.query_id.strip())
                .limit(1)
                .execute()
                .data
                or []
            )
            if resp_rows and isinstance(resp_rows[0], dict):
                resolved_response_id = resp_rows[0].get("id")
        except (RuntimeError, ValueError, TypeError, OSError) as exc:
            logger.warning(
                "Failed to resolve response_id for query %s: %s",
                sanitize_log_input(body.query_id),
                sanitize_log_input(exc),
            )

    payload: dict[str, Any] = {
        "response_id": resolved_response_id,
        "reviewer_id": user.get("id"),
        "label": body.label,
        "notes": body.notes.strip(),
        "promoted_to_golden": body.promoted_to_golden,
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    try:
        res = client.table("annotations").insert(payload).execute()
        rows = getattr(res, "data", None) or [payload]
        return {"ok": True, "annotation": rows[0]}
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        logger.error("Failed to save annotation: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to save annotation") from exc


@admin_router.get("/admins")
async def list_admins(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List admin users. Requires admin authentication."""
    return await get_admins()


class PromoteAdminRequest(BaseModel):
    email: str = Field(..., min_length=1)


def _find_supabase_user_id_by_email(client: Any, target_email: str) -> Optional[str]:
    """Resolve a user UUID by email via Supabase Auth Admin API without querying public.auth_users."""
    normalized = target_email.strip().lower()
    auth_admin = getattr(getattr(client, "auth", None), "admin", None)
    if auth_admin is None:
        return None
    list_users = getattr(auth_admin, "list_users", None)
    if not callable(list_users):
        return None

    page = 1
    per_page = 100
    while page <= 20:
        try:
            resp = list_users(page=page, per_page=per_page)
        except TypeError:
            resp = list_users()
            page = 21  # single-shot mock or unpaginated client
        users = resp if isinstance(resp, list) else getattr(resp, "users", None)
        if not users and isinstance(resp, dict):
            users = resp.get("users")
        if not isinstance(users, list) or not users:
            break
        for u in users:
            email_val = u.get("email") if isinstance(u, dict) else getattr(u, "email", None)
            uid_val = u.get("id") if isinstance(u, dict) else getattr(u, "id", None)
            if isinstance(email_val, str) and email_val.strip().lower() == normalized and uid_val:
                return str(uid_val)
        if len(users) < per_page:
            break
        page += 1
    return None


@admin_router.post("/admins/promote")
async def promote_admin(
    body: PromoteAdminRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Promote a user to admin by email. Requires admin authentication + AAL2."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        target_user_id = _find_supabase_user_id_by_email(client, body.email)
        if not target_user_id:
            raise HTTPException(status_code=404, detail="User not found")

        existing = (
            client.table("user_roles")
            .select("id")
            .eq("user_id", target_user_id)
            .eq("role", "admin")
            .limit(1)
            .execute()
        )
        if getattr(existing, "data", None):
            return {"ok": True, "message": "User is already an admin", "user_id": target_user_id}

        client.table("user_roles").insert({"user_id": target_user_id, "role": "admin"}).execute()
        return {"ok": True, "message": "User promoted to admin", "user_id": target_user_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to promote admin: {e}")
        raise HTTPException(status_code=500, detail="Failed to promote admin")


class DemoteAdminRequest(BaseModel):
    user_id: str = Field(..., min_length=1)


@admin_router.post("/admins/demote")
async def demote_admin(
    body: DemoteAdminRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Revoke admin role from a user. Requires admin authentication + AAL2."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        result = (
            client.table("user_roles")
            .delete()
            .eq("user_id", body.user_id)
            .eq("role", "admin")
            .execute()
        )
        return {
            "ok": True,
            "message": "Admin role revoked",
            "user_id": body.user_id,
            "deleted": bool(getattr(result, "data", None)),
        }
    except Exception as e:
        logger.error(f"Failed to demote admin: {e}")
        raise HTTPException(status_code=500, detail="Failed to demote admin")


@admin_router.get("/model-pricing")
async def list_model_pricing(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List model pricing. Requires admin authentication."""
    return await get_model_pricing()


@admin_router.get("/top-failures")
async def get_top_failures_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: int = Query(8, ge=1, le=100),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get top failures by faithfulness. Requires admin authentication."""
    return await get_top_failures(from_date, to_date, limit)


@admin_router.get("/ragas-heatmap")
async def get_ragas_heatmap_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    buckets: int = Query(8, ge=1, le=100),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get RAGAS heatmap data. Requires admin authentication."""
    return await get_ragas_heatmap(from_date, to_date, buckets)


@admin_router.get("/trigger-trend")
async def get_trigger_trend_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    buckets: int = Query(14, ge=1, le=100),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get trigger trend data. Requires admin authentication."""
    return await get_trigger_trend(from_date, to_date, buckets)


@admin_router.get("/similarity-trend")
async def get_similarity_trend_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    buckets: int = Query(14, ge=1, le=100),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get similarity trend data. Requires admin authentication."""
    return await get_similarity_trend(from_date, to_date, buckets)


@admin_router.get("/dead-docs")
async def get_dead_docs_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get dead documents. Requires admin authentication."""
    return await get_dead_docs(from_date, to_date)


@admin_router.get("/empty-retrievals")
async def get_empty_retrievals_endpoint(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: int = Query(20, ge=1, le=100),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get empty retrievals. Requires admin authentication."""
    return await get_empty_retrievals(from_date, to_date, limit)


@admin_router.get("/ingestion-health")
async def get_ingestion_health_endpoint(
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Get ingestion health status. Requires admin authentication."""
    return await get_ingestion_health()


@admin_router.get("/prompt-metrics")
async def get_prompt_metrics_by_version_endpoint(
    user: dict = Depends(_require_admin),
) -> Any:
    """Get prompt metrics by version. Requires admin authentication."""
    return await get_prompt_metrics_by_version()


@admin_router.post("/prompts/{prompt_id}/activate")
async def activate_prompt_version(
    prompt_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Activate a single prompt version and deactivate all others with the same name.

    Requires admin authentication + AAL2.
    """
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    try:
        # Deactivate every version in the same prompt family as the target.
        target_rows = (
            client.table("prompt_versions")
            .select("name")
            .eq("id", prompt_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if not target_rows:
            raise HTTPException(status_code=404, detail="Prompt version not found")
        first_row = target_rows[0]
        prompt_name = first_row["name"] if isinstance(first_row, dict) else ""
        client.table("prompt_versions").update({"active": False}).eq("name", prompt_name).execute()
        client.table("prompt_versions").update({"active": True}).eq("id", prompt_id).execute()
        return {"ok": True, "message": "Prompt version activated", "id": prompt_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to activate prompt version: {e}")
        raise HTTPException(status_code=500, detail="Failed to activate prompt version")


@admin_router.get("/live-feed")
async def poll_live_feed_endpoint(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Poll live feed. Requires admin authentication."""
    try:
        return await get_live_feed()
    except TelemetryBackendError as e:
        raise HTTPException(status_code=503, detail="Telemetry storage unavailable") from e


class AskRequest(BaseModel):
    question: str
    kpi_context: str = ""


@admin_router.post("/ask")
async def ask_admin_question(
    req: AskRequest,
    user: dict = Depends(_require_admin),
):

    container = get_container()
    llm_service = getattr(container, "llm", None) or container.ollama

    # Fetch rich context dynamically to support complex queries.
    # Note: get_kpis/get_node_latencies are already imported at module top.
    # get_cost_tracker is intentionally lazy-loaded to avoid circular imports.
    from services.cost_tracker import get_cost_tracker

    dynamic_context = []

    try:
        now_dt = datetime.now(UTC)
        from_date = (now_dt - timedelta(days=30)).isoformat()
        to_date = now_dt.isoformat()

        kpis_30d = await get_kpis(from_date=from_date, to_date=to_date)
        node_latencies = await get_node_latencies(limit=100)

        tracker = get_cost_tracker()
        cost_report = tracker.get_usage_report(days=30)

        dynamic_context.append("--- Detailed Telemetry & Analytics (Last 30 Days) ---")
        dynamic_context.append("Overall KPIs:")
        for k, v in (kpis_30d or {}).items():
            dynamic_context.append(f"  {k}: {v}")

        dynamic_context.append("\nCost & Token Metrics:")
        dynamic_context.append(f"  Total Cost USD: ${cost_report.total_cost_usd:.6f}")
        dynamic_context.append(
            f"  Total Tokens: {cost_report.total_tokens} (Prompt/In: {cost_report.total_tokens_in}, Completion/Out: {cost_report.total_tokens_out})"
        )
        dynamic_context.append(f"  Unique Users: {cost_report.unique_users}")
        dynamic_context.append(f"  Unique Sessions: {cost_report.unique_sessions}")

        if cost_report.by_model:
            dynamic_context.append("  Usage by Model:")
            for m, details in cost_report.by_model.items():
                dynamic_context.append(f"    - {m}: {details}")

        if cost_report.by_provider:
            dynamic_context.append("  Usage by Provider:")
            for prov, details in cost_report.by_provider.items():
                dynamic_context.append(f"    - {prov}: {details}")

        if node_latencies:
            dynamic_context.append("\nAverage Node/Span Latencies:")
            for nl in node_latencies:
                dynamic_context.append(
                    f"  - {nl.get('name')}: {nl.get('avg_duration_ms', 0):.2f}ms (count: {nl.get('count', 0)})"
                )

    except Exception as ctx_err:
        logger.error(f"Failed to fetch dynamic telemetry context for ask_admin_question: {ctx_err}")

    dynamic_context_str = "\n".join(dynamic_context)

    system_prompt = (
        "You are an AI analytics assistant for the AskMukthiGuru admin dashboard. "
        "Answer questions about platform metrics, query volume, latency, costs, models, "
        "hallucination rates, serene mind triggers, and provider details. "
        "Analyze the provided metrics, including model breakdown and step latencies, to answer complex queries. "
        "Be professional, accurate, and concise (2-4 sentences). If the data is unavailable, state so."
    )

    context_block = ""
    if req.kpi_context:
        context_block += f"Current UI Metrics Context:\n{req.kpi_context}\n\n"
    if dynamic_context_str:
        context_block += f"Dynamic DB Telemetry Context:\n{dynamic_context_str}\n\n"

    user_message = f"{context_block}Question: {req.question}"

    try:
        answer = await llm_service.generate(
            system_prompt=system_prompt,
            user_prompt=user_message,
            max_tokens=300,
            temperature=0.3,
        )
        if not answer or not answer.strip():
            logger.warning(
                "LLM returned empty or whitespace response for admin ask. Using fallback response."
            )
            answer = "The Guru is unable to answer this question. Please try again."
        return {"response": answer.strip()}
    except Exception as e:
        logger.error(f"Error in ask_admin_question: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Admin assistant request failed. Please try again."
        )


# ── Unit 23: Cost Attribution Endpoints ──────────────────────────────


async def _openrouter_budget_snapshot() -> dict[str, Any]:
    """Read live OpenRouter daily/monthly Redis spend ledger and compute remaining budget."""
    spent_day, spent_month = await read_spend_ledger(settings)
    guard_enabled = bool(getattr(settings, "openrouter_budget_guard_enabled", False))
    daily_cap = float(getattr(settings, "openrouter_daily_budget_usd", 0.0) or 0.0)
    monthly_cap = float(getattr(settings, "openrouter_monthly_budget_usd", 0.0) or 0.0)
    daily_rem = (
        round(max(0.0, daily_cap - spent_day), 6)
        if (guard_enabled and spent_day is not None and daily_cap > 0)
        else None
    )
    monthly_rem = (
        round(max(0.0, monthly_cap - spent_month), 6)
        if (guard_enabled and spent_month is not None and monthly_cap > 0)
        else None
    )
    budget_remaining: float | None
    if daily_rem is not None and monthly_rem is not None:
        budget_remaining = min(daily_rem, monthly_rem)
    else:
        budget_remaining = monthly_rem if monthly_rem is not None else daily_rem
    return {
        "openrouter_budget_guard_enabled": guard_enabled,
        "daily_budget_usd": daily_cap if guard_enabled else None,
        "monthly_budget_usd": monthly_cap if guard_enabled else None,
        "daily_spent_usd": spent_day,
        "monthly_spent_usd": spent_month,
        "daily_remaining_usd": daily_rem,
        "monthly_remaining_usd": monthly_rem,
        "budget_remaining_usd": budget_remaining,
    }


@admin_router.get("/cost/usage")
async def get_cost_usage(
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    days: int = Query(30, ge=1, le=365),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Get token usage and cost report. Admin only."""
    from services.cost_tracker import get_cost_tracker

    tracker = get_cost_tracker()
    report = tracker.get_usage_report(tenant_id=tenant_id, user_id=user_id, days=days)
    budget = await _openrouter_budget_snapshot()
    return {
        "tenant_id": report.tenant_id,
        "period_days": report.period_days,
        "total_tokens_in": report.total_tokens_in,
        "total_tokens_out": report.total_tokens_out,
        "total_tokens": report.total_tokens,
        "total_cost_usd": report.total_cost_usd,
        "unique_users": report.unique_users,
        "unique_sessions": report.unique_sessions,
        "by_model": report.by_model,
        "by_provider": report.by_provider,
        **budget,
    }


@admin_router.get("/cost/daily/{tenant_id}")
async def get_daily_cost(
    tenant_id: str,
    days: int = Query(7, ge=1, le=90),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Get day-by-day cost breakdown for a tenant. Admin only."""
    from services.cost_tracker import get_cost_tracker

    return get_cost_tracker().get_daily_usage(tenant_id, days=days)


# ── Unit 22: Prompt Versioning Endpoints ─────────────────────────────


@admin_router.get("/prompt-store/names")
async def list_prompt_names(
    user: dict = Depends(_require_admin),
) -> list[str]:
    """List all prompt names in the prompt store. Admin only."""
    from services.prompt_store import get_prompt_store

    return get_prompt_store().list_prompt_names()


@admin_router.get("/prompt-store/{name}/versions")
async def list_prompt_versions(
    name: str,
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List all versions of a prompt. Admin only."""
    from services.prompt_store import get_prompt_store

    store = get_prompt_store()
    versions = store.list_versions(name)
    return [
        {
            "id": v.id,
            "name": v.name,
            "version": v.version,
            "description": v.description,
            "author": v.author,
            "created_at": v.created_iso,
            "is_active": v.is_active,
            "content_length": len(v.content),
        }
        for v in versions
    ]


@admin_router.post("/prompt-store/{name}/rollback/{version}")
async def rollback_prompt(
    name: str,
    version: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Rollback a prompt to a specific version. Admin only."""
    from services.prompt_store import get_prompt_store

    result = get_prompt_store().rollback(name, version)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Version {version} of {name} not found")
    return {"status": "rolled_back", "name": name, "version": version}


# ── Unit 16: A/B Testing Endpoints ───────────────────────────────────


@admin_router.get("/ab-tests")
async def list_ab_experiments(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List all registered A/B experiments. Admin only."""
    from services.ab_testing import get_ab_router

    return get_ab_router().list_experiments()


@admin_router.get("/ab-tests/{experiment}/assign")
async def preview_ab_assignment(
    experiment: str,
    user_id: str = Query(..., description="User UUID to preview assignment for"),
    caller: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Preview A/B variant assignment for a user. Admin only."""
    from services.ab_testing import get_ab_router

    result = get_ab_router().assign(user_id, experiment)
    return {
        "experiment": result.experiment_name,
        "user_id": result.user_id,
        "variant": result.variant,
        "is_control": result.is_control,
        "assignment_hash": result.assignment_hash,
    }


@admin_router.get("/queue")
async def list_queue_jobs(
    limit: int = Query(100, ge=1, le=500),
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
):
    """List all active/queued jobs for admin queue monitor."""
    if not container.job_queue:
        return {"jobs": [], "queue_enabled": False}
    jobs = await container.job_queue.list_jobs(limit=limit)
    return {"jobs": jobs, "queue_enabled": True, "total": len(jobs)}


# ---- OKF management (Phase 5) ----
def _load_approved_okf_review_titles() -> dict[str, dict[str, Any]]:
    """Map OKF entry title -> {"by", "at"} for entries a human approved via the
    review queue. ``approve_okf_entry`` writes the frontmatter ``title`` verbatim
    from ``entry_json["title"]`` (only the filename gets slugified), so matching
    on that exact string ties a live markdown entry back to its approval row.

    Degrades to an empty map (never raises) when Supabase is unavailable or the
    query fails — verification provenance is best-effort, not load-bearing.
    """
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        return {}
    try:
        res = (
            client.table("okf_review_queue")
            .select("entry_json,reviewed_by,reviewed_at")
            .eq("status", "approved")
            .execute()
        )
    except Exception as e:
        logger.warning("Failed to load approved OKF review rows: %s", e)
        return {}

    verified: dict[str, dict[str, Any]] = {}
    for row in res.data or []:
        if not isinstance(row, dict):
            continue
        raw_entry = row.get("entry_json")
        entry = raw_entry if isinstance(raw_entry, dict) else {}
        title = str(entry.get("title", "")).strip()
        if not title:
            continue
        reviewed_by = row.get("reviewed_by")
        verified[title] = {
            "by": f"human:{reviewed_by}" if reviewed_by else "human",
            "at": row.get("reviewed_at"),
        }
    return verified


_OKF_LIFECYCLE_STATES = frozenset(
    {"draft", "extracted", "reviewed", "approved", "compiled", "published", "revoked"}
)


def _load_compiled_okf_titles(okf_dir: Path) -> set[str]:
    """Return normalized titles currently present in ``okf_dir / 'compiled.json'``."""
    import json

    compiled_path = okf_dir / "compiled.json"
    if not compiled_path.is_file():
        return set()
    try:
        raw = json.loads(compiled_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return set()
    entries = raw.get("entries") if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    if not isinstance(entries, list):
        return set()
    return {
        str(item.get("title") or "").strip()
        for item in entries
        if isinstance(item, dict) and str(item.get("title") or "").strip()
    }


def _resolve_okf_lifecycle_state(
    meta: dict[str, Any],
    *,
    is_verified: bool,
    is_compiled: bool,
    queue_status: Optional[str] = None,
) -> str:
    """Resolve canonical OKF lifecycle_state from metadata, review status, and compile index."""
    explicit = str(meta.get("lifecycle_state") or "").strip().lower()
    raw_status = str(meta.get("status") or "").strip().lower()
    if (
        queue_status == "revoked"
        or explicit == "revoked"
        or raw_status == "revoked"
        or meta.get("revoked_by")
    ):
        return "revoked"
    if queue_status == "rejected":
        return "reviewed"
    if queue_status == "pending":
        if explicit in {"draft", "extracted", "reviewed"}:
            return explicit
        if meta.get("generated") or meta.get("extracted_at"):
            return "extracted"
        return "draft"
    if is_compiled and is_verified and (explicit == "published" or bool(meta.get("published_at"))):
        return "published"
    if is_compiled:
        return "compiled"
    if is_verified:
        return "approved"
    if explicit in _OKF_LIFECYCLE_STATES:
        return explicit
    if meta.get("generated") or meta.get("extracted_at"):
        return "extracted"
    return "draft"


@admin_router.get("/okf")
async def list_okf_entries(
    type_filter: Optional[str] = Query(None),
    lifecycle_state: Optional[str] = Query(None),
    user: dict = Depends(_require_admin),
):
    """List OKF knowledge entries (optionally filtered by type/lifecycle_state). Admin only."""
    from services.memory.okf_store import OKFStore

    store = OKFStore()
    entries = store.by_type(type_filter) if type_filter else store.list_entries()
    verified_by_title = _load_approved_okf_review_titles()
    compiled_titles = _load_compiled_okf_titles(store.dir)
    requested_state = (
        lifecycle_state.strip().lower()
        if isinstance(lifecycle_state, str) and lifecycle_state.strip()
        else None
    )

    items: list[dict[str, Any]] = []
    for e in entries:
        title_key = e.title.strip()
        verified = verified_by_title.get(title_key)
        is_verified = bool(verified or e.verified)
        state = _resolve_okf_lifecycle_state(
            e.meta,
            is_verified=is_verified,
            is_compiled=title_key in compiled_titles,
        )
        if requested_state and state != requested_state:
            continue
        items.append(
            {
                "review_id": e.path.name,
                "title": e.title,
                "type": e.type,
                "source": e.source,
                "tags": e.tags,
                "body_preview": e.body[:200],
                "verified": verified,
                "lifecycle_state": state,
            }
        )
    return {
        "entries": items,
        "total": len(items),
    }


@admin_router.post("/okf/compile")
async def compile_okf_index(
    sync: bool = Query(False),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Rebuild the OKF compiled index. Admin only."""
    from services.memory import compiler

    eager = bool(getattr(celery_app.conf, "task_always_eager", False))
    if not sync and not eager:
        try:
            from kombu.exceptions import KombuError

            from tasks.okf_compile_tasks import compile_okf_index as celery_compile

            task = celery_compile.delay()
            return {
                "ok": True,
                "task_id": task.id,
                "status": "queued",
                "mode": "celery",
            }
        except (OSError, RuntimeError, ValueError, TypeError, ImportError, KombuError) as exc:
            logger.warning("Celery compile dispatch unavailable, falling back to sync: %s", exc)

    path = await asyncio.to_thread(compiler.compile_okf)
    return {"ok": True, "task_id": None, "status": "ok", "mode": "sync", "path": str(path)}


class OkfExtractRequest(BaseModel):
    topic: Optional[str] = None
    video_id: Optional[str] = None
    limit: int = Field(default=20, ge=1, le=100)
    mode: str = Field(
        default="direct", description="'direct' (run inline) or 'celery' (queue async)"
    )


@admin_router.post("/okf/extract")
async def extract_okf_entries(
    body: OkfExtractRequest,
    user: dict = Depends(_require_admin),
):
    """Extract OKF entries from Qdrant/Neo4j/LightRAG via LLM synthesis. Admin only."""

    if body.mode == "celery":
        from tasks.okf_extract_tasks import extract_okf_entries as celery_extract

        task = celery_extract.delay(
            target_topic=body.topic,
            target_video_id=body.video_id,
            limit=body.limit,
            auto_approve=False,
        )
        return {"status": "queued", "task_id": task.id, "mode": "celery"}

    # Direct mode — run inline (may take 30-120s for LLM calls)
    from scripts.extract_okf_from_stores import extract_okf

    paths = await extract_okf(
        target_topic=body.topic,
        target_video_id=body.video_id,
        limit=body.limit,
        auto_approve=False,
    )
    return {
        "status": "ok",
        "entries_written": len(paths),
        "paths": [str(p) for p in paths],
        "mode": "staging",
    }


class OntologyReviewRequest(BaseModel):
    reviewer_notes: Optional[str] = Field(default=None, max_length=4000)


def _ontology_driver_or_503():
    container = get_container()
    driver = getattr(container, "neo4j_driver", None)
    if driver is None:
        raise HTTPException(status_code=503, detail="Ontology graph service unavailable")
    return driver


@admin_router.get("/ontology/review")
async def list_ontology_review_queue(
    status: str = Query("pending", pattern="^(pending|approved|rejected|all)$"),
    limit: int = Query(100, ge=1, le=500),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List ontology relationships by review status; legacy edges stay pending."""
    driver = _ontology_driver_or_503()

    def _read() -> list[dict[str, Any]]:
        with driver.session() as session:
            clauses = ["coalesce(r.review_status, 'pending') = $status"]
            params: dict[str, Any] = {"status": status, "limit": limit}
            if status == "all":
                clauses = ["true"]
            query = f"""
                MATCH (s:base)-[r]->(o:base)
                WHERE {" AND ".join(clauses)}
                RETURN elementId(r) AS relationship_id,
                       s.entity_id AS subject_id,
                       s.name AS subject,
                       type(r) AS relation,
                       o.entity_id AS object_id,
                       o.name AS object,
                       r.confidence AS confidence,
                       coalesce(r.review_status, 'pending') AS review_status,
                       coalesce(r.reviewed, false) AS reviewed,
                       r.evidence AS evidence,
                       r.source_doc_id AS source_doc_id,
                       r.source_chunk_id AS source_chunk_id,
                       r.reviewed_at AS reviewed_at,
                       r.reviewed_by AS reviewed_by,
                       r.reviewer_notes AS reviewer_notes
                ORDER BY r.extracted_at DESC
                LIMIT $limit
            """
            return [dict(record) for record in session.run(query, **params)]

    return await asyncio.to_thread(_read)


async def _set_ontology_review_status(
    relationship_id: str,
    *,
    status: str,
    user: dict,
    reviewer_notes: Optional[str],
) -> dict[str, Any]:
    driver = _ontology_driver_or_503()
    reviewed = status == "approved"

    def _write() -> dict[str, Any] | None:
        with driver.session() as session:
            record = session.run(
                """
                MATCH ()-[r]->()
                WHERE elementId(r) = $relationship_id
                SET r.reviewed = $reviewed,
                    r.review_status = $status,
                    r.reviewed_at = $reviewed_at,
                    r.reviewed_by = $reviewed_by,
                    r.reviewer_notes = $reviewer_notes
                RETURN elementId(r) AS relationship_id,
                       r.review_status AS review_status,
                       r.reviewed AS reviewed,
                       r.reviewed_at AS reviewed_at,
                       r.reviewed_by AS reviewed_by
                """,
                relationship_id=relationship_id,
                reviewed=reviewed,
                status=status,
                reviewed_at=datetime.now(UTC).isoformat(),
                reviewed_by=str(user.get("id") or ""),
                reviewer_notes=reviewer_notes,
            ).single()
            return dict(record) if record else None

    result = await asyncio.to_thread(_write)
    if result is None:
        raise HTTPException(status_code=404, detail="Ontology relationship not found")
    return result


@admin_router.post("/ontology/review/{relationship_id}/approve")
async def approve_ontology_relationship(
    relationship_id: str,
    body: OntologyReviewRequest = Body(default=OntologyReviewRequest()),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Make one staged ontology relationship traversable after human review."""
    return await _set_ontology_review_status(
        relationship_id,
        status="approved",
        user=user,
        reviewer_notes=body.reviewer_notes,
    )


@admin_router.post("/ontology/review/{relationship_id}/reject")
async def reject_ontology_relationship(
    relationship_id: str,
    body: OntologyReviewRequest = Body(default=OntologyReviewRequest()),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Keep one rejected ontology relationship permanently out of retrieval."""
    return await _set_ontology_review_status(
        relationship_id,
        status="rejected",
        user=user,
        reviewer_notes=body.reviewer_notes,
    )


@admin_router.get("/ontology/communities")
async def list_ontology_communities(
    status: str = Query("all", pattern="^(pending|approved|rejected|all)$"),
    limit: int = Query(100, ge=1, le=500),
    tenant_id: Optional[str] = Query(None),
    corpus_id: Optional[str] = Query(None),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """List :Community summaries so an operator can find pending community_ids to review.

    Fail-soft: an unavailable ontology graph returns an empty list plus
    ``degraded=True`` rather than a 500.
    """
    from services.memgraph_community_service import MemgraphCommunityService

    try:
        driver = _ontology_driver_or_503()
    except HTTPException:
        return {"communities": [], "degraded": True, "reason": "ontology_graph_unavailable"}

    svc = MemgraphCommunityService(driver)
    try:
        communities = await asyncio.to_thread(
            svc.list_communities,
            limit=limit,
            review_status=None if status == "all" else status,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
        )
    except Exception as exc:
        logger.warning("Failed to list ontology communities: %s", exc)
        return {"communities": [], "degraded": True, "reason": "ontology_graph_unavailable"}
    return {"communities": communities, "degraded": False}


async def _set_community_review_status_endpoint(
    community_id: int,
    *,
    status: str,
    tenant_id: Optional[str],
    corpus_id: Optional[str],
    user: dict,
    reviewer_notes: Optional[str],
) -> dict[str, Any]:
    from services.memgraph_community_service import MemgraphCommunityService

    driver = _ontology_driver_or_503()
    svc = MemgraphCommunityService(driver)
    result = await asyncio.to_thread(
        svc.set_community_review_status,
        community_id,
        status=status,
        reviewer_id=str(user.get("id") or ""),
        tenant_id=tenant_id,
        corpus_id=corpus_id,
        reviewer_notes=reviewer_notes,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Ontology community not found")
    return result


@admin_router.post("/ontology/communities/{community_id}/approve")
async def approve_ontology_community(
    community_id: int,
    tenant_id: Optional[str] = Query(None),
    corpus_id: Optional[str] = Query(None),
    body: OntologyReviewRequest = Body(default=OntologyReviewRequest()),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Approve a pending :Community summary after human review (Admin only)."""
    return await _set_community_review_status_endpoint(
        community_id,
        status="approved",
        tenant_id=tenant_id,
        corpus_id=corpus_id,
        user=user,
        reviewer_notes=body.reviewer_notes,
    )


@admin_router.post("/ontology/communities/{community_id}/reject")
async def reject_ontology_community(
    community_id: int,
    tenant_id: Optional[str] = Query(None),
    corpus_id: Optional[str] = Query(None),
    body: OntologyReviewRequest = Body(default=OntologyReviewRequest()),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Reject and withdraw a synthetic :Community summary from retrieval (Admin only)."""
    return await _set_community_review_status_endpoint(
        community_id,
        status="rejected",
        tenant_id=tenant_id,
        corpus_id=corpus_id,
        user=user,
        reviewer_notes=body.reviewer_notes,
    )


class AppSettingsUpdate(BaseModel):
    web_search_allowed_domains: Optional[list[str]] = None
    telemetry_retention_days: Optional[int] = Field(default=None, ge=7, le=365)
    redact_pii: Optional[bool] = None


@admin_router.get("/settings")
async def get_admin_settings(
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Fetch global application settings (Admin only)."""

    from app.telemetry_db import _get_client

    defaults: dict[str, Any] = {
        "web_search_allowed_domains": settings.web_search_allowed_domains_list,
        "telemetry_retention_days": 90,
        "redact_pii": True,
    }
    client = _get_client()
    if not client:
        return defaults

    try:
        res = client.table("app_settings").select("*").eq("key", "global").execute()
        if res.data and len(res.data) > 0 and isinstance(res.data[0], dict):
            raw_val = res.data[0].get("value")
            val = raw_val if isinstance(raw_val, dict) else {}
            return {
                "web_search_allowed_domains": val.get(
                    "web_search_allowed_domains", defaults["web_search_allowed_domains"]
                ),
                "telemetry_retention_days": val.get(
                    "telemetry_retention_days", defaults["telemetry_retention_days"]
                ),
                "redact_pii": val.get("redact_pii", defaults["redact_pii"]),
            }
    except Exception as e:
        logger.error(f"Failed to fetch app settings from DB: {e}")

    return defaults


@admin_router.post("/settings")
async def update_admin_settings(
    payload: AppSettingsUpdate,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Update global application settings (Admin only)."""

    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")

    try:
        existing_val: dict[str, Any] = {
            "web_search_allowed_domains": settings.web_search_allowed_domains_list,
            "telemetry_retention_days": 90,
            "redact_pii": True,
        }
        try:
            existing_res = client.table("app_settings").select("*").eq("key", "global").execute()
            if existing_res.data and isinstance(existing_res.data[0], dict):
                stored = existing_res.data[0].get("value")
                if isinstance(stored, dict):
                    existing_val.update(stored)
        except (RuntimeError, ValueError, TypeError, OSError):
            pass

        if payload.web_search_allowed_domains is not None:
            new_domains = [
                d.strip().lower() for d in payload.web_search_allowed_domains if d.strip()
            ]
            existing_val["web_search_allowed_domains"] = new_domains
        else:
            new_domains = existing_val["web_search_allowed_domains"]

        if payload.telemetry_retention_days is not None:
            existing_val["telemetry_retention_days"] = payload.telemetry_retention_days
        if payload.redact_pii is not None:
            existing_val["redact_pii"] = payload.redact_pii

        data = {
            "key": "global",
            "value": existing_val,
            "updated_at": "now()",
        }
        client.table("app_settings").upsert(cast(Any, data)).execute()

        # Dynamic hot-reload in memory
        if payload.web_search_allowed_domains is not None:
            container = get_container()
            settings.web_search_allowed_domains = ",".join(new_domains)
            if getattr(container, "web_search", None):
                container.web_search.allowed_domains = new_domains
                logger.info(
                    "WebSearchService allowed domains dynamically updated in memory: %s",
                    sanitize_log_input(str(new_domains)),
                )

        return {
            "status": "success",
            "web_search_allowed_domains": existing_val["web_search_allowed_domains"],
            "telemetry_retention_days": existing_val["telemetry_retention_days"],
            "redact_pii": existing_val["redact_pii"],
        }
    except Exception as e:
        logger.error(f"Failed to update app settings in DB: {e}")
        raise HTTPException(status_code=500, detail="Failed to update settings. Please try again.")


class OkfReviewItem(BaseModel):
    entry_json: dict[str, Any]
    source_video_id: Optional[str] = None
    source_video_title: Optional[str] = None
    guru_slug: Optional[str] = "default"
    reviewer_notes: Optional[str] = None


def is_valid_admin_markdown_id(clean_id: str) -> bool:
    """Linear O(N) validator replacing regex (fixes CodeQL #1965 polynomial ReDoS)."""
    if not clean_id or len(clean_id) > 255 or not clean_id.endswith(".md"):
        return False
    stem = clean_id[:-3]
    if not stem:
        return False
    i = 0
    n = len(stem)
    in_seg = False
    while i < n:
        ch = stem[i]
        if ch.isalnum() or ch in ("_", "-"):
            in_seg = True
        elif ch in (".", " "):
            if not in_seg:
                return False
            in_seg = False
        else:
            return False
        i += 1
    return in_seg


def _safe_staging_filename(review_id: str) -> str:
    """Reject anything that isn't a bare ``<slug>.md`` filename (no path
    separators, no traversal) before it touches the filesystem."""
    import os

    if not review_id or "/" in review_id or "\\" in review_id:
        raise HTTPException(status_code=400, detail="Invalid review id")
    clean_id = os.path.basename(review_id)
    if not is_valid_admin_markdown_id(clean_id):
        raise HTTPException(status_code=400, detail="Invalid review id")
    return clean_id


def _record_okf_review_audit(
    *,
    filename: str,
    meta: dict[str, Any],
    body: str,
    status: str,
    user: dict[str, Any],
    reviewer_notes: Optional[str] = None,
) -> None:
    """Persist an audit row into public.okf_review_queue so /api/admin/okf verified status is real."""
    from services.memory.okf_store import _video_id_from_source

    client = telemetry_db._get_client()
    if not client:
        return

    source = str(meta.get("source") or meta.get("resource") or "")
    source_video_id = str(meta.get("video_id") or _video_id_from_source(source) or "") or None
    source_video_title = (
        str(meta.get("source_video_title") or meta.get("source_title") or source or "") or None
    )
    guru_slug = str(meta.get("guru_slug") or meta.get("teacher") or "default")
    title = str(meta.get("title") or filename.removesuffix(".md")).strip()

    entry_json = {
        "filename": filename,
        "type": meta.get("type", "teaching"),
        "title": title,
        "description": meta.get("description", ""),
        "source": source,
        "tags": meta.get("tags", []),
        "teacher": meta.get("teacher", "both"),
        "body": body,
    }
    row: dict[str, Any] = {
        "entry_json": entry_json,
        "source_video_id": source_video_id,
        "source_video_title": source_video_title,
        "guru_slug": guru_slug,
        "status": status,
        "reviewer_notes": reviewer_notes,
        "reviewed_at": datetime.now(UTC).isoformat(),
        "reviewed_by": user.get("id"),
    }
    try:
        existing_res = (
            client.table("okf_review_queue")
            .select("id")
            .eq("entry_json->>title", title)
            .limit(1)
            .execute()
        )
        existing_rows = getattr(existing_res, "data", None)
        if isinstance(existing_rows, list) and existing_rows and existing_rows[0].get("id"):
            client.table("okf_review_queue").update(row).eq("id", existing_rows[0]["id"]).execute()
        else:
            client.table("okf_review_queue").insert(row).execute()
    except (RuntimeError, ValueError, TypeError, OSError, KeyError) as exc:
        logger.warning("Failed to upsert okf_review_queue audit row for %s: %s", filename, exc)


@admin_router.get("/okf/review")
async def list_okf_review_queue(
    status: str = "pending",
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List items in the OKF review queue (Admin only)."""
    from services.memory.okf_store import (
        NON_CONCEPT_FILENAMES,
        OKF_DIR,
        RESERVED_FILENAMES,
        STAGING_DIR,
        _parse_frontmatter,
        _video_id_from_source,
    )

    normalized_status = (status or "pending").strip().lower()
    compiled_titles = _load_compiled_okf_titles(OKF_DIR)

    def _read_review_file(p: Path, item_status: str) -> Optional[dict[str, Any]]:
        try:
            text = p.read_text(encoding="utf-8")
            meta, body = _parse_frontmatter(text)
            source = str(meta.get("source") or meta.get("resource") or "")
            source_video_id = (
                str(meta.get("video_id") or _video_id_from_source(source) or "") or None
            )
            source_video_title = (
                str(meta.get("source_video_title") or meta.get("source_title") or source or "")
                or None
            )
            guru_slug = str(meta.get("guru_slug") or meta.get("teacher") or "default")
            created_at = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat()
            title = str(meta.get("title") or p.stem).strip()
            is_compiled = title in compiled_titles
            lifecycle_state = _resolve_okf_lifecycle_state(
                meta,
                is_verified=item_status in {"approved", "compiled", "published"}
                or bool(meta.get("verified")),
                is_compiled=is_compiled,
                queue_status=item_status,
            )
            return {
                "id": p.name,
                "status": item_status,
                "lifecycle_state": lifecycle_state,
                "source_video_id": source_video_id,
                "source_video_title": source_video_title,
                "guru_slug": guru_slug,
                "created_at": created_at,
                "entry_json": {
                    "type": meta.get("type", ""),
                    "title": meta.get("title", p.stem),
                    "description": meta.get("description", ""),
                    "source": source,
                    "tags": meta.get("tags", []),
                    "teacher": meta.get("teacher", "both"),
                    "body": body,
                },
                "reviewer_notes": meta.get("reviewer_notes"),
            }
        except Exception as e:
            logger.warning("Failed to read staged OKF entry %s: %s", p, e)
            return None

    items: list[dict[str, Any]] = []
    if normalized_status in {"pending", "all"} and STAGING_DIR.exists():
        for p in sorted(STAGING_DIR.glob("*.md")):
            if p.name in RESERVED_FILENAMES:
                continue
            item = _read_review_file(p, "pending")
            if item is not None:
                items.append(item)

    if normalized_status in {"rejected", "all"}:
        rejected_dir = STAGING_DIR / "_rejected"
        if rejected_dir.exists():
            for p in sorted(rejected_dir.glob("*.md")):
                if p.name in RESERVED_FILENAMES:
                    continue
                item = _read_review_file(p, "rejected")
                if item is not None:
                    items.append(item)

    if normalized_status in {"revoked", "all"}:
        revoked_dir = STAGING_DIR / "_revoked"
        if revoked_dir.exists():
            for p in sorted(revoked_dir.glob("*.md")):
                if p.name in RESERVED_FILENAMES:
                    continue
                item = _read_review_file(p, "revoked")
                if item is not None:
                    items.append(item)

    if normalized_status in {"approved", "compiled", "published", "all"} and OKF_DIR.exists():
        excluded = frozenset({"staging", "_scripts"})
        for p in sorted(OKF_DIR.rglob("*.md")):
            if any(part in p.parts for part in excluded):
                continue
            if p.name in RESERVED_FILENAMES or p.name in NON_CONCEPT_FILENAMES:
                continue
            item = _read_review_file(p, "approved")
            if item is None:
                continue
            if normalized_status in {"compiled", "published"} and item["lifecycle_state"] not in {
                "compiled",
                "published",
            }:
                continue
            items.append(item)

    return items


@admin_router.post("/okf/review/{review_id}/approve")
async def approve_okf_entry(
    review_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Approve a staged OKF entry: move it from staging/ into the live bundle,
    stamp lifecycle_state='approved', and record the approval in okf_review_queue (Admin only).
    Compilation and publication remain explicit separate gates (/okf/compile, /okf/review/{id}/publish)."""
    import yaml

    from services.memory import compiler
    from services.memory.okf_store import OKF_DIR, STAGING_DIR, _parse_frontmatter

    filename = _safe_staging_filename(review_id)
    matched_entry = next((p for p in STAGING_DIR.glob("*.md") if p.name == filename), None)
    if matched_entry is None or not matched_entry.is_file():
        raise HTTPException(status_code=404, detail="Review entry not found")

    source_path = matched_entry

    def _approve_only() -> Path:
        with compiler.lock_okf_lifecycle():
            if not source_path.is_file():
                raise HTTPException(status_code=404, detail="Review entry not found")
            raw_text = source_path.read_text(encoding="utf-8")
            meta, body = _parse_frontmatter(raw_text)
            meta["lifecycle_state"] = "approved"
            meta["approved_by"] = user.get("id")
            meta["approved_at"] = datetime.now(UTC).isoformat()

            OKF_DIR.mkdir(parents=True, exist_ok=True)
            target_file = OKF_DIR / source_path.name
            content = (
                "---\n" + yaml.safe_dump(meta, default_flow_style=False) + "---\n\n" + body + "\n"
            )
            target_file.write_text(content, encoding="utf-8")
            source_path.unlink()

            _record_okf_review_audit(
                filename=source_path.name,
                meta=meta,
                body=body,
                status="approved",
                user=user,
                reviewer_notes=meta.get("reviewer_notes"),
            )
            return target_file

    try:
        target_file = await asyncio.to_thread(_approve_only)

        logger.info(
            "OKF entry approved by %s: %s -> %s",
            sanitize_log_input(str(user.get("id"))),
            sanitize_log_input(source_path.name),
            sanitize_log_input(str(target_file)),
        )
        return {"status": "success", "lifecycle_state": "approved", "file": str(target_file)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to approve OKF entry: {e}")
        raise HTTPException(status_code=500, detail="Failed to approve entry. Please try again.")


def _resolve_live_okf_entry_path(review_id: str) -> Path:
    """Resolve a live OKF entry inside OKF_DIR with containment checks."""
    from services.memory.okf_store import NON_CONCEPT_FILENAMES, OKF_DIR, RESERVED_FILENAMES

    filename = _safe_staging_filename(review_id)
    excluded = frozenset({"staging", "_scripts"})
    okf_root = os.path.realpath(OKF_DIR)
    direct_path = os.path.realpath(os.path.join(okf_root, filename))
    if not direct_path.startswith(okf_root + os.sep):
        raise HTTPException(status_code=400, detail="Invalid review id")
    direct_candidate = Path(direct_path)
    if direct_candidate.is_file() and filename not in (RESERVED_FILENAMES | NON_CONCEPT_FILENAMES):
        return direct_candidate
    matched_entry = next(
        (
            p
            for p in sorted(OKF_DIR.rglob("*.md"))
            if p.name == filename
            and not any(part in p.parts for part in excluded)
            and p.name not in RESERVED_FILENAMES
            and p.name not in NON_CONCEPT_FILENAMES
        ),
        None,
    )
    if matched_entry is None or not matched_entry.is_file():
        raise HTTPException(status_code=404, detail="Live OKF entry not found")
    return matched_entry


@admin_router.post("/okf/review/{review_id}/publish")
async def publish_okf_entry(
    review_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Explicit publish gate: requires an approved AND compiled OKF entry (Admin only)."""
    import yaml

    from services.memory import compiler
    from services.memory.okf_store import OKF_DIR, _parse_frontmatter

    matched_entry = _resolve_live_okf_entry_path(review_id)

    def _publish_verified() -> dict[str, Any]:
        with compiler.lock_okf_lifecycle():
            if not matched_entry.is_file():
                raise HTTPException(status_code=404, detail="Live OKF entry not found")
            raw_text = matched_entry.read_text(encoding="utf-8")
            meta, body = _parse_frontmatter(raw_text)
            title = str(meta.get("title") or matched_entry.stem).strip()
            verified_titles = _load_approved_okf_review_titles()
            compiled_titles = _load_compiled_okf_titles(OKF_DIR)
            is_verified = bool(
                title in verified_titles or meta.get("verified") is True or meta.get("approved_by")
            )
            is_compiled = title in compiled_titles
            if not is_verified or not is_compiled:
                raise HTTPException(
                    status_code=409,
                    detail="OKF entry must be both approved and compiled before publishing",
                )
            rights_status = str(
                meta.get("rights_status") or meta.get("domain_rights_status") or ""
            ).strip()
            if rights_status.lower() != "licensed":
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "OKF entry has no licensed rights clearance "
                        f"(rights_status={rights_status or 'missing'}); refusing to publish"
                    ),
                )
            meta["lifecycle_state"] = "published"
            meta["published_by"] = user.get("id")
            meta["published_at"] = datetime.now(UTC).isoformat()
            content = (
                "---\n" + yaml.safe_dump(meta, default_flow_style=False) + "---\n\n" + body + "\n"
            )
            matched_entry.write_text(content, encoding="utf-8")
            _record_okf_review_audit(
                filename=matched_entry.name,
                meta=meta,
                body=body,
                status="published",
                user=user,
            )
            return {
                "status": "success",
                "lifecycle_state": "published",
                "review_id": matched_entry.name,
                "file": str(matched_entry),
                "published_at": meta["published_at"],
            }

    try:
        return await asyncio.to_thread(_publish_verified)
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.error("Failed to publish OKF entry %s: %s", sanitize_log_input(review_id), exc)
        raise HTTPException(status_code=500, detail="Failed to publish entry.") from exc


@admin_router.post("/okf/review/{review_id}/reject")
async def reject_okf_entry(
    review_id: str,
    reviewer_notes: Optional[str] = Body(None, embed=True),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Reject a staged OKF entry: move it aside, record audit row in okf_review_queue,
    so it never reaches compile_okf() (Admin only)."""
    from services.memory.okf_store import STAGING_DIR, _parse_frontmatter

    filename = _safe_staging_filename(review_id)
    # Whitelist match against actual files present in STAGING_DIR
    matched_entry = next((p for p in STAGING_DIR.glob("*.md") if p.name == filename), None)
    if matched_entry is None or not matched_entry.is_file():
        raise HTTPException(status_code=404, detail="Review entry not found")

    source_path = matched_entry
    try:
        rejected_dir = STAGING_DIR / "_rejected"
        rejected_dir.mkdir(parents=True, exist_ok=True)
        target_path = rejected_dir / source_path.name

        text = source_path.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(text)
        meta["reviewer_notes"] = reviewer_notes or ""
        meta["rejected_by"] = user.get("id")
        meta["lifecycle_state"] = "reviewed"
        import yaml

        content = "---\n" + yaml.safe_dump(meta, default_flow_style=False) + "---\n\n" + body + "\n"
        target_path.write_text(content, encoding="utf-8")
        source_path.unlink()

        _record_okf_review_audit(
            filename=source_path.name,
            meta=meta,
            body=body,
            status="rejected",
            user=user,
            reviewer_notes=reviewer_notes or "",
        )

        logger.info(
            "OKF entry rejected by %s: %s",
            sanitize_log_input(str(user.get("id"))),
            sanitize_log_input(source_path.name),
        )
        return {"status": "success", "lifecycle_state": "reviewed"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to reject OKF entry: {e}")
        raise HTTPException(status_code=500, detail="Failed to reject entry. Please try again.")


@admin_router.post("/okf/review/{review_id}/revoke")
async def revoke_okf_entry(
    review_id: str,
    reviewer_notes: Optional[str] = Body(None, embed=True),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Revoke an approved/live OKF entry: quarantine it into staging/_revoked,
    record the revocation in okf_review_queue, and recompile compiled.json (Admin only)."""
    import yaml

    from services.memory import compiler
    from services.memory.okf_store import (
        OKF_DIR,
        STAGING_DIR,
        _parse_frontmatter,
        invalidate_compiled_index_cache,
    )

    matched_entry = _resolve_live_okf_entry_path(review_id)
    filename = matched_entry.name

    def _revoke_and_recompile() -> dict[str, Any]:
        with compiler.lock_okf_lifecycle():
            if not matched_entry.is_file():
                raise HTTPException(status_code=404, detail="Live OKF entry not found")

            revoked_dir = STAGING_DIR / "_revoked"
            revoked_dir.mkdir(parents=True, exist_ok=True)
            target_path = revoked_dir / matched_entry.name
            if target_path.exists():
                raise HTTPException(status_code=409, detail="Revoked OKF entry already exists")

            compiled_path = compiler._COMPILED_PATH
            # A failed rebuild must never leave the old index serving the entry being revoked.
            # If invalidation fails, abort before moving the recoverable source file.
            compiled_path.unlink(missing_ok=True)
            invalidate_compiled_index_cache()

            text = matched_entry.read_text(encoding="utf-8")
            meta, body = _parse_frontmatter(text)
            meta["lifecycle_state"] = "revoked"
            meta["status"] = "revoked"
            meta["reviewer_notes"] = reviewer_notes or ""
            meta["revoked_by"] = user.get("id")
            meta["revoked_at"] = datetime.now(UTC).isoformat()
            meta["original_relative_path"] = str(matched_entry.relative_to(OKF_DIR))

            content = (
                "---\n" + yaml.safe_dump(meta, default_flow_style=False) + "---\n\n" + body + "\n"
            )
            target_path.write_text(content, encoding="utf-8")
            matched_entry.unlink()

            _record_okf_review_audit(
                filename=matched_entry.name,
                meta=meta,
                body=body,
                status="revoked",
                user=user,
                reviewer_notes=reviewer_notes or "",
            )

            rebuilt_path = compiler.compile_okf()
            invalidate_compiled_index_cache()
            return {
                "status": "revoked",
                "lifecycle_state": "revoked",
                "review_id": matched_entry.name,
                "quarantined_path": str(target_path),
                "compiled_path": str(rebuilt_path),
            }

    try:
        result = await asyncio.to_thread(_revoke_and_recompile)

        logger.info(
            "OKF entry revoked by %s: %s -> %s",
            sanitize_log_input(str(user.get("id"))),
            sanitize_log_input(matched_entry.name),
            sanitize_log_input(str(result["quarantined_path"])),
        )
        return result
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.error("Failed to revoke OKF entry %s: %s", sanitize_log_input(filename), exc)
        raise HTTPException(
            status_code=500, detail="Failed to revoke entry. Please try again."
        ) from exc


# ── Governed OKF Reviews & Projection Outbox ─────────────────────────────────


class GovernedOkfReviewUpsert(BaseModel):
    review_id: Optional[str] = None
    evidence_id: str = Field(..., min_length=1)
    tenant_id: str = Field(default="oneness", min_length=1)
    title: str = Field(..., min_length=1)
    body: str = Field(..., min_length=1)
    concepts: list[str] = Field(default_factory=list)
    review_ref: str = Field(..., min_length=1)
    review_status: str = Field(default="approved", pattern=r"^(approved|rejected)$")


class GovernedOkfDecisionRequest(BaseModel):
    decision: str = Field(..., pattern=r"^(approved|rejected)$")
    review_ref: Optional[str] = None


@admin_router.get("/okf/governed-reviews")
async def list_governed_okf_reviews(
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """List evidence_okf_reviews joined with evidence_okf_projection and okf outbox rows."""
    client = telemetry_db._get_client()
    if not client:
        return {
            "reviews": [],
            "outbox": [],
            "summary": {"total_reviews": 0, "projected": 0, "pending_outbox": 0},
        }
    try:
        reviews = (
            client.table("evidence_okf_reviews")
            .select("*")
            .order("reviewed_at", desc=True)
            .limit(200)
            .execute()
            .data
            or []
        )
        projections = (
            client.table("evidence_okf_projection")
            .select("review_id,revision_id,evidence_id")
            .limit(500)
            .execute()
            .data
            or []
        )
        outbox = (
            client.table("corpus_sync_outbox")
            .select("*")
            .eq("target_store", "okf")
            .order("created_at", desc=True)
            .limit(200)
            .execute()
            .data
            or []
        )
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        logger.error("Failed to fetch governed OKF reviews: %s", exc)
        raise HTTPException(status_code=503, detail="Governed OKF store unavailable") from exc

    proj_by_review = {
        str(p["review_id"]): p for p in projections if isinstance(p, dict) and p.get("review_id")
    }
    enriched_reviews: list[dict[str, Any]] = []
    projected_count = 0
    for r in reviews:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("review_id") or "")
        proj = proj_by_review.get(rid)
        is_projected = proj is not None
        in_sync = bool(proj and str(proj.get("revision_id")) == str(r.get("revision_id")))
        if is_projected:
            projected_count += 1
        enriched_reviews.append(
            {
                **r,
                "projected": is_projected,
                "projection_in_sync": in_sync,
                "projection_revision_id": proj.get("revision_id") if proj else None,
            }
        )

    pending_outbox = sum(
        1 for o in outbox if isinstance(o, dict) and o.get("status") in ("pending", "processing")
    )
    return {
        "reviews": enriched_reviews,
        "outbox": outbox,
        "summary": {
            "total_reviews": len(enriched_reviews),
            "projected": projected_count,
            "pending_outbox": pending_outbox,
        },
    }


@admin_router.post("/okf/governed-reviews")
async def upsert_governed_okf_review(
    body: GovernedOkfReviewUpsert,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Create or update a governed OKF review tied to canonical_evidence."""
    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")

    payload: dict[str, Any] = {
        "evidence_id": body.evidence_id.strip(),
        "tenant_id": body.tenant_id.strip(),
        "title": body.title.strip(),
        "body": body.body.strip(),
        "concepts": [c.strip() for c in body.concepts if c.strip()],
        "reviewer_id": str(user.get("id") or ""),
        "review_ref": body.review_ref.strip(),
        "review_status": body.review_status,
        "reviewed_at": datetime.now(UTC).isoformat(),
    }
    try:
        clean_id = (body.review_id or "").strip()
        if clean_id:
            res = (
                client.table("evidence_okf_reviews")
                .update(payload)
                .eq("review_id", clean_id)
                .execute()
            )
            rows = getattr(res, "data", None) or []
            if not rows:
                raise HTTPException(status_code=404, detail="Governed OKF review not found")
            return {"ok": True, "review": rows[0]}
        res = client.table("evidence_okf_reviews").insert(payload).execute()
        rows = getattr(res, "data", None) or [payload]
        return {"ok": True, "review": rows[0]}
    except HTTPException:
        raise
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        logger.error("Failed to upsert governed OKF review: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to save governed OKF review") from exc


@admin_router.post("/okf/governed-reviews/{review_id}/decision")
async def decide_governed_okf_review(
    review_id: str,
    body: GovernedOkfDecisionRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Approve or reject a governed OKF review (triggers corpus_sync_outbox)."""
    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")

    update_payload: dict[str, Any] = {
        "review_status": body.decision,
        "reviewer_id": str(user.get("id") or ""),
        "reviewed_at": datetime.now(UTC).isoformat(),
    }
    if body.review_ref and body.review_ref.strip():
        update_payload["review_ref"] = body.review_ref.strip()

    try:
        res = (
            client.table("evidence_okf_reviews")
            .update(update_payload)
            .eq("review_id", review_id)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        if not rows:
            raise HTTPException(status_code=404, detail="Governed OKF review not found")
        return {"ok": True, "review": rows[0]}
    except HTTPException:
        raise
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        logger.error(
            "Failed to decide governed OKF review %s: %s",
            sanitize_log_input(review_id),
            sanitize_log_input(exc),
        )
        raise HTTPException(status_code=500, detail="Failed to update governed OKF review") from exc


@admin_router.post("/okf/outbox/drain")
async def drain_okf_outbox_endpoint(
    sync: bool = Query(False),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Drain OKF outbox deliveries via Celery or synchronous EvidenceGovernanceStore drain."""
    eager = bool(getattr(celery_app.conf, "task_always_eager", False))
    if not sync and not eager:
        try:
            from kombu.exceptions import KombuError

            from tasks.evidence_outbox_tasks import drain_evidence_outbox

            task = drain_evidence_outbox.delay()
            return {"ok": True, "status": "queued", "task_id": task.id, "mode": "celery"}
        except (OSError, RuntimeError, ValueError, TypeError, ImportError, KombuError) as exc:
            logger.warning("Celery outbox drain unavailable, running sync OKF drain: %s", exc)

    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")

    def _sync_drain() -> int:
        from services.embedding_service import get_embedding_service
        from services.evidence_adapters.okf_projection import GovernedOKFProjection
        from services.evidence_governance import EvidenceGovernanceStore

        store = EvidenceGovernanceStore(client)
        handler = GovernedOKFProjection(
            client, lambda text: get_embedding_service().encode_single(text)
        ).apply
        delivered = 0
        while delivered < 20 and store.dispatch_one("okf", handler, lease_seconds=120):
            delivered += 1
        return delivered

    try:
        delivered = await asyncio.to_thread(_sync_drain)
        return {
            "ok": True,
            "status": "ok",
            "mode": "sync",
            "delivered": delivered,
            "counts": {"okf": delivered},
        }
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        logger.error("Synchronous OKF outbox drain failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to drain OKF outbox") from exc


class GovernedProjectionReplayRequest(BaseModel):
    delivery_ids: list[int] = Field(default_factory=list)
    release_id: Optional[str] = None
    target: Optional[str] = Field(None, pattern=r"^(qdrant|memgraph|okf)$")
    limit: int = Field(default=50, ge=1, le=200)
    sync: bool = False


def _drain_governed_outbox_sync(
    client: Any,
    container: ServiceContainer,
    *,
    targets: list[str] | None = None,
    max_per_target: int = 50,
) -> dict[str, Any]:
    from services.embedding_service import get_embedding_service
    from services.evidence_adapters.memgraph_projection import GovernedMemgraphProjection
    from services.evidence_adapters.okf_projection import GovernedOKFProjection
    from services.evidence_adapters.qdrant_projection import (
        GovernedQdrantProjection,
        governed_collection_name,
    )
    from services.evidence_governance import EvidenceGovernanceStore

    collection = governed_collection_name()
    selected = targets or [
        t
        for t, enabled in (
            ("qdrant", bool(collection)),
            ("memgraph", bool(settings.canonical_evidence_memgraph_projection_enabled)),
            ("okf", bool(settings.canonical_evidence_okf_projection_enabled)),
        )
        if enabled
    ]
    store = EvidenceGovernanceStore(client)
    emb_svc = get_embedding_service()

    def embed(text: str) -> list[float]:
        return emb_svc.encode_single(text)

    embed_sparse = None
    if getattr(settings, "canonical_evidence_sparse_enabled", False) and hasattr(
        emb_svc, "encode_single_full"
    ):

        def embed_sparse(text: str) -> dict[str, Any] | None:
            full = emb_svc.encode_single_full(text)
            raw_sp = full.get("sparse") if isinstance(full, dict) else None
            if isinstance(raw_sp, dict) and raw_sp:
                if "indices" in raw_sp and "values" in raw_sp:
                    return raw_sp
                return {
                    "indices": [int(k) for k in raw_sp.keys()],
                    "values": [float(v) for v in raw_sp.values()],
                }
            return None

    counts: dict[str, int] = {}
    modes: dict[str, str] = {}
    for target in selected:
        if target == "qdrant":
            if not collection:
                raise HTTPException(
                    status_code=400,
                    detail="CANONICAL_EVIDENCE_COLLECTION must be configured for Qdrant projection",
                )
            qdrant_client = getattr(container, "qdrant_client", None)
            if qdrant_client is None:
                raise HTTPException(status_code=503, detail="Qdrant client unavailable")
            proj = GovernedQdrantProjection(
                client,
                qdrant_client,
                collection,
                embed,
                embed_sparse=embed_sparse,
            )
            modes["qdrant"] = proj.projection_mode
            handler = proj.apply
        elif target == "memgraph":
            driver = getattr(container, "memgraph_driver", None)
            if driver is None:
                raise HTTPException(status_code=503, detail="Memgraph driver unavailable")
            mg = GovernedMemgraphProjection(client, driver)
            mg.verify_target()
            handler = mg.apply
            modes["memgraph"] = "graph"
        else:
            handler = GovernedOKFProjection(client, embed).apply
            modes["okf"] = "dense_only"

        delivered = 0
        while delivered < max_per_target and store.dispatch_one(target, handler, lease_seconds=120):
            delivered += 1
        counts[target] = delivered

    return {"collection": collection or None, "counts": counts, "modes": modes}


@admin_router.post("/evidence/outbox/drain")
async def drain_governed_evidence_outbox(
    target: Optional[str] = Query(None, pattern=r"^(qdrant|memgraph|okf)$"),
    sync: bool = Query(False),
    limit: int = Query(50, ge=1, le=200),
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Drain governed evidence outbox targets independently of legacy QdrantIndexer (OPEN-ENG-19)."""
    from services.evidence_adapters.qdrant_projection import governed_collection_name

    collection = governed_collection_name()
    eager = bool(getattr(celery_app.conf, "task_always_eager", False))
    if not sync and not eager and target is None:
        try:
            from kombu.exceptions import KombuError

            from tasks.evidence_outbox_tasks import drain_evidence_outbox

            task = drain_evidence_outbox.delay()
            return {
                "ok": True,
                "status": "queued",
                "task_id": task.id,
                "mode": "celery",
                "collection": collection or None,
            }
        except (OSError, RuntimeError, ValueError, TypeError, ImportError, KombuError) as exc:
            logger.warning("Celery governed outbox drain unavailable, running sync: %s", exc)

    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")

    targets = [target] if target else None
    result = await asyncio.to_thread(
        _drain_governed_outbox_sync,
        client,
        container,
        targets=targets,
        max_per_target=limit,
    )
    return {"ok": True, "status": "ok", "mode": "sync", **result}


@admin_router.post("/evidence/projection/replay")
async def replay_governed_evidence_projection(
    body: GovernedProjectionReplayRequest,
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Requeue and optionally replay governed outbox deliveries independently (OPEN-ENG-19)."""
    from services.evidence_governance import EvidenceGovernanceStore

    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")

    def _requeue() -> list[int]:
        store = EvidenceGovernanceStore(client)
        ids = list(dict.fromkeys(body.delivery_ids))
        if not ids and body.release_id:
            query = (
                client.table("corpus_sync_outbox")
                .select("id")
                .eq("release_id", body.release_id.strip())
            )
            if body.target:
                query = query.eq("target_store", body.target)
            rows = query.limit(body.limit).execute().data or []
            ids = [
                int(cast(Any, r["id"]))
                for r in rows
                if isinstance(r, dict) and r.get("id") is not None
            ]
        requeued: list[int] = []
        for delivery_id in ids[: body.limit]:
            if store.requeue(delivery_id):
                requeued.append(delivery_id)
        return requeued

    requeued_ids = await asyncio.to_thread(_requeue)
    drained: dict[str, Any] = {}
    if body.sync and requeued_ids:
        drained = await asyncio.to_thread(
            _drain_governed_outbox_sync,
            client,
            container,
            targets=[body.target] if body.target else None,
            max_per_target=body.limit,
        )
    return {
        "ok": True,
        "requeued_count": len(requeued_ids),
        "requeued_ids": requeued_ids,
        **drained,
    }


class GovernedDeliverySupersedeRequest(BaseModel):
    dead_delivery_id: int = Field(..., ge=1)
    successor_delivery_id: int = Field(..., ge=1)
    reason: str = Field(..., min_length=3, max_length=500)


@admin_router.post("/evidence/projection/supersede")
async def supersede_governed_evidence_delivery(
    body: GovernedDeliverySupersedeRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Retire a dead-lettered delivery in favour of a newer pending one for the same evidence.

    Why: a dead letter blocks later events for its source, and the same-ID requeue is refused by
    the graph fence. The database function enforces strictly-higher ID and same store/source/
    evidence; its refusal is surfaced as 409 rather than hidden.
    """
    from postgrest.exceptions import APIError

    from services.evidence_governance import EvidenceGovernanceStore

    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    actor = str(user.get("email") or user.get("id") or "").strip()
    if not actor:
        raise HTTPException(status_code=403, detail="Authenticated admin identity required")

    def _supersede() -> bool:
        return EvidenceGovernanceStore(client).supersede(
            body.dead_delivery_id, body.successor_delivery_id, actor=actor, reason=body.reason
        )

    try:
        done = await asyncio.to_thread(_supersede)
    except APIError as exc:
        # Only the SQL function's own RAISE EXCEPTION (SQLSTATE P0001) is a refusal; anything
        # else (permissions, connectivity, schema) is a server fault and must stay a 5xx.
        if exc.code != "P0001":
            raise
        raise HTTPException(status_code=409, detail=exc.message or "Supersession refused") from exc
    return {
        "ok": done,
        "superseded_id": body.dead_delivery_id,
        "successor_id": body.successor_delivery_id,
    }


class GovernedSuccessorEnqueueRequest(BaseModel):
    dead_delivery_id: int = Field(..., ge=1)


@admin_router.post("/evidence/projection/enqueue-successor")
async def enqueue_governed_delivery_successor(
    body: GovernedSuccessorEnqueueRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Step 1 of recovery: create fresh pending deliveries, then call /supersede with the id for
    the dead letter's store. Refusal (not dead-lettered) is a 409."""
    from postgrest.exceptions import APIError

    from services.evidence_governance import EvidenceGovernanceStore

    client = telemetry_db._get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Database service unavailable")
    # The actor is stored on the durable successor link, like the supersession audit row.
    actor = str(user.get("email") or user.get("id") or "").strip()
    if not actor:
        raise HTTPException(status_code=403, detail="Authenticated admin identity required")
    try:
        rows = await asyncio.to_thread(
            lambda: EvidenceGovernanceStore(client).enqueue_successor(
                body.dead_delivery_id, actor=actor
            )
        )
    except APIError as exc:
        # Only the SQL function's own RAISE (P0001) is a refusal; any other fault stays a 5xx.
        if exc.code != "P0001":
            raise
        raise HTTPException(status_code=409, detail=exc.message or "Enqueue refused") from exc
    return {"ok": True, "dead_delivery_id": body.dead_delivery_id, "pending_deliveries": rows}


# ---- Ingestion quality staging queue (Apache Iceberg-style staged validation) ----
# ingest/quality_gate.py's StagingQueue.submit() writes here on Tier-3 reject;
# StagingQueuePage.tsx expected these routes to exist but they never did — the
# page 404'd on every load.


@admin_router.get("/staging")
async def list_staging_queue(
    status: str = Query("pending"),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List ingestion content staged for human quality review (Admin only)."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        return []

    try:
        res = (
            client.table("staging_quality_queue")
            .select("id, created_at, source_url, quality_score, fail_reasons, content_preview")
            .eq("status", status)
            .order("created_at", desc=True)
            .limit(200)
            .execute()
        )
        return [r for r in (res.data or []) if isinstance(r, dict)]
    except Exception as e:
        logger.error(f"Failed to list staging queue: {e}")
        raise HTTPException(status_code=500, detail="Failed to load staging queue.")


@admin_router.post("/staging/{staging_id}/review")
async def review_staging_item(
    staging_id: str,
    action: str = Body(..., embed=True, pattern="^(approve|reject)$"),
    notes: Optional[str] = Body(None, embed=True),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Record a human review decision on a staged ingestion item (Admin only).

    Records the decision only — approving does not automatically re-run
    ingestion for the source; that remains a separate, deliberate step.
    """
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Data service not available")

    try:
        res = (
            client.table("staging_quality_queue")
            .update(
                {
                    "status": "approved" if action == "approve" else "rejected",
                    "reviewer_notes": notes or "",
                    "reviewed_at": "now()",
                    "reviewed_by": user.get("id"),
                }
            )
            .eq("id", staging_id)
            .execute()
        )
        if not res.data:
            raise HTTPException(status_code=404, detail="Staging item not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to review staging item: {e}")
        raise HTTPException(status_code=500, detail="Failed to review item. Please try again.")


# ── Admin Logs ────────────────────────────────────────────────────


class AdminLogsFilter(BaseModel):
    level: Optional[str] = None
    search: Optional[str] = None
    from_date: Optional[str] = None
    to_date: Optional[str] = None


@admin_router.get("/logs")
async def list_admin_logs(
    level: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Fetch structured app logs for the admin UI. Requires admin authentication + AAL2."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if not client:
        # Fail gracefully when telemetry is not configured; return empty so the
        # admin UI does not crash, but log the incident.
        logger.warning("Supabase client unavailable; returning empty admin logs")
        return []

    try:
        query = client.table("app_logs").select("*")
        if from_date:
            query = query.gte("created_at", from_date)
        if to_date:
            query = query.lte("created_at", to_date)
        if level:
            query = query.eq("level", level)
        if search:
            query = query.ilike("message", f"%{search}%")
        response = query.order("created_at", desc=True).limit(200).execute()
        return [r for r in (response.data or []) if isinstance(r, dict)]
    except Exception as e:
        logger.error(f"Failed to fetch admin logs: {e}")
        return []


# ── Web Ingestion ─────────────────────────────────────────────────


def _governed_web_ingest_tenant(user: dict) -> str | None:
    """Return the authenticated tenant only when canonical web intake is on."""
    if not settings.canonical_evidence_document_intake_enabled:
        return None
    app_metadata = user.get("app_metadata") if isinstance(user, dict) else None
    tenant_id = (user.get("tenant_id") if isinstance(user, dict) else None) or (
        app_metadata.get("tenant_id") if isinstance(app_metadata, dict) else None
    )
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise HTTPException(
            status_code=403,
            detail="Canonical web ingestion requires an authenticated tenant.",
        )
    return tenant_id.strip()


def _require_web_ingest_egress() -> None:
    from ingest.youtube_loader import _require_untrusted_ingest_worker
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress

    try:
        _require_isolated_egress()
        # ingest_url_task now routes to ingest_untrusted (OPEN-ENG-37). Refuse at dispatch when
        # no isolated worker consumes it, instead of queueing a job nothing will ever run.
        _require_untrusted_ingest_worker()
    except WebFetchEgressUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Web ingestion is temporarily unavailable."
        ) from exc


@admin_router.post("/ingest-url")
@admin_router.post("/admin/ingest-url", include_in_schema=False)
async def admin_ingest_url(
    url: str = Body(..., embed=True),
    mode: str = Body("auto", embed=True),
    user=Depends(_require_admin),
):
    """Admin-only: trigger web ingestion for a URL."""
    tenant_id = _governed_web_ingest_tenant(user)
    valid_modes = {"auto", "static", "dynamic", "stealth"}
    if mode not in valid_modes:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid mode '{mode}'. Must be one of: {', '.join(sorted(valid_modes))}",
        )
    # Validate URL before queueing — reuse ingestion pipeline validator
    from ingestion.web_ingest_pipeline import _validate_and_normalize

    try:
        url = await _validate_and_normalize(url)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"Invalid URL: {e}")
    _require_web_ingest_egress()
    from tasks.web_ingest_tasks import ingest_url_task

    task_kwargs = {"tenant_id": tenant_id} if tenant_id else {}
    task = ingest_url_task.delay(url, mode=mode, **task_kwargs)
    return {"task_id": task.id, "url": url, "status": "queued"}


class ReingestRequest(BaseModel):
    source: str = Field(..., min_length=1)
    mode: str = Field(default="contextual", description="One of: contextual, url")


# ── Contextual Re-ingestion ────────────────────────────────────────


class ContextualReingestRequest(BaseModel):
    source_url: Optional[str] = None
    limit: Optional[int] = None


class ContextualReingestDryRunRequest(BaseModel):
    source_url: Optional[str] = None
    limit: int = 1


def _require_contextual_reingest_worker() -> None:
    """Refuse contextual re-ingest dispatch when no ingest_untrusted worker is active (OPEN-ENG-37)."""
    from ingest.youtube_loader import _require_untrusted_ingest_worker
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

    try:
        _require_untrusted_ingest_worker()
    except WebFetchEgressUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Contextual re-ingestion is temporarily unavailable.",
        ) from exc


@admin_router.post("/contextual-reingest/dry-run")
async def admin_contextual_reingest_dry_run(
    body: ContextualReingestDryRunRequest,
    user=Depends(_require_admin),
):
    """Admin-only preview of contextual re-ingestion."""
    # Why: the check does a blocking celery inspect() (~1.5 s); keep it off the event loop.
    await asyncio.to_thread(_require_contextual_reingest_worker)
    from tasks.contextual_reingest_task import contextual_reingest_dry_run

    task = contextual_reingest_dry_run.delay(
        source_url=body.source_url,
        limit=body.limit,
    )
    return {"task_id": task.id, "source_url": body.source_url, "status": "queued"}


@admin_router.post("/reingest")
async def admin_reingest(
    body: ReingestRequest,
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Admin-only generic re-ingestion endpoint.

    Supports two modes:
      - ``contextual``: queue the existing contextual re-ingest worker.
      - ``url``: queue a fresh web ingestion for the provided source URL.

    All require admin authentication + AAL2.
    """
    mode = body.mode.lower().strip()
    if mode == "url":
        tenant_id = _governed_web_ingest_tenant(user)
        from ingestion.web_ingest_pipeline import _validate_and_normalize

        try:
            normalized_url = await _validate_and_normalize(body.source)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=f"Invalid URL: {e}")
        _require_web_ingest_egress()
        from tasks.web_ingest_tasks import ingest_url_task

        task_kwargs = {"tenant_id": tenant_id} if tenant_id else {}
        task = ingest_url_task.delay(normalized_url, mode="auto", **task_kwargs)
        return {"task_id": task.id, "source": normalized_url, "mode": "url", "status": "queued"}

    if mode == "contextual":
        await asyncio.to_thread(_require_contextual_reingest_worker)  # blocking inspect()
        from tasks.contextual_reingest_task import contextual_reingest

        acquired, owner = await _acquire_reingest_lock(container)
        if not acquired:
            raise HTTPException(
                status_code=409,
                detail=f"Another contextual re-ingest is already running (lock held by {owner}). "
                "Wait for it to finish or expire.",
            )
        try:
            task = contextual_reingest.delay(source_url=body.source)
            return {
                "task_id": task.id,
                "source": body.source,
                "mode": "contextual",
                "status": "queued",
            }
        except Exception:
            await _release_reingest_lock(container)
            raise

    raise HTTPException(
        status_code=422,
        detail=f"Invalid mode '{body.mode}'. Must be one of: contextual, url",
    )


_REINGEST_LOCK_KEY: str = "contextual_reingest:running"
_REINGEST_LOCK_TTL_SECONDS: int = 3600


async def _acquire_reingest_lock(container: ServiceContainer) -> tuple[bool, Optional[str]]:
    """Try to acquire a Redis singleton lock for contextual re-ingest.

    Returns (acquired, existing_owner). owner is a short task-id/date string
    so the admin knows who is holding the lock.
    """
    redis_client = getattr(container, "redis_client", None)
    if redis_client is None:
        # No Redis → cannot deduplicate; allow through with a warning.
        logger.warning("No Redis client available; skipping contextual re-ingest lock")
        return True, None
    try:
        import datetime as _dt

        _current = celery_app.current_task
        _task_id = (
            _current.request.id if _current is not None and hasattr(_current, "request") else "api"
        )
        owner = f"{_task_id}@{_dt.datetime.now(_dt.UTC).isoformat()}"
        # redis-py set nx ex is atomic
        acquired = redis_client.set(
            _REINGEST_LOCK_KEY,
            owner,
            nx=True,
            ex=_REINGEST_LOCK_TTL_SECONDS,
        )
        if acquired:
            return True, None
        existing = redis_client.get(_REINGEST_LOCK_KEY)
        return False, existing.decode() if isinstance(existing, bytes) else existing
    except Exception as exc:
        logger.warning("Failed to acquire contextual re-ingest lock: %s", exc)
        # Fail-open: if Redis is misbehaving, still allow the job but log it.
        return True, None


async def _release_reingest_lock(container: ServiceContainer) -> None:
    redis_client = getattr(container, "redis_client", None)
    if redis_client is None:
        return
    try:
        redis_client.delete(_REINGEST_LOCK_KEY)
    except Exception as exc:
        logger.warning("Failed to release contextual re-ingest lock: %s", exc)


@admin_router.post("/contextual-reingest")
async def admin_contextual_reingest(
    body: ContextualReingestRequest,
    user=Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
):
    """Admin-only: trigger contextual re-ingestion from spiritual_wisdom.

    Singleton Redis lock prevents overlapping full-corpus rebuilds.
    """
    await asyncio.to_thread(_require_contextual_reingest_worker)  # blocking inspect()
    from tasks.contextual_reingest_task import contextual_reingest

    acquired, owner = await _acquire_reingest_lock(container)
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail=f"Another contextual re-ingest is already running (lock held by {owner}). "
            "Wait for it to finish or expire.",
        )

    try:
        task = contextual_reingest.delay(
            source_url=body.source_url,
            limit=body.limit,
        )
        return {"task_id": task.id, "source_url": body.source_url, "status": "queued"}
    except Exception:
        await _release_reingest_lock(container)
        raise


# ── Governed source-release administration ────────────────────────────────
class SourceReleaseRegistrationRequest(BaseModel):
    corpus_id: str = Field(default_factory=lambda: settings.default_corpus_id)
    source_url: str = Field(..., min_length=1, max_length=4096)
    source_identity: str = Field(..., min_length=1, max_length=1024)
    content_checksum: str = Field(..., min_length=1, max_length=256)
    notes: Optional[str] = Field(default=None, max_length=1000)


def _source_release_registry():
    from app.corpus_release_registry import CorpusReleaseRegistry

    return CorpusReleaseRegistry.from_settings(settings)


def _raise_source_release_error(exc: Exception) -> NoReturn:
    from app.corpus_release_registry import (
        CorpusReleaseRegistryDisabled,
        CorpusReleaseRegistryUnavailable,
        CorpusReleaseTransitionError,
    )

    if isinstance(exc, CorpusReleaseRegistryDisabled):
        raise HTTPException(status_code=409, detail="Source-release registry is disabled")
    if isinstance(exc, CorpusReleaseTransitionError):
        raise HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, CorpusReleaseRegistryUnavailable):
        raise HTTPException(status_code=503, detail="Source-release control store is unavailable")
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=422, detail=str(exc))
    raise HTTPException(status_code=500, detail="Source-release operation failed")


@admin_router.get("/source-releases")
async def list_source_releases(
    corpus_id: str = Query(default_factory=lambda: settings.default_corpus_id),
    source_identity: Optional[str] = Query(default=None, max_length=1024),
    limit: int = Query(default=100, ge=1, le=200),
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """Return bounded source-release metadata without source bodies or checksums."""
    try:
        releases = _source_release_registry().list_releases(
            corpus_id=corpus_id,
            source_identity=source_identity,
            limit=limit,
        )
        return [release.admin_dict() for release in releases]
    except Exception as exc:
        _raise_source_release_error(exc)


@admin_router.post("/source-releases", status_code=201)
async def register_source_release(
    body: SourceReleaseRegistrationRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Register a checksum-addressed candidate source release for human review."""
    try:
        release = _source_release_registry().register_source(
            corpus_id=body.corpus_id,
            source_url=body.source_url,
            source_identity=body.source_identity,
            content_checksum=body.content_checksum,
            notes=body.notes,
        )
        return release.admin_dict()
    except Exception as exc:
        _raise_source_release_error(exc)


@admin_router.post("/source-releases/{release_id}/approve")
async def approve_source_release(
    release_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Record an AAL2 admin approval for a pending source release."""
    try:
        release = _source_release_registry().approve_release(
            release_id,
            approved_by=str(user.get("id") or ""),
        )
        return release.admin_dict()
    except Exception as exc:
        _raise_source_release_error(exc)


@admin_router.post("/source-releases/{release_id}/activate")
async def activate_source_release(
    release_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Atomically activate an approved release and supersede its prior active peer."""
    try:
        return _source_release_registry().activate_release(release_id).admin_dict()
    except Exception as exc:
        _raise_source_release_error(exc)


class SourceReleaseWithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=1000)


@admin_router.post("/source-releases/{release_id}/reactivate")
async def reactivate_source_release(
    release_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Explicitly roll back by re-approving and activating a superseded release."""
    try:
        release = _source_release_registry().reactivate_release(
            release_id,
            approved_by=str(user.get("id") or user.get("sub") or ""),
        )
        return release.admin_dict()
    except Exception as exc:
        _raise_source_release_error(exc)


@admin_router.post("/source-releases/{release_id}/withdraw")
async def withdraw_source_release(
    release_id: str,
    body: SourceReleaseWithdrawRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Withdraw an evidence release, revoke rights, and enqueue downstream revocation."""
    from uuid import UUID

    from services.evidence_governance import EvidenceGovernanceStore

    try:
        normalized_id = str(UUID(release_id))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail="release_id must be a valid UUID") from exc
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="withdrawal reason required")
    client = telemetry_db._get_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Governance store is unavailable")
    try:
        await asyncio.to_thread(EvidenceGovernanceStore(client).withdraw, normalized_id, reason)
    except Exception as exc:
        logger.warning(
            "Source-release withdrawal failed for %s: %s", normalized_id, type(exc).__name__
        )
        raise HTTPException(status_code=409, detail="Source-release withdrawal failed") from exc
    return {
        "release_id": normalized_id,
        "status": "withdrawn",
        "actor": str(user.get("id") or user.get("sub") or ""),
    }


@admin_router.post("/source-releases/{release_id}/reject")
async def reject_source_release(
    release_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Close a pending or approved candidate without deleting its audit trail."""
    try:
        return _source_release_registry().reject_release(release_id).admin_dict()
    except Exception as exc:
        _raise_source_release_error(exc)


@admin_router.post("/ingest/book")
async def ingest_book_endpoint(
    collection: str = "spiritual_wisdom_contextual",
    json_path: str = "data/book/The_Four_Sacred_Secrets_structure.json",
    admin: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Dispatch the Four Sacred Secrets book (Qdrant + LightRAG + OKF) via Celery.

    json_path is relative to the backend/ working directory inside the image
    (baked in via Dockerfile.railway's `COPY backend/ .`); runs in
    celery-worker so LightRAG can reach Neo4j over Railway's internal network.
    """
    if (
        settings.canonical_evidence_document_intake_enabled
        or settings.canonical_evidence_timed_caption_intake_enabled
    ):
        raise HTTPException(
            status_code=503,
            detail=(
                "Legacy book ingestion is unavailable while canonical evidence intake is enabled; "
                "use the governed canonical evidence workflow."
            ),
        )

    from tasks.ingest_tasks import ingest_book_task

    task = ingest_book_task.apply_async(args=[json_path, collection])
    return {"status": "queued", "task_id": task.id, "collection": collection}


def _source_release_readiness() -> dict[str, Any]:
    """Return allowlisted release counts for the operations snapshot only."""
    readiness = {
        "enabled": settings.corpus_release_registry_enabled,
        "available": False,
        "active_count": 0,
        "pending_count": 0,
        "approved_count": 0,
        "last_activated_at": None,
    }
    if not settings.corpus_release_registry_enabled:
        return readiness
    try:
        releases = _source_release_registry().list_releases(
            corpus_id=settings.default_corpus_id,
            limit=200,
        )
    except Exception as exc:
        logger.warning("Source-release snapshot unavailable: %s", exc)
        return readiness
    readiness["available"] = True
    for release in releases:
        if release.status == "active":
            readiness["active_count"] = int(cast(Any, readiness["active_count"])) + 1
        elif release.status == "pending":
            readiness["pending_count"] = int(cast(Any, readiness["pending_count"])) + 1
        elif release.status == "approved":
            readiness["approved_count"] = int(cast(Any, readiness["approved_count"])) + 1
        if release.activated_at:
            previous = readiness["last_activated_at"]
            if previous is None or release.activated_at > previous:
                readiness["last_activated_at"] = release.activated_at
    return readiness


# ---- Routing Analytics Endpoints ----


@admin_router.get("/routing/distribution")
async def routing_distribution(
    hours: int = Query(24, ge=1, le=720),
    user: dict = Depends(_require_admin),
):
    """Route decision distribution — which layers handle which traffic."""
    return await get_routing_distribution(hours=hours)


@admin_router.get("/routing/tiers")
async def routing_tiers(
    hours: int = Query(24, ge=1, le=720),
    user: dict = Depends(_require_admin),
):
    """Query tier (fast/simple/complex/deep) distribution with shadow mode comparison."""
    return await get_routing_tier_distribution(hours=hours)


@admin_router.get("/routing/timeseries")
async def routing_timeseries(
    hours: int = Query(24, ge=1, le=720),
    bucket_minutes: int = Query(60, ge=5, le=1440),
    user: dict = Depends(_require_admin),
):
    """Time-bucketed routing distribution for trend analysis."""
    return await get_routing_timeseries(hours=hours, bucket_minutes=bucket_minutes)


@admin_router.get("/routing/layers")
async def routing_layers(
    hours: int = Query(24, ge=1, le=720),
    user: dict = Depends(_require_admin),
):
    """Per-layer routing statistics."""
    return await get_routing_layer_stats(hours=hours)


@admin_router.get("/routing/confidence")
async def routing_confidence(
    hours: int = Query(24, ge=1, le=720),
    user: dict = Depends(_require_admin),
):
    """Confidence calibration heatmap with drift alerts."""
    return await get_routing_confidence_heatmap(hours=hours)


# ── Unified Observability (ponytail principle) ────────────────────────


@admin_router.get("/observability/summary")
async def observability_summary(
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Unified observability dashboard — single source of truth for all
    operational metrics across Prometheus, Supabase telemetry, cost tracker,
    runtime, cache, and circuit breaker systems."""
    from app.unified_observability import get_observability_summary

    summary = await get_observability_summary(
        cost_tracker=container.cost_tracker, container=container
    )
    data = summary.to_dict()
    budget = await _openrouter_budget_snapshot()
    data.update(budget)
    try:
        report = container.cost_tracker.get_usage_report(days=30)
        data["total_tokens_in"] = report.total_tokens_in
        data["total_tokens_out"] = report.total_tokens_out
        data["total_tokens"] = getattr(
            report, "total_tokens", report.total_tokens_in + report.total_tokens_out
        )
        data["by_model"] = report.by_model
        data["by_provider"] = report.by_provider
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        logger.debug("Cost report enrichment skipped in observability_summary: %s", exc)
    return data


@admin_router.get("/observability/health-check")
async def observability_health_check(
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Quick health check — all deps as booleans."""
    from app.unified_observability import get_observability_summary

    summary = await get_observability_summary(container=container)
    return {
        "healthy": all(
            [
                summary.qdrant_healthy,
                summary.redis_healthy,
                summary.neo4j_healthy,
                summary.circuit_breaker_state != "open",
                summary.process_rss_mb < settings.health_check_max_process_rss_mb,
            ]
        ),
        "qdrant": summary.qdrant_healthy,
        "redis": summary.redis_healthy,
        "memgraph": summary.neo4j_healthy,
        "neo4j": summary.neo4j_healthy,  # Backward-compatible alias
        "circuit_breaker": summary.circuit_breaker_state,
        "memory_mb": summary.process_rss_mb,
    }


@admin_router.get("/cost-breakdown")
async def cost_breakdown(
    tenant_id: Optional[str] = None,
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Combined cost view from CostTracker + live OpenRouter Redis spend ledger.

    Defaults to the all-tenant aggregate (unchanged behaviour) — pass
    ``?tenant_id=`` to scope it, closing the gap where "what does the
    Amma Bhagavan corpus cost us" had no answer without a raw query.
    """
    report = container.cost_tracker.get_usage_report(tenant_id=tenant_id, days=30)
    budget = await _openrouter_budget_snapshot()

    return {
        "tenant_id": tenant_id or "all",
        "total_usd": report.total_cost_usd,
        "total_tokens_in": report.total_tokens_in,
        "total_tokens_out": report.total_tokens_out,
        "total_tokens": getattr(
            report, "total_tokens", report.total_tokens_in + report.total_tokens_out
        ),
        "by_model": report.by_model,
        "by_provider": report.by_provider,
        "unique_users": report.unique_users,
        "unique_sessions": report.unique_sessions,
        **budget,
    }


@admin_router.post("/okf/triage-staging")
async def triage_staging_entries(
    _admin: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Triage staged OKF entries by quality score for review prioritisation."""
    from pathlib import Path

    from services.memory.compiler import score_staged_entry
    from services.memory.okf_store import (
        NON_CONCEPT_FILENAMES,
        RESERVED_FILENAMES,
        STAGING_DIR,
        _parse_frontmatter,
    )

    staging_dir = Path(STAGING_DIR)
    if not staging_dir.exists():
        return {"entries": {}, "counts": {"high": 0, "medium": 0, "low": 0}, "total": 0}

    skip_names = RESERVED_FILENAMES | NON_CONCEPT_FILENAMES | {"README.md"}
    results: dict[str, list[dict[str, Any]]] = {"high": [], "medium": [], "low": []}
    for entry_file in sorted(staging_dir.rglob("*.md")):
        if "_rejected" in entry_file.parts or entry_file.name in skip_names:
            continue
        try:
            content = entry_file.read_text(encoding="utf-8")
            meta, body = _parse_frontmatter(content)
            title = str(meta.get("title") or "").strip() or entry_file.stem
            description = str(meta.get("description") or "").strip()
            source = str(meta.get("source") or meta.get("resource") or "").strip()
            teacher = str(meta.get("teacher") or "").strip()
            entry = {
                "title": title,
                "description": description,
                "body": body,
                "source": source,
                "teacher": teacher,
            }
            score = score_staged_entry(entry)
            tier = "high" if score > 0.7 else "medium" if score > 0.4 else "low"
            results[tier].append(
                {
                    "path": str(entry_file.relative_to(staging_dir)),
                    "title": title,
                    "description": description,
                    "source": source,
                    "teacher": teacher,
                    "score": round(score, 3),
                }
            )
        except Exception as exc:
            logger.warning("Failed to score %s: %s", entry_file, exc)

    return {
        "entries": results,
        "counts": {k: len(v) for k, v in results.items()},
        "total": sum(len(v) for v in results.values()),
    }


@admin_router.get("/qdrant/health")
async def get_qdrant_index_health(
    container: ServiceContainer = Depends(get_container_async),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Qdrant collection health: segment count, fragmentation, optimizer status.

    Read-only — safe to poll. See services/vector_optimizer.py.
    """
    from services.vector_optimizer import VectorIndexOptimizer

    optimizer = VectorIndexOptimizer(container.qdrant)
    return optimizer.get_index_health()


@admin_router.post("/qdrant/optimize")
async def trigger_qdrant_optimization(
    container: ServiceContainer = Depends(get_container_async),
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Trigger Qdrant's built-in segment optimizer on-demand.

    Non-blocking and safe against a live collection per
    services/vector_optimizer.py's own contract — but it is a real write to
    production infrastructure, so it stays admin-triggered rather than
    silently scheduled. Nightly automation is a separate decision.
    """
    from services.vector_optimizer import VectorIndexOptimizer

    optimizer = VectorIndexOptimizer(container.qdrant)
    return await optimizer.run_optimization()


# ---------------------------------------------------------------------------
# Speaker Attribution & Dialogue Review Portal
# ---------------------------------------------------------------------------
class AttributionTriageRequest(BaseModel):
    action: str = Field(
        ..., description="promote_teacher, convert_to_context_header, reject_span, mark_unknown"
    )
    assigned_guru: Optional[str] = None
    interlocutor_role: Optional[str] = None
    notes: Optional[str] = None


class AttributionBatchTriageRequest(BaseModel):
    video_id: str
    action: str
    span_ids: list[str] = Field(default_factory=list)
    notes: Optional[str] = None


def _get_attribution_paths() -> tuple[Path, Path, Path, Path]:
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    conflicts_path = (
        repo_root
        / "audits"
        / "evidence"
        / "public_release_phase4_speaker_conflicts_v2_2026-10-22.jsonl"
    )
    decisions_path = (
        repo_root / "audits" / "evidence" / "FIRST_PERSON_OWNER_DECISIONS_2026-10-22.md"
    )
    transcripts_dir = repo_root / "transcripts"
    certification_path = (
        repo_root / "audits" / "evidence" / "public_release_speaker_certification_2026-10-22.json"
    )
    return conflicts_path, decisions_path, transcripts_dir, certification_path


def _load_speaker_decisions(decisions_path: Path) -> dict[str, str]:
    import json

    if not decisions_path.is_file():
        return {}
    decisions: dict[str, str] = {}
    lines = decisions_path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        if "```json owner-decision" in lines[i]:
            body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            try:
                data = json.loads("\n".join(body))
                if data.get("decision_id") == "b5_speaker_conflict_rows":
                    decisions.update(data.get("rows") or {})
            except (json.JSONDecodeError, ValueError) as exc:
                logger.debug("Non-JSON decision block skipped: %s", exc)
        i += 1
    return decisions


def _load_speaker_metadata(decisions_path: Path) -> dict[str, dict[str, Any]]:
    import json

    if not decisions_path.is_file():
        return {}
    meta: dict[str, dict[str, Any]] = {}
    lines = decisions_path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        if "```json owner-decision" in lines[i]:
            body: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            try:
                data = json.loads("\n".join(body))
                if data.get("decision_id") == "b5_speaker_conflict_rows":
                    raw_meta = data.get("metadata")
                    if isinstance(raw_meta, dict):
                        meta.update(raw_meta)
            except (json.JSONDecodeError, ValueError) as exc:
                logger.debug("Non-JSON decision metadata skipped: %s", exc)
        i += 1
    return meta


def _save_speaker_decisions_batch(
    decisions_path: Path,
    updates: dict[str, str],
    metadata_updates: Optional[dict[str, dict[str, Any]]] = None,
) -> bool:
    """Persist one or more speaker attribution triage decisions and metadata to the decisions file."""
    import json

    try:
        if not decisions_path.is_file():
            decisions_path.parent.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {
                "decision_id": "b5_speaker_conflict_rows",
                "rows": dict(updates),
            }
            if metadata_updates:
                payload["metadata"] = dict(metadata_updates)
            content = (
                "# First-person owner decisions\n\n"
                "```json owner-decision\n" + json.dumps(payload, indent=2) + "\n```\n"
            )
            decisions_path.write_text(content, encoding="utf-8")
            return True

        text = decisions_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        i = 0
        start_idx = None
        end_idx = None
        data = None

        while i < len(lines):
            if "```json owner-decision" in lines[i]:
                block_start = i + 1
                body: list[str] = []
                j = block_start
                while j < len(lines) and not lines[j].strip().startswith("```"):
                    body.append(lines[j])
                    j += 1
                try:
                    parsed = json.loads("\n".join(body))
                    if parsed.get("decision_id") == "b5_speaker_conflict_rows":
                        start_idx = block_start
                        end_idx = j
                        data = parsed
                        break
                except (json.JSONDecodeError, ValueError) as exc:
                    logger.debug("Non-JSON block skipped during speaker decision save: %s", exc)
                i = j
            i += 1

        if data is not None and start_idx is not None and end_idx is not None:
            rows = data.setdefault("rows", {})
            rows.update(updates)
            if metadata_updates:
                meta = data.setdefault("metadata", {})
                meta.update(metadata_updates)
            new_json_lines = json.dumps(data, indent=2).splitlines()
            new_lines = lines[:start_idx] + new_json_lines + lines[end_idx:]
            decisions_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            return True
        else:
            payload = {
                "decision_id": "b5_speaker_conflict_rows",
                "rows": dict(updates),
            }
            if metadata_updates:
                payload["metadata"] = dict(metadata_updates)
            block = [
                "",
                "```json owner-decision",
                json.dumps(payload, indent=2),
                "```",
                "",
            ]
            decisions_path.write_text(text + "\n" + "\n".join(block), encoding="utf-8")
            return True
    except Exception as exc:
        logger.error("Failed to persist speaker decision to %s: %s", decisions_path, exc)
        return False


def _save_speaker_decision(
    decisions_path: Path,
    span_id: str,
    decision_value: str,
    metadata: Optional[dict[str, Any]] = None,
) -> bool:
    """Persist a speaker attribution triage decision to the decisions file."""
    return _save_speaker_decisions_batch(
        decisions_path,
        {span_id: decision_value},
        {span_id: metadata} if metadata else None,
    )


@admin_router.get("/attribution/queue")
async def get_attribution_queue(
    user: dict = Depends(_require_admin),
) -> list[dict[str, Any]]:
    """List videos with speaker conflicts, joint dialogue, or attendee speech."""
    import json

    conflicts_path, decisions_path, transcripts_dir, _ = _get_attribution_paths()
    if not conflicts_path.is_file():
        return []

    recorded_decisions = _load_speaker_decisions(decisions_path)
    rows = [
        json.loads(line)
        for line in conflicts_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(r.get("video_id", "unknown"), []).append(r)

    queue = []
    for vid, vrows in grouped.items():
        sample = vrows[0]
        # Title from transcript if available
        title = vid
        t_file = transcripts_dir / f"{vid}.md"
        if t_file.is_file():
            for line in t_file.read_text(encoding="utf-8").splitlines()[:5]:
                if line.startswith("# "):
                    title = line.replace("# ", "").strip()
                    break

        # Categorize
        third_party_count = sum(
            1 for r in vrows if r.get("cosine", 0) < 0.15 and r.get("margin", 0) < 0.25
        )
        crossover_count = sum(
            1 for r in vrows if r.get("cosine", 0) >= 0.50 and r.get("margin", 0) >= 0.35
        )
        ambient_count = len(vrows) - third_party_count - crossover_count

        # Check resolution status
        decided_count = sum(
            1
            for r in vrows
            if recorded_decisions.get(r.get("source_span_id", ""))
            in ("reject_span", "mark_unknown", "accept_guru_label")
        )
        status = "reviewed" if decided_count == len(vrows) else "pending_review"

        queue.append(
            {
                "video_id": vid,
                "title": title,
                "youtube_url": f"https://www.youtube.com/watch?v={vid}",
                "corpus_teacher": sample.get("corpus_teacher_label", "unknown"),
                "total_conflicts": len(vrows),
                "crossover_count": crossover_count,
                "third_party_count": third_party_count,
                "ambient_count": ambient_count,
                "decided_count": decided_count,
                "status": status,
            }
        )

    return sorted(queue, key=lambda x: x["total_conflicts"], reverse=True)


@admin_router.get("/attribution/video/{video_id}")
async def get_attribution_video_detail(
    video_id: str,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Get detailed turn-by-turn speaker attribution for a specific video."""
    import json

    conflicts_path, decisions_path, transcripts_dir, _ = _get_attribution_paths()
    if not conflicts_path.is_file():
        raise HTTPException(status_code=404, detail="Attribution data not found")

    recorded_decisions = _load_speaker_decisions(decisions_path)
    recorded_metadata = _load_speaker_metadata(decisions_path)
    rows = [
        json.loads(line)
        for line in conflicts_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    vrows = [r for r in rows if r.get("video_id") == video_id]
    if not vrows:
        raise HTTPException(status_code=404, detail=f"No attribution records for video {video_id}")

    title = video_id
    t_file = transcripts_dir / f"{video_id}.md"
    if t_file.is_file():
        for line in t_file.read_text(encoding="utf-8").splitlines()[:5]:
            if line.startswith("# "):
                title = line.replace("# ", "").strip()
                break

    turns = []
    for r in vrows:
        sid = r.get("source_span_id", "")
        cos = r.get("cosine", 0.0)
        mar = r.get("margin", 0.0)
        curr_decision = recorded_decisions.get(sid, "pending")
        span_meta = recorded_metadata.get(sid) or {}

        # Category
        if cos < 0.15 and mar < 0.25:
            cat = "third_party"
            default_role = (
                "devotee_testimonial"
                if "Mary" in r.get("text", "") or "testimonial" in title.lower()
                else "guest_speaker"
            )
        elif cos >= 0.50 and mar >= 0.35:
            cat = "crossover"
            default_role = "teacher"
        else:
            cat = "ambient"
            default_role = "ambient"

        turns.append(
            {
                "span_id": sid,
                "audio_start_ms": r.get("audio_start_ms", 0),
                "audio_end_ms": r.get("audio_end_ms", 0),
                "slice_duration_ms": r.get("audio_slice_duration_ms", 0),
                "file_duration_ms": r.get("audio_file_duration_ms", 0),
                "youtube_url": f"https://www.youtube.com/watch?v={video_id}&t={int(r.get('audio_start_ms', 0) / 1000)}s",
                "text": r.get("text", ""),
                "corpus_teacher": r.get("corpus_teacher_label", ""),
                "predicted_guru": r.get("predicted_guru", ""),
                "assigned_guru": span_meta.get("assigned_guru"),
                "cosine": cos,
                "margin": mar,
                "category": cat,
                "dialogue_role": span_meta.get("interlocutor_role") or default_role,
                "decision": curr_decision,
                "audio_sha256": r.get("audio_sha256", ""),
            }
        )

    # Sort chronologically by start timestamp
    turns.sort(key=lambda t: t["audio_start_ms"])

    return {
        "video_id": video_id,
        "title": title,
        "youtube_url": f"https://www.youtube.com/watch?v={video_id}",
        "corpus_teacher": vrows[0].get("corpus_teacher_label", ""),
        "total_spans": len(turns),
        "turns": turns,
    }


@admin_router.post("/attribution/span/{span_id}/triage")
async def triage_attribution_span(
    span_id: str,
    payload: AttributionTriageRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Triage a specific speaker attribution span."""
    valid_actions = {"promote_teacher", "convert_to_context_header", "reject_span", "mark_unknown"}
    if payload.action not in valid_actions:
        raise HTTPException(
            status_code=400, detail=f"Invalid action {payload.action}. Allowed: {valid_actions}"
        )

    # Map action to decision enum
    decision_map = {
        "promote_teacher": "accept_guru_label",
        "convert_to_context_header": "mark_unknown",
        "reject_span": "reject_span",
        "mark_unknown": "mark_unknown",
    }
    decision_value = decision_map[payload.action]

    logger.info(
        "Admin %s triaged span %s: action=%s, decision=%s, role=%s",
        sanitize_log_input(user.get("id")),
        sanitize_log_input(span_id),
        sanitize_log_input(payload.action),
        sanitize_log_input(decision_value),
        sanitize_log_input(payload.interlocutor_role or ""),
    )

    _, decisions_path, _, _ = _get_attribution_paths()
    span_meta = {
        "action": payload.action,
        "assigned_guru": payload.assigned_guru,
        "interlocutor_role": payload.interlocutor_role,
        "notes": payload.notes,
        "updated_by": str(user.get("id") or ""),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    persisted = _save_speaker_decision(decisions_path, span_id, decision_value, metadata=span_meta)

    return {
        "ok": True,
        "span_id": span_id,
        "action": payload.action,
        "decision": decision_value,
        "assigned_guru": payload.assigned_guru,
        "interlocutor_role": payload.interlocutor_role,
        "persisted": persisted,
        "message": (
            f"Span {span_id[:8]} decision persisted as {payload.action} ({decision_value})."
            if persisted
            else (
                f"Span {span_id[:8]} decision logged as {payload.action} ({decision_value}); "
                "NOT applied to the corpus."
            )
        ),
    }


@admin_router.post("/attribution/video/{video_id}/batch-triage")
async def batch_triage_video(
    video_id: str,
    payload: AttributionBatchTriageRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """Apply and persist batch triage across spans of a video."""
    action_to_decision = {
        "reject_devotees": "reject_span",
        "reject_all_devotees": "reject_span",
        "reject_span": "reject_span",
        "flag_crossovers": "accept_guru_label",
        "promote_teacher": "accept_guru_label",
        "accept_guru_label": "accept_guru_label",
        "convert_to_context_header": "mark_unknown",
        "mark_unknown": "mark_unknown",
    }
    decision_value = action_to_decision.get(payload.action, "mark_unknown")
    _, decisions_path, _, _ = _get_attribution_paths()
    now_iso = datetime.now(UTC).isoformat()
    actor = str(user.get("id") or "")
    updates = {sid: decision_value for sid in payload.span_ids if sid}
    meta_updates = {
        sid: {
            "action": payload.action,
            "interlocutor_role": (
                "devotee_testimonial" if decision_value == "reject_span" else "teacher"
            ),
            "notes": payload.notes,
            "updated_by": actor,
            "updated_at": now_iso,
        }
        for sid in updates
    }
    persisted = (
        _save_speaker_decisions_batch(decisions_path, updates, meta_updates) if updates else True
    )

    logger.info(
        "Admin %s batch triaged video %s: action=%s (decision=%s) for %d spans (persisted=%s)",
        sanitize_log_input(user.get("id")),
        sanitize_log_input(video_id),
        sanitize_log_input(payload.action),
        sanitize_log_input(decision_value),
        len(updates),
        persisted,
    )
    return {
        "ok": True,
        "video_id": video_id,
        "action": payload.action,
        "decision": decision_value,
        "affected_spans_count": len(updates),
        "persisted": persisted,
        "message": (
            f"Batch action {payload.action} ({decision_value}) persisted for {len(updates)} spans in video {video_id}."
            if persisted
            else (
                f"Batch action {payload.action} for {len(updates)} spans in video "
                f"{video_id} logged; NOT applied to the corpus."
            )
        ),
    }


@admin_router.get("/corpus/provenance/{point_id}")
async def get_corpus_provenance(
    point_id: str,
    user: dict = Depends(_require_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Admin Provenance API (DE-2.4).

    Retrieves the point from Qdrant by point_id (via container.qdrant_client.retrieve or scroll).
    Returns browser-safe JSON dictionary with:
    point_id, source_url, source_release_version, content_checksum, embedding_model,
    embedding_dimension, chunker_version, gate_verdict, gate_reason, asr_method,
    align_method, rights_status, parent_id, parent_id_scheme, created_at / ingested_at.
    Returns 404 if point is not found.
    """
    qdrant_client = getattr(container, "qdrant_client", None)
    if qdrant_client is None and hasattr(container, "qdrant"):
        qdrant_client = getattr(container.qdrant, "_client", None) or getattr(
            container.qdrant, "client", None
        )

    if qdrant_client is None:
        raise HTTPException(status_code=503, detail="Vector store unavailable")

    answered = 0  # lookups that got a Qdrant reply (empty or not), vs. raised

    async def _lookup(collection: str) -> Any:
        nonlocal answered
        points = None
        if hasattr(qdrant_client, "retrieve"):
            try:
                res = await asyncio.to_thread(
                    qdrant_client.retrieve,
                    collection_name=collection,
                    ids=[point_id],
                    with_payload=True,
                )
                answered += 1
                if res:
                    points = res
            except Exception as e:
                logger.warning("qdrant_client.retrieve(str) failed on %s: %s", collection, e)

            if not points and point_id.isdigit():
                try:
                    res = await asyncio.to_thread(
                        qdrant_client.retrieve,
                        collection_name=collection,
                        ids=[int(point_id)],
                        with_payload=True,
                    )
                    answered += 1
                    if res:
                        points = res
                except Exception as e:
                    logger.warning("qdrant_client.retrieve(int) failed on %s: %s", collection, e)

        if not points and hasattr(qdrant_client, "scroll"):
            from qdrant_client.http.models import FieldCondition, Filter, MatchValue

            try:
                scroll_res = await asyncio.to_thread(
                    qdrant_client.scroll,
                    collection_name=collection,
                    scroll_filter=Filter(
                        must=[FieldCondition(key="point_id", match=MatchValue(value=point_id))]
                    ),
                    limit=1,
                    with_payload=True,
                )
                scroll_pts = scroll_res[0] if isinstance(scroll_res, tuple) else scroll_res
                answered += 1
                if scroll_pts:
                    points = scroll_pts
            except Exception as e:
                logger.warning("qdrant_client.scroll failed on %s: %s", collection, e)
        return points

    # A point lives in the chat corpus OR in a first-person store. Reading only
    # `qdrant_collection` made every first-person point (the ones served to
    # seekers) a 404 and hid its provenance.
    collections: list[str] = []
    for name in (
        getattr(settings, "qdrant_collection", "spiritual_wisdom_contextual"),
        getattr(settings, "first_person_context_collection", ""),
        getattr(settings, "first_person_collection", ""),
    ):
        if name and name not in collections:
            collections.append(name)

    points = None
    for collection in collections:
        points = await _lookup(collection)
        if points:
            break

    if not points and not answered:
        # Every lookup raised: Qdrant is unreachable, which is not "no such point".
        raise HTTPException(status_code=503, detail="Vector store unavailable")
    if not points:
        raise HTTPException(status_code=404, detail=f"Corpus point '{point_id}' not found")

    point = points[0]
    payload = getattr(point, "payload", {}) or (
        point.get("payload", {}) if isinstance(point, dict) else {}
    )
    stored_id = str(getattr(point, "id", None) or payload.get("point_id") or point_id)

    return {
        "point_id": stored_id,
        "source_url": payload.get("source_url"),
        "source_release_version": payload.get("source_release_version"),
        "content_checksum": payload.get("content_checksum"),
        "embedding_model": payload.get("embedding_model"),
        "embedding_dimension": payload.get("embedding_dimension"),
        "chunker_version": payload.get("chunker_version"),
        "gate_verdict": payload.get("gate_verdict"),
        "gate_reason": payload.get("gate_reason"),
        "asr_method": payload.get("asr_method"),
        "align_method": payload.get("align_method"),
        "rights_status": payload.get("rights_status") or payload.get("domain_rights_status"),
        "parent_id": payload.get("parent_id"),
        "parent_id_scheme": payload.get("parent_id_scheme"),
        "created_at": payload.get("created_at") or payload.get("ingested_at"),
        "ingested_at": payload.get("ingested_at") or payload.get("created_at"),
        "audio_start_ms": payload.get("audio_start_ms") or payload.get("start_ms"),
        "audio_end_ms": payload.get("audio_end_ms") or payload.get("end_ms"),
        "speaker": payload.get("speaker") or payload.get("guru_id"),
    }
