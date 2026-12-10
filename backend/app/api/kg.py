"""
Knowledge-graph query endpoint (Neosemantics-backed).

n10s 5.x removed the `n10s.sparql` procedure — SPARQL is no longer shipped with
the plugin. This endpoint therefore accepts a SPARQL-shaped request but executes
it as a read-only Cypher passthrough over the Neo4j graph, optionally leveraging
n10s.inference.* functions for OWL/RDFS inference at query time.

POST /api/kg/sparql
  body: { "query": "<SPARQL or Cypher string>", "inference": false }

If `query` starts with "CYPHER:" it is run verbatim as a read-only Cypher query.
Otherwise (SPARQL or plain Cypher) it is treated as Cypher and run read-only.
All queries run in a read transaction; writes are rejected by the driver.

Inference: when `inference=true`, the endpoint also runs
`CALL n10s.inference.nodesLabelled(...)` patterns — see _INFERRED_LABELS below.
For now this is a stub that documents the inference hook; full SPARQL→Cypher
translation is out of scope (YAGNI).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.dependencies import get_container
from app.language_utils import guardrail_text_for
from app.sanitization import sanitize_log_input
from app.security_utils import TTLRateLimiter
from domain.spiritual_ontology import ONTOLOGY_VERSION, SEED_CONCEPTS, SEED_RELATIONS
from services.auth_service import (  # auth guard
    get_current_user_from_supabase,
    get_optional_user,
    require_aal2,
)
from services.ontology_exporter import OntologyExporter
from services.personalization.restore_fence import require_restore_replay_complete
from services.tenant_context import (
    TenantContext,
    TenantScopeError,
    get_tenant_id_from_user,
    require_tenant_id_from_user,
)

logger = logging.getLogger(__name__)

# Own small pool for the public subgraph scan. asyncio's default executor is the pool the
# start_railway.py executor canary watches (and every to_thread caller shares); a burst of slow
# CONTAINS scans there could starve it, the incident class the health route's own pool avoids.
_KG_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kg-subgraph")

# Bounded admission control for Neo4j read queries.
# Limits concurrent residual work when asyncio.wait_for times out
# (the underlying sync driver thread continues running; this semaphore
# caps total in-flight queries to prevent unbounded thread pool growth).
_KG_QUERY_SEMAPHORE = asyncio.Semaphore(10)

router = APIRouter(tags=["kg"])

# Bounded admission control: limit concurrent Neo4j query threads to prevent
# unbounded residual work when asyncio.wait_for times out. The inner thread
# (neo4j sync driver) continues executing after timeout; this semaphore
# caps the total in-flight queries to settings.kg_max_concurrent_queries
# (default 10) to bound resource consumption.
_KG_QUERY_SEMAPHORE = asyncio.Semaphore(getattr(settings, "kg_max_concurrent_queries", 10))


def _node_source_ref(node: dict) -> dict[str, str] | None:
    """Pass through a well-formed {kind, id} source; anything else is unavailable."""
    ref = node.get("source_ref")
    if not isinstance(ref, dict):
        return None
    kind, ref_id = ref.get("kind"), ref.get("id")
    if isinstance(kind, str) and isinstance(ref_id, str) and kind and ref_id:
        return {"kind": kind, "id": ref_id}
    return None


_KG_SUBGRAPH_RATE_LIMITER = TTLRateLimiter(ttl=60.0, max_requests=30)

# Node labels holding per-seeker data. Neo4j is a single database shared by the
# public doctrine graph and private memory/provenance nodes, so any anonymous
# traversal must exclude these explicitly.
#
# GlobalMemory holds memory `content`/`insight`; User links a person to them;
# SeekerTurn carries session_id/user_id_hash/prompt_hash. The subgraph scan was
# unlabelled `MATCH (n)` and only failed to return memories because
# GlobalMemory happens not to carry `entity_id` — one extractor change away
# from an anonymous dump of other seekers' private text.
#
# Add any new per-user node label here.
PRIVATE_GRAPH_LABELS = frozenset({"User", "GlobalMemory", "SeekerTurn"})


_COMMENT_RE = re.compile(r"//[^\r\n]*|/\*[^*]*\*+(?:[^/*][^*]*\*+)*", re.S)
_WS_RE = re.compile(r"\s+")

# Word-boundary denylist, checked against every token in the WHOLE normalized
# query (not just a literal substring search), so a write smuggled inside e.g.
# FOREACH still gets caught. Comments are stripped and whitespace collapsed
# first, so 'SET\t' / 'SE/**/T' normalize to a plain 'SET' token and can't
# dodge this the way the old uppercased-substring check could be dodged.
_WRITE_TOKENS = {
    "CREATE",
    "MERGE",
    "SET",
    "DELETE",
    "DETACH",
    "REMOVE",
    "DROP",
    "CALL",
    "LOAD",
    "PERIODIC",
    "COMMIT",
    "START",
    "FOREACH",
}

# Read-only CALL subprocedures this endpoint explicitly allows: schema
# inspection plus the n10s inference hook documented above.
_ALLOWED_CALLS = re.compile(
    r"^CALL\s+(?:db\.(?:labels|relationshiptypes|propertykeys|schema\.visualization|"
    r"indexes|constraints)|n10s\.inference\.\w+)\s*\(",
    re.I,
)


def _normalize(query: str) -> str:
    """Strip Cypher comments and collapse whitespace runs to one space."""
    no_comments = _COMMENT_RE.sub(" ", query)
    return _WS_RE.sub(" ", no_comments).strip()


_CALL_KW_RE = re.compile(r"\bCALL\b", re.I)


def _find_call_tokens(query: str) -> list[int]:
    """Return start positions of actual Cypher CALL keywords,
    skipping occurrences inside single/double-quoted strings
    and backtick-delimited identifiers."""
    positions: list[int] = []
    i = 0
    while i < len(query):
        if query[i] in ("'", '"'):
            quote = query[i]
            i += 1
            while i < len(query) and query[i] != quote:
                if query[i] == "\\":
                    i += 1
                i += 1
            i += 1
        elif query[i] == "`":
            i += 1
            while i < len(query) and query[i] != "`":
                if query[i] == "\\":
                    i += 1
                i += 1
            i += 1
        elif query[i : i + 4].upper() == "CALL" and (
            i + 4 >= len(query) or not query[i + 4].isalnum() or query[i + 4] == "_"
        ):
            positions.append(i)
            i += 4
        else:
            i += 1
    return positions


def _assert_read_only(normalized: str) -> None:
    tokens = set(_WS_RE.split(normalized.upper()))
    bad = tokens & _WRITE_TOKENS
    if "CALL" in bad:
        call_positions = _find_call_tokens(normalized)
        if call_positions:
            all_allowed = True
            for pos in call_positions:
                rest = normalized[pos:]
                if not _ALLOWED_CALLS.match(rest):
                    all_allowed = False
                    break
            if all_allowed:
                bad.discard("CALL")
        else:
            bad.discard("CALL")
    if bad:
        raise HTTPException(
            status_code=400,
            detail=f"Read-only endpoint. Disallowed token(s): {', '.join(sorted(bad))}",
        )


class SparqlRequest(BaseModel):
    query: str = Field(
        ...,
        min_length=1,
        max_length=settings.kg_max_query_len,
        description="SPARQL or Cypher query string (read-only)",
    )
    inference: bool = Field(
        False,
        description="If true, also invoke n10s.inference.nodesLabelled for inferred labels.",
    )
    limit: int = Field(100, ge=1, le=1000)


class SparqlResponse(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    count: int
    inference: bool
    note: str | None = None


def _is_admin_user(user: Any) -> bool:
    if isinstance(user, dict):
        if user.get("is_superuser") or user.get("is_admin"):
            return True
        roles = user.get("roles") or (user.get("app_metadata") or {}).get("roles") or []
        return isinstance(roles, (list, tuple)) and "admin" in roles
    return bool(getattr(user, "is_superuser", False) or getattr(user, "is_admin", False))


def _is_authenticated_user(user: Any) -> bool:
    if not isinstance(user, dict):
        uid = getattr(user, "id", None)
        is_anon = getattr(user, "is_anonymous", False)
        return bool(uid) and uid != "anonymous" and not is_anon
    uid = user.get("id")
    return bool(uid) and uid != "anonymous" and not user.get("is_anonymous")


def _require_admin(user: Any) -> None:
    """Raise 403 unless the caller is an admin/superuser."""
    if not _is_admin_user(user):
        raise HTTPException(status_code=403, detail="Admin role required.")


def _kg_governed_or_enforced() -> bool:
    guard_mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    governed_col = (getattr(settings, "canonical_evidence_collection", None) or "").strip()
    return guard_mode == "enforce" or bool(governed_col)


def _require_admin_kg_tenant(user: Any) -> str | None:
    """Fail closed for global-admin graph queries lacking a tenant claim in governed/enforced scope (OPEN-ENG-07)."""
    if not _kg_governed_or_enforced():
        return (
            get_tenant_id_from_user(user) if isinstance(user, dict) else settings.default_tenant_id
        )
    user_dict = user if isinstance(user, dict) else getattr(user, "__dict__", None)
    try:
        return require_tenant_id_from_user(user_dict)
    except TenantScopeError as exc:
        raise HTTPException(
            status_code=403,
            detail="Explicit tenant_id claim required for admin graph queries.",
        ) from exc


PLATFORM_OPERATOR_ROLE = "platform_operator"


def _require_platform_operator_for_raw_graph(user: Any, surface: str) -> None:
    """Arbitrary-Cypher / unscoped graph reads need a separately audited operator role.

    Why: the sparql endpoint runs caller-supplied Cypher that cannot be rewritten to carry a
    tenant predicate, and the ontology export reads Concept/Practice/Teacher nodes with no
    tenant filter. A tenant claim alone therefore does NOT confine either to one tenant's
    subgraph (cross-tenant read). In governed/enforced scope we fail closed for everyone
    except an explicit ``platform_operator`` role; every use is logged at WARNING.
    Outside governed/enforced scope (single-tenant/dev) behaviour is unchanged.
    """
    if not _kg_governed_or_enforced():
        return
    d = user if isinstance(user, dict) else getattr(user, "__dict__", {})
    roles = d.get("roles") or (d.get("app_metadata") or {}).get("roles") or []
    if isinstance(roles, (list, tuple)) and PLATFORM_OPERATOR_ROLE in roles:
        logger.warning(
            "kg_platform_operator_access surface=%s user=%s",
            surface,
            sanitize_log_input(str(d.get("id", "?"))),
        )
        return
    raise HTTPException(
        status_code=403,
        detail="Unscoped graph access requires the platform_operator role.",
    )


@router.post("/kg/sparql", response_model=SparqlResponse)
async def kg_sparql(req: SparqlRequest, user=Depends(require_aal2)) -> SparqlResponse:
    """Forward a (read-only) graph query to Neo4j via n10s.

    n10s 5.x has no SPARQL engine; the query is executed as read-only Cypher.
    Prefix with `CYPHER:` to make intent explicit. Writes are rejected — both
    by the token-boundary guard below and, in case that guard is ever
    bypassed, by the server itself: the query runs inside
    `session.execute_read`, a Neo4j-enforced read-only transaction, not a
    plain auto-commit `session.run`.
    """
    _require_admin(user)
    _require_admin_kg_tenant(user)
    _require_platform_operator_for_raw_graph(user, "kg_sparql")

    raw_query = req.query.strip()
    if not raw_query:
        raise HTTPException(status_code=400, detail="Empty query.")

    guardrails = getattr(get_container(), "guardrails", None)
    if guardrails is not None:
        # CRIT-5: an admin is still a user; a Devanagari/Tamil SPARQL/Cypher
        # query would silently bypass the EN injection regexes without this.
        # Flag-gated: multilingual_guardrails=False restores the old raw-text scan.
        translation = getattr(get_container(), "translation", None)
        if settings.multilingual_guardrails:
            gr_text = await guardrail_text_for(raw_query, translation, preferred_lang="en")
        else:
            gr_text = raw_query
        gr_result = await guardrails.check_input(gr_text)
        if gr_result.get("blocked"):
            raise HTTPException(
                status_code=400,
                detail=f"Query blocked by guardrail: {gr_result.get('reason', 'unknown')}",
            )

    query = raw_query
    if query.upper().startswith("CYPHER:"):
        query = query[len("CYPHER:") :].strip()
        if not query:
            raise HTTPException(status_code=400, detail="Empty query after CYPHER: prefix.")

    normalized = _normalize(query)
    if not normalized:
        raise HTTPException(status_code=400, detail="Empty query after normalization.")
    _assert_read_only(normalized)

    container = get_container()
    driver = container.neo4j_driver
    if driver is None:
        raise HTTPException(status_code=503, detail="Neo4j driver unavailable.")

    import asyncio

    import neo4j

    timeout_s = settings.kg_query_timeout_s
    db_timeout_s = max(0.5, timeout_s - 0.5)

    def _run() -> tuple[list[str], list[dict[str, Any]]]:
        # Why unit_of_work: a neo4j.Query(timeout=...) is only valid for session.run; inside
        # execute_read the driver raises "Query object is only supported for session.run"
        # (seen on a real Memgraph/Bolt driver), so the DB-side timeout rides on the
        # transaction function instead.
        @neo4j.unit_of_work(timeout=db_timeout_s)
        def _read(tx):
            result = tx.run(normalized)
            recs = []
            for rec in result:
                recs.append(rec)
                if len(recs) >= req.limit:
                    break
            cols = list(recs[0].keys()) if recs else []
            return cols, [{k: rec.get(k) for k in cols} for rec in recs]

        with driver.session() as session:
            return session.execute_read(_read)

    uid = user.get("id") if isinstance(user, dict) else getattr(user, "id", "?")
    started = time.monotonic()
    try:
        async with _KG_QUERY_SEMAPHORE:
            columns, rows = await asyncio.wait_for(asyncio.to_thread(_run), timeout=timeout_s)
    except TimeoutError:
        logger.warning(
            "kg/sparql query timed out (>%.0fs) user=%s", timeout_s, sanitize_log_input(str(uid))
        )
        raise HTTPException(status_code=504, detail="Query timed out.")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("kg/sparql query failed: %s", exc)
        raise HTTPException(
            status_code=400, detail="Query execution failed. Check syntax and try again."
        )

    logger.info(
        "kg_audit user=%s len=%d rows=%d ms=%.0f query=%s",
        sanitize_log_input(str(uid)),
        len(normalized),
        len(rows),
        (time.monotonic() - started) * 1000,
        sanitize_log_input(normalized[:300]),
    )

    # Inference hook: when requested, document that n10s.inference.nodesLabelled
    # is available to expand label sets. Full integration is out of scope (YAGNI).
    note = "Executed as read-only Cypher (n10s 5.x has no SPARQL engine)."
    if req.inference:
        note = (
            "Executed as read-only Cypher. n10s.inference.nodesLabelled/<label> "
            "available for OWL/RDFS class inference — append to the Cypher query "
            "to expand results with inferred labels."
        )

    return SparqlResponse(
        columns=columns, rows=rows, count=len(rows), inference=req.inference, note=note
    )


# ── E6.5: query-driven subgraph for the KG visualizer ──────────────────────────


class KGNode(BaseModel):
    id: str
    label: str
    type: str
    teacher: str | None = None
    state_category: str | None = None
    content_preview: str | None = None
    # Provenance of a Memory / NotebookItem node; None means "source unavailable".
    source_ref: dict[str, str] | None = None
    # Additive: how many duplicate records were merged into this node, and the
    # newest record time (ISO string) used for recent-first ordering.
    merged_count: int = 1
    created_at: str | None = None


class KGEdge(BaseModel):
    source: str
    target: str
    label: str | None = None


class SubgraphResponse(BaseModel):
    nodes: list[KGNode]
    edges: list[KGEdge]
    query: str
    count: int
    # Why a payload flag instead of a status code: an empty node list is a legitimate
    # answer ("this seeker has no personal graph yet") and a backend failure used to
    # return the exact same body, so the client rendered an infrastructure outage as
    # "no concepts found". The status stays 200 — the graph is optional enrichment, not
    # the request itself — and the degradation is carried beside the data it invalidates.
    degraded: bool = False
    # "timeout" | "upstream_error" | "unavailable" | "malformed"; None when not degraded.
    degraded_reason: str | None = None


# Structural/generic Neo4j labels every LightRAG-written node carries
# regardless of content — never a teacher name or a meaningful concept type.
_GENERIC_LABELS = {"base", "entity", "__entity__", "node", "document", "chunk"}


def _teacher_from_labels(labels: list[str] | None) -> str | None:
    """Best-effort: surface a teacher/tradition tag from Neo4j labels.
    LightRAG nodes are labelled by source chunk; we look for known teacher markers."""
    if not labels:
        return None
    joined = " ".join(labels).lower()
    if "krishnamurti" in joined:
        return "Sri Krishnaji"
    for key in ("preethaji", "krishnaji", "ekam", "buddha", "osho"):
        if key in joined:
            return key.capitalize()
    # No recognized teacher marker: only ever surface a real label as the
    # "teacher" if it's not one of the generic structural ones every node
    # carries — otherwise a plain-vanilla node reports its own scaffolding
    # (e.g. "base") as if it were a teacher attribution.
    non_generic = [label for label in labels if label.lower() not in _GENERIC_LABELS]
    return non_generic[0] if non_generic else None


def _type_from_labels(labels: list[str] | None) -> str:
    if not labels:
        return "Concept"
    for label in labels:
        if label.lower() not in _GENERIC_LABELS:
            return label
    return labels[0] if labels else "Concept"


_KG_SUBGRAPH_RATE_LIMITER = TTLRateLimiter(ttl=60.0, max_requests=30)
_KG_PERSONAL_RATE_LIMITER = TTLRateLimiter(ttl=60.0, max_requests=15)


# Personal graph only: the public /kg/subgraph and ontology routes stay unfenced.
@router.get(
    "/kg/personal-subgraph",
    response_model=SubgraphResponse,
    dependencies=[Depends(require_restore_replay_complete)],
)
async def kg_personal_subgraph(
    request: Request,
    query: str = Query("", max_length=200),
    limit: int = Query(50, ge=1, le=100),
    user: dict = Depends(get_current_user_from_supabase),
) -> SubgraphResponse:
    """Return a personal knowledge graph for the authenticated user.

    Uses ``memory_service_v2.build_personal_knowledge_graph(view="personal")``
    which combines user memories, ontology concepts, and their relationships.
    Anonymous users receive an empty graph (no personal data available).

    A failure is not an empty answer: an unwired service, a timeout, a raised
    exception, or a malformed result returns an empty graph with ``degraded=True``
    and a ``degraded_reason``, so the client never presents an outage as "you have
    no concepts yet". ``degraded=False`` on an empty list means the graph is genuinely
    empty.
    """
    remote_addr = request.client.host if request.client else None
    uid = user.get("id") if isinstance(user, dict) else getattr(user, "id", "anon")
    limit_key = f"kg_personal:{uid or remote_addr or 'anon'}"
    if not _KG_PERSONAL_RATE_LIMITER.is_allowed(limit_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Try again later.")

    is_anonymous = (
        user.get("is_anonymous") if isinstance(user, dict) else getattr(user, "is_anonymous", False)
    )
    if not uid or uid == "anonymous" or is_anonymous:
        # A real answer, not a degradation: an anonymous caller genuinely has no personal graph.
        return SubgraphResponse(nodes=[], edges=[], query="", count=0)

    container = get_container()
    memory_svc = getattr(container, "memory_service", None)
    if memory_svc is None:
        return SubgraphResponse(
            nodes=[],
            edges=[],
            query="",
            count=0,
            degraded=True,
            degraded_reason="unavailable",
        )

    try:
        import asyncio

        with TenantContext.scope(
            get_tenant_id_from_user(user),
            email=(user.get("email") or "") if isinstance(user, dict) else "",
            user_id=uid or "",
        ):
            result = await asyncio.wait_for(
                memory_svc.build_personal_knowledge_graph(
                    uid, view="personal", limit=limit, query=query.strip()
                ),
                timeout=15.0,
            )
    except TimeoutError:
        logger.warning("kg/personal-subgraph timed out for user=%s", sanitize_log_input(str(uid)))
        return SubgraphResponse(
            nodes=[],
            edges=[],
            query="",
            count=0,
            degraded=True,
            degraded_reason="timeout",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "kg/personal-subgraph failed for user=%s: %s", sanitize_log_input(str(uid)), exc
        )
        return SubgraphResponse(
            nodes=[],
            edges=[],
            query="",
            count=0,
            degraded=True,
            degraded_reason="upstream_error",
        )

    if not isinstance(result, dict):
        return SubgraphResponse(
            nodes=[],
            edges=[],
            query="",
            count=0,
            degraded=True,
            degraded_reason="malformed",
        )

    raw_nodes = result.get("nodes", [])
    raw_edges = result.get("edges", [])

    nodes: list[KGNode] = []
    for n in raw_nodes:
        nodes.append(
            KGNode(
                id=str(n.get("id", "")),
                label=str(n.get("label", "")),
                type=str(n.get("type", "Concept")),
                teacher=n.get("teacher"),
                state_category=n.get("state_category"),
                content_preview=(str(n.get("content") or "")[:320] if n.get("content") else None),
                source_ref=_node_source_ref(n),
                merged_count=int(n.get("merged_count") or 1),
                created_at=(str(n["created_at"]) if n.get("created_at") else None),
            )
        )

    edges: list[KGEdge] = []
    for e in raw_edges:
        edges.append(
            KGEdge(
                source=str(e.get("source", "")),
                target=str(e.get("target", "")),
                label=e.get("type") or e.get("label"),
            )
        )

    return SubgraphResponse(
        nodes=nodes,
        edges=edges,
        query=query.strip(),
        count=len(nodes),
    )


@router.get("/kg/subgraph", response_model=SubgraphResponse)
async def kg_subgraph(
    request: Request,
    query: str = Query(
        ..., min_length=1, description="Concept or keyword to center the subgraph on"
    ),
    limit: int = Query(20, ge=1, le=100),
    corpus_id: str | None = Query(None, max_length=128),
    tenant_id: str | None = Query(None, max_length=128),
    user: dict = Depends(get_optional_user),
) -> SubgraphResponse:
    """Return a concept subgraph around `query` for the KG visualizer.

    Public, read-only, and rate-limited. Anonymous users are allowed so the
    public `/knowledge-graph` page can render without signing in.
    Output shape: {nodes:[{id,label,type,teacher}], edges:[{source,target,label}]}.
    """
    remote_addr = request.client.host if request.client else None
    limit_key = f"kg_subgraph:{user.get('id') or remote_addr or 'anon'}"
    if not _KG_SUBGRAPH_RATE_LIMITER.is_allowed(limit_key):
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Try again later.")

    guard_mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    default_tenant = (settings.default_tenant_id or "oneness").strip()
    default_corpus = (settings.default_corpus_id or "askmukthiguru").strip()
    claim_tenant = (
        user.get("tenant_id") or (user.get("app_metadata") or {}).get("tenant_id")
        if isinstance(user, dict)
        else None
    )
    clean_claim = (
        claim_tenant.strip() if isinstance(claim_tenant, str) and claim_tenant.strip() else None
    )
    clean_req_tenant = (
        tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else None
    )
    if clean_claim and clean_req_tenant and clean_req_tenant != clean_claim:
        raise HTTPException(
            status_code=403, detail="Requested tenant_id does not match user claim."
        )
    if clean_req_tenant and clean_claim is None:
        if not _is_authenticated_user(user) or not _is_admin_user(user):
            raise HTTPException(
                status_code=403,
                detail="Authenticated tenant claim or admin role required when tenant_id is specified.",
            )
    clean_req_corpus = (
        corpus_id.strip() if isinstance(corpus_id, str) and corpus_id.strip() else None
    )
    if guard_mode == "enforce":
        if not (clean_claim or clean_req_tenant) or not clean_req_corpus:
            raise HTTPException(
                status_code=403,
                detail="Explicit tenant_id and corpus_id are required in enforced multitenancy mode.",
            )
    eff_tenant = clean_claim or clean_req_tenant or default_tenant
    eff_corpus = clean_req_corpus or default_corpus
    allow_legacy_null = (
        not _kg_governed_or_enforced()
        and not bool(getattr(settings, "is_production", False))
        and bool(getattr(settings, "graph_allow_legacy_null", False))
        and eff_tenant == default_tenant
        and eff_corpus == default_corpus
    )

    container = get_container()
    driver = container.neo4j_driver
    if driver is None:
        return SubgraphResponse(nodes=[], edges=[], query=query, count=0)

    q = query.strip().lower()
    nodes: dict[str, KGNode] = {}
    edges: list[KGEdge] = []
    # Divide the global edge budget across matched roots so response size
    # remains bounded even when callers request the maximum node limit.
    edge_cap = max(1, settings.kg_subgraph_max_edges // max(1, limit))

    def _query_sync() -> None:
        # Sync Bolt driver + a CONTAINS scan: run off the event loop (this route is public
        # and the single worker serves every chat on the same loop).
        with driver.session() as session:
            # 1-hop neighborhood: any node whose entity_id contains the query,
            # plus its immediate neighbours. LightRAG writes `entity_id`.
            cypher = """
            MATCH (n)
            WHERE n.entity_id IS NOT NULL
              AND NOT any(l IN labels(n) WHERE l IN $private_labels)
              AND NOT n:Quarantined
              AND (n.tenant_id = $tenant_id OR ($allow_legacy_null AND n.tenant_id IS NULL))
              AND (n.corpus_id = $corpus_id OR ($allow_legacy_null AND n.corpus_id IS NULL))
              AND (n.rights_status = 'licensed' OR ($allow_legacy_null AND n.rights_status IS NULL))
              AND (n.review_status = 'approved' OR ($allow_legacy_null AND n.review_status IS NULL))
              AND toLower(n.entity_id) CONTAINS $q
            WITH n LIMIT $cap
            CALL {
                WITH n
                OPTIONAL MATCH (n)-[r]->(m)
                WHERE m.entity_id IS NOT NULL
                  AND NOT any(l IN labels(m) WHERE l IN $private_labels)
                  AND NOT m:Quarantined
                  AND (m.tenant_id = $tenant_id OR ($allow_legacy_null AND m.tenant_id IS NULL))
                  AND (m.corpus_id = $corpus_id OR ($allow_legacy_null AND m.corpus_id IS NULL))
                  AND (m.rights_status = 'licensed' OR ($allow_legacy_null AND m.rights_status IS NULL))
                  AND (m.review_status = 'approved' OR ($allow_legacy_null AND m.review_status IS NULL))
                  AND (r IS NULL OR r.tenant_id = $tenant_id OR ($allow_legacy_null AND r.tenant_id IS NULL))
                  AND (r IS NULL OR r.corpus_id = $corpus_id OR ($allow_legacy_null AND r.corpus_id IS NULL))
                  AND (r IS NULL OR r.rights_status = 'licensed' OR ($allow_legacy_null AND r.rights_status IS NULL))
                  AND (r IS NULL OR r.review_status = 'approved' OR ($allow_legacy_null AND r.review_status IS NULL))
                WITH r, m
                LIMIT $edge_cap
                RETURN r, m
            }
            RETURN n.entity_id AS src_id, labels(n) AS src_labels, type(r) AS rel, m.entity_id AS dst_id, labels(m) AS dst_labels
            """
            result = session.run(
                cypher,
                q=q,
                cap=limit,
                edge_cap=edge_cap,
                private_labels=list(PRIVATE_GRAPH_LABELS),
                tenant_id=eff_tenant,
                corpus_id=eff_corpus,
                allow_legacy_null=allow_legacy_null,
            )
            for rec in result:
                src = rec.get("src_id")
                if not src:
                    continue
                if src not in nodes:
                    nodes[src] = KGNode(
                        id=src,
                        label=src,
                        type=_type_from_labels(rec.get("src_labels")),
                        teacher=_teacher_from_labels(rec.get("src_labels")),
                    )
                dst = rec.get("dst_id")
                if dst:
                    if dst not in nodes:
                        nodes[dst] = KGNode(
                            id=dst,
                            label=dst,
                            type=_type_from_labels(rec.get("dst_labels")),
                            teacher=_teacher_from_labels(rec.get("dst_labels")),
                        )
                    edges.append(KGEdge(source=src, target=dst, label=rec.get("rel")))

    try:
        await asyncio.get_running_loop().run_in_executor(_KG_EXECUTOR, _query_sync)
    except Exception as exc:  # noqa: BLE001
        logger.warning("kg/subgraph query failed: %s", exc)
        return SubgraphResponse(nodes=[], edges=[], query=query, count=0)

    return SubgraphResponse(
        nodes=list(nodes.values()),
        edges=edges,
        query=query,
        count=len(nodes),
    )


# ── A2: Ontology export (Turtle / JSON-LD) ────────────────────────────────────


@router.get("/ontology/export")
async def export_ontology(
    format: str = Query("jsonld", pattern="^(turtle|jsonld)$"),
    corpus_id: str | None = Query(None, max_length=128),
    tenant_id: str | None = Query(None, max_length=128),
    user: dict = Depends(require_aal2),
) -> Any:
    """Export the live Neo4j ontology to Turtle or JSON-LD.

    Ponytail: thin wrapper over ``OntologyExporter.materialize_from_graph``
    + a serializer. 30s timeout headroom for large graphs. Admin-gated in
    production (matches the established kg.py pattern); locally the auth
    guard still runs but ``is_production=false`` skips the admin check.
    """
    if settings.is_production:
        _require_admin(user)
    claim_or_default_tenant = _require_admin_kg_tenant(user)
    clean_req_tenant = (
        tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else None
    )
    clean_req_corpus = (
        corpus_id.strip() if isinstance(corpus_id, str) and corpus_id.strip() else None
    )
    claim_tenant = (
        user.get("tenant_id") or (user.get("app_metadata") or {}).get("tenant_id")
        if isinstance(user, dict)
        else None
    )
    clean_claim = (
        claim_tenant.strip() if isinstance(claim_tenant, str) and claim_tenant.strip() else None
    )
    if clean_claim and clean_req_tenant and clean_req_tenant != clean_claim:
        raise HTTPException(
            status_code=403, detail="Requested tenant_id does not match user claim."
        )
    if clean_req_tenant and clean_claim is None and not _is_admin_user(user):
        raise HTTPException(
            status_code=403, detail="Admin role required to query an explicit tenant_id."
        )
    eff_tenant = clean_claim or clean_req_tenant or claim_or_default_tenant
    if not clean_req_corpus:
        _require_platform_operator_for_raw_graph(user, "ontology_export")

    container = get_container()
    driver = container.neo4j_driver
    if driver is None:
        raise HTTPException(status_code=503, detail="Neo4j driver unavailable.")

    if clean_req_corpus:
        exporter = OntologyExporter(
            neo4j_driver=driver,
            tenant_id=eff_tenant,
            corpus_id=clean_req_corpus,
        )
    else:
        exporter = OntologyExporter(
            neo4j_driver=driver,
            allow_unscoped=_kg_governed_or_enforced(),
            tenant_id=eff_tenant,
            corpus_id=(settings.default_corpus_id or "askmukthiguru").strip(),
        )

    import asyncio

    try:
        concepts, relations = await asyncio.wait_for(
            asyncio.to_thread(exporter.materialize_from_graph),
            timeout=30.0,
        )
    except TenantScopeError as _scope_exc:
        raise HTTPException(status_code=403, detail=str(_scope_exc)) from _scope_exc
    except TimeoutError as _to_exc:  # noqa: BLE001
        logger.warning("ontology/export timed out (>30s): %s", _to_exc)
        raise HTTPException(status_code=504, detail="Ontology export timed out (>30s).")
    except Exception as exc:  # noqa: BLE001
        logger.warning("ontology/export materialization failed: %s", exc)
        raise HTTPException(status_code=500, detail="Ontology export failed.")

    if format == "turtle":
        from fastapi import Response

        body = exporter.to_rdf_turtle(concepts, relations)
        return Response(content=body, media_type="text/turtle; charset=utf-8")
    # default: jsonld
    return exporter.to_jsonld(concepts, relations)


# ── Phase 7: Ontology versioning ─────────────────────────────────────────────


class OntologyVersionResponse(BaseModel):
    version: str
    concept_count: int
    relation_count: int
    source: str  # "neo4j" | "seed_fallback"


@router.get("/ontology/version", response_model=OntologyVersionResponse)
async def ontology_version(
    corpus_id: str | None = Query(None, max_length=128),
    tenant_id: str | None = Query(None, max_length=128),
    user: dict = Depends(require_aal2),
) -> OntologyVersionResponse:
    """Return the current ontology version + live concept/relation counts.

    Ponytail: prefer Neo4j counts; fall back to SEED_CONCEPTS/SEED_RELATIONS
    when the driver is missing so the endpoint stays useful without infra.
    30s timeout headroom; admin-gated in production (matches /ontology/export).
    """
    if settings.is_production:
        _require_admin(user)
    claim_or_default_tenant = _require_admin_kg_tenant(user)
    clean_req_tenant = (
        tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else None
    )
    clean_req_corpus = (
        corpus_id.strip() if isinstance(corpus_id, str) and corpus_id.strip() else None
    )
    claim_tenant = (
        user.get("tenant_id") or (user.get("app_metadata") or {}).get("tenant_id")
        if isinstance(user, dict)
        else None
    )
    clean_claim = (
        claim_tenant.strip() if isinstance(claim_tenant, str) and claim_tenant.strip() else None
    )
    if clean_claim and clean_req_tenant and clean_req_tenant != clean_claim:
        raise HTTPException(
            status_code=403, detail="Requested tenant_id does not match user claim."
        )
    if clean_req_tenant and clean_claim is None and not _is_admin_user(user):
        raise HTTPException(
            status_code=403, detail="Admin role required to query an explicit tenant_id."
        )
    default_tenant = (settings.default_tenant_id or "oneness").strip()
    default_corpus = (settings.default_corpus_id or "askmukthiguru").strip()
    eff_tenant = clean_claim or clean_req_tenant or claim_or_default_tenant or default_tenant
    allow_legacy_null = (
        not _kg_governed_or_enforced()
        and not bool(getattr(settings, "is_production", False))
        and bool(getattr(settings, "graph_allow_legacy_null", False))
        and eff_tenant == default_tenant
        and (clean_req_corpus is None or clean_req_corpus == default_corpus)
    )

    container = get_container()
    driver = container.neo4j_driver

    if driver is not None:
        import asyncio

        def _version_and_counts() -> dict:
            corpus_clause_n = (
                " AND (n.corpus_id = $corpus_id OR ($allow_legacy_null AND n.corpus_id IS NULL))"
                if clean_req_corpus
                else ""
            )
            corpus_clause_ab = (
                " AND (a.corpus_id = $corpus_id OR ($allow_legacy_null AND a.corpus_id IS NULL))"
                " AND (b.corpus_id = $corpus_id OR ($allow_legacy_null AND b.corpus_id IS NULL))"
                " AND (r.corpus_id = $corpus_id OR ($allow_legacy_null AND r.corpus_id IS NULL))"
                if clean_req_corpus
                else ""
            )
            params: dict[str, Any] = {
                "tenant_id": eff_tenant,
                "allow_legacy_null": allow_legacy_null,
                "private_labels": list(PRIVATE_GRAPH_LABELS),
            }
            if clean_req_corpus:
                params["corpus_id"] = clean_req_corpus

            with driver.session() as session:
                version_row = session.run(
                    "MATCH (n) WHERE n.ontology_version IS NOT NULL "
                    "AND NOT any(l IN labels(n) WHERE l IN $private_labels) "
                    "AND NOT n:Quarantined "
                    "AND (n.tenant_id = $tenant_id OR ($allow_legacy_null AND n.tenant_id IS NULL)) "
                    f"{corpus_clause_n} "
                    "AND (n.rights_status = 'licensed' OR ($allow_legacy_null AND n.rights_status IS NULL)) "
                    "AND (n.review_status = 'approved' OR ($allow_legacy_null AND n.review_status IS NULL)) "
                    "RETURN n.ontology_version AS v LIMIT 1",
                    **params,
                ).single()
                persisted_version = (
                    str(version_row["v"])
                    if version_row and version_row.get("v")
                    else ONTOLOGY_VERSION
                )
                c = session.run(
                    "MATCH (n) WHERE any(l IN labels(n) WHERE l IN "
                    "['Concept', 'Practice', 'Teacher']) "
                    "AND NOT any(l IN labels(n) WHERE l IN $private_labels) "
                    "AND NOT n:Quarantined "
                    "AND (n.tenant_id = $tenant_id OR ($allow_legacy_null AND n.tenant_id IS NULL)) "
                    f"{corpus_clause_n} "
                    "AND (n.rights_status = 'licensed' OR ($allow_legacy_null AND n.rights_status IS NULL)) "
                    "AND (n.review_status = 'approved' OR ($allow_legacy_null AND n.review_status IS NULL)) "
                    "AND n.ontology_version = $v RETURN count(n) AS c",
                    v=persisted_version,
                    **params,
                ).single()
                r = session.run(
                    "MATCH (a)-[r]->(b) WHERE any(la IN labels(a) WHERE la IN "
                    "['Concept', 'Practice', 'Teacher']) AND any(lb IN labels(b) "
                    "WHERE lb IN ['Concept', 'Practice', 'Teacher']) "
                    "AND NOT any(la IN labels(a) WHERE la IN $private_labels) "
                    "AND NOT any(lb IN labels(b) WHERE lb IN $private_labels) "
                    "AND NOT a:Quarantined AND NOT b:Quarantined "
                    "AND (a.tenant_id = $tenant_id OR ($allow_legacy_null AND a.tenant_id IS NULL)) "
                    "AND (b.tenant_id = $tenant_id OR ($allow_legacy_null AND b.tenant_id IS NULL)) "
                    "AND (r.tenant_id = $tenant_id OR ($allow_legacy_null AND r.tenant_id IS NULL)) "
                    f"{corpus_clause_ab} "
                    "AND (a.rights_status = 'licensed' OR ($allow_legacy_null AND a.rights_status IS NULL)) "
                    "AND (b.rights_status = 'licensed' OR ($allow_legacy_null AND b.rights_status IS NULL)) "
                    "AND (r.rights_status = 'licensed' OR ($allow_legacy_null AND r.rights_status IS NULL)) "
                    "AND (a.review_status = 'approved' OR ($allow_legacy_null AND a.review_status IS NULL)) "
                    "AND (b.review_status = 'approved' OR ($allow_legacy_null AND b.review_status IS NULL)) "
                    "AND (r.review_status = 'approved' OR ($allow_legacy_null AND r.review_status IS NULL)) "
                    "AND r.ontology_version = $v RETURN count(r) AS c",
                    v=persisted_version,
                    **params,
                ).single()
                return {
                    "version": persisted_version,
                    "concept_count": int(c["c"] if c else 0),
                    "relation_count": int(r["c"] if r else 0),
                }

        try:
            result = await asyncio.wait_for(asyncio.to_thread(_version_and_counts), timeout=30.0)
            return OntologyVersionResponse(
                version=result["version"],
                concept_count=result["concept_count"],
                relation_count=result["relation_count"],
                source="neo4j",
            )
        except TimeoutError:
            logger.warning("ontology/version: Neo4j count timed out; using seed fallback.")
        except Exception as exc:  # noqa: BLE001
            logger.warning("ontology/version: Neo4j count failed: %s; using seed fallback.", exc)

    return OntologyVersionResponse(
        version=ONTOLOGY_VERSION,
        concept_count=len(SEED_CONCEPTS),
        relation_count=len(SEED_RELATIONS),
        source="seed_fallback",
    )


if __name__ == "__main__":
    # Self-check: import + model sanity + read-only guard bypass coverage.
    assert SubgraphResponse(nodes=[], edges=[], query="x", count=0).count == 0
    # Backwards compatible: an existing caller that omits the fields still gets a
    # non-degraded payload, so only explicitly reported failures read as degraded.
    assert SubgraphResponse(nodes=[], edges=[], query="x", count=0).degraded is False
    assert _teacher_from_labels(["Ekam chunk"]) == "Ekam"
    assert _teacher_from_labels(["Misc"]) == "Misc"
    assert _teacher_from_labels(["J. Krishnamurti"]) == "Sri Krishnaji"
    assert _teacher_from_labels(["base"]) is None
    assert _teacher_from_labels(["base", "entity"]) is None
    assert _teacher_from_labels(None) is None

    def _blocked(q: str) -> bool:
        try:
            _assert_read_only(_normalize(q))
            return False
        except HTTPException:
            return True

    # legit reads pass
    _assert_read_only(_normalize("MATCH (n:Concept) RETURN n LIMIT 10"))
    _assert_read_only(_normalize("CALL db.labels()"))
    # writes the old uppercased-substring guard missed are all now blocked
    assert _blocked("MATCH (n) DETACH DELETE n")
    assert _blocked("MATCH (n) SET\tn.x = 1")  # whitespace variant
    assert _blocked("MATCH (n) CALL/**/apoc.create.node([],{})")  # comment-split phrase
    assert _blocked("LOAD CSV FROM 'file:///etc/passwd' AS row RETURN row")
    assert _blocked("MATCH (n) FOREACH (x IN [1] | CREATE (m))")
    assert _blocked("CALL dbms.security.createUser('x','y',false)")  # non-allowlisted CALL
    print("kg.py ok")
