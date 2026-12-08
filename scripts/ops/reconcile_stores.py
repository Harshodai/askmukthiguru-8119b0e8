#!/usr/bin/env python3
"""Read-only cross-store drift audit across Qdrant, OKF, and opt-in Postgres / Memgraph.

Checks that ALWAYS run:
  - Qdrant facets (record_type, corpus_version, domain_rights_status, speaker_verified,
    source_type). Drift = a record_type outside the expected set, or a
    domain_rights_status outside {licensed, unverified}. The unverified-rights count is
    reported as information (such points exist by design); speaker_verified is not judged.
  - OKF compiled.json verified/unverified counts (informational).

Opt-in checks (--postgrest-url / RECONCILE_POSTGREST_URL, --memgraph-uri / --neo4j-uri /
RECONCILE_MEMGRAPH_URI, or --check-all):
  - Postgres (PostgREST): source_releases & canonical_evidence vs Qdrant points
    (missing_active_evidence, withdrawn_release_in_qdrant, unlicensed_release_in_qdrant).
  - Memgraph (Bolt via neo4j.GraphDatabase.driver): private node mixing
    (private_node_contamination_in_memgraph), withdrawn/inactive nodes still active
    (withdrawn_node_in_memgraph), and active canonical TUTeachingUnit parity.

Exit codes: 0 = every requested check ran and found no drift; 1 = drift detected;
2 = a check could not run (error). Error takes precedence over drift.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


FACET_LIMIT = 100
EXPECTED_RECORD_TYPES = {"retrieval_child", "parent_unit", "speech_turn_clip", "passage", "child"}
ALLOWED_RIGHTS = {"licensed", "unverified"}


def _qdrant_headers() -> dict[str, str]:
    api_key = os.environ.get("QDRANT_API_KEY") or os.environ.get("QDRANT_READ_ONLY_API_KEY")
    return {"api-key": api_key} if api_key else {}


def _postgrest_headers() -> dict[str, str]:
    token = (
        os.environ.get("RECONCILE_POSTGREST_KEY")
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("SUPABASE_KEY")
        or ""
    ).strip()
    if not token:
        return {}
    return {"apikey": token, "Authorization": f"Bearer {token}"}


def _is_qdrant_index_required_error(exc: Exception) -> bool:
    """Return True only when Qdrant rejects /facet due to a missing payload index."""
    if not isinstance(exc, urllib.error.HTTPError) or exc.code != 400:
        return False
    try:
        body = exc.read().decode("utf-8", errors="replace").lower()
    except Exception:
        return False
    return "no appropriate index" in body or (
        "index" in body and ("required" in body or "not found" in body or "for faceting" in body)
    )


def check_qdrant_drift(qdrant_url: str, collection: str) -> dict[str, Any]:
    auth = _qdrant_headers()

    def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{qdrant_url.rstrip('/')}{path}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **auth},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode())

    info_req = urllib.request.urlopen(
        urllib.request.Request(f"{qdrant_url.rstrip('/')}/collections/{collection}", headers=auth),
        timeout=5,
    )
    info = json.loads(info_req.read().decode()).get("result", {})
    facets: dict[str, Any] = {}
    errors: list[str] = []
    unindexed_facet_keys: list[str] = []
    for key in (
        "record_type",
        "corpus_version",
        "domain_rights_status",
        "speaker_verified",
        "source_type",
    ):
        try:
            res = _post(
                f"/collections/{collection}/facet",
                {"key": key, "limit": FACET_LIMIT, "exact": True},
            )
            facets[key] = [(h["value"], h["count"]) for h in res.get("result", {}).get("hits", [])]
            if len(facets[key]) >= FACET_LIMIT:
                errors.append(f"facet {key}: result hit limit {FACET_LIMIT}; truncated")
        except Exception as exc:
            if _is_qdrant_index_required_error(exc):
                unindexed_facet_keys.append(key)
            else:
                errors.append(f"facet {key}: {type(exc).__name__}: {exc}")
    points_count = info.get("points_count", 0)
    if not points_count:
        errors.append(f"collection {collection} is empty (points_count={points_count})")
    missing_record_type: int | None = None
    try:
        res = _post(
            f"/collections/{collection}/points/count",
            {
                "filter": {"must": [{"is_empty": {"key": "record_type"}}]},
                "exact": True,
            },
        )
        missing_record_type = res.get("result", {}).get("count")
    except Exception as exc:
        errors.append(f"count missing record_type: {type(exc).__name__}: {exc}")
    result: dict[str, Any] = {
        "collection": collection,
        "points_count": points_count,
        "points_missing_record_type": missing_record_type,
        "facets": facets,
        "errors": errors,
    }
    if unindexed_facet_keys:
        result["unindexed_facet_keys"] = unindexed_facet_keys
    return result


def scroll_qdrant_points(
    qdrant_url: str, collection: str, *, tenant_id: str | None = None
) -> list[dict[str, Any]]:
    auth = _qdrant_headers()
    tenant = (tenant_id or "").strip() or None
    points: list[dict[str, Any]] = []
    offset: Any = None
    while True:
        payload: dict[str, Any] = {"limit": 1000, "with_payload": True, "with_vectors": False}
        if offset is not None:
            payload["offset"] = offset
        req = urllib.request.Request(
            f"{qdrant_url.rstrip('/')}/collections/{collection}/points/scroll",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **auth},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode())
        result = body.get("result") or {}
        batch = result.get("points") or []
        for p in batch:
            pl = p.get("payload") or {}
            if tenant and str(pl.get("tenant_id") or "").strip() != tenant:
                continue
            points.append({"id": str(p.get("id") or ""), "payload": pl})
        offset = result.get("next_page_offset")
        if offset is None or not batch:
            break
    return points


def _fetch_postgrest_table(
    base_url: str, table: str, select: str, *, optional: bool = False
) -> list[dict[str, Any]] | None:
    headers = _postgrest_headers()
    rows: list[dict[str, Any]] = []
    page_size = 1000
    offset = 0
    while True:
        sep = "&" if "?" in table else "?"
        url = (
            f"{base_url.rstrip('/')}/{table}{sep}select={select}&limit={page_size}&offset={offset}"
        )
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if optional and exc.code == 404:
                return None
            raise
        if not isinstance(data, list):
            raise ValueError(f"PostgREST {table} returned non-list response")
        rows.extend(row for row in data if isinstance(row, dict))
        if len(data) < page_size:
            break
        offset += page_size
    return rows


def check_postgres_state(postgrest_url: str, *, tenant_id: str | None = None) -> dict[str, Any]:
    tenant = (tenant_id or "").strip() or None
    releases = _fetch_postgrest_table(postgrest_url, "source_releases", "*") or []
    evidence_rows = (
        _fetch_postgrest_table(
            postgrest_url,
            "canonical_evidence",
            "evidence_id,source_id,release_id,tenant_id,verification_status,rights_status,source_version,canonical_uri",
        )
        or []
    )
    graph_reviews = _fetch_postgrest_table(
        postgrest_url,
        "evidence_graph_reviews",
        "evidence_id,tenant_id,review_status",
        optional=True,
    )
    if tenant is not None:
        evidence_rows = [
            e for e in evidence_rows if str(e.get("tenant_id") or "").strip() == tenant
        ]
        tenant_release_ids = {
            str(e.get("release_id") or "").strip()
            for e in evidence_rows
            if str(e.get("release_id") or "").strip()
        }
        releases = [
            r
            for r in releases
            if str(r.get("tenant_id") or "").strip() == tenant
            or str(r.get("id") or r.get("release_id") or "").strip() in tenant_release_ids
        ]
        if graph_reviews is not None:
            graph_reviews = [
                g for g in graph_reviews if str(g.get("tenant_id") or "").strip() == tenant
            ]

    releases_by_id: dict[str, dict[str, Any]] = {}
    active_licensed_release_ids: set[str] = set()
    withdrawn_release_ids: set[str] = set()
    unlicensed_release_ids: set[str] = set()
    release_source_active: set[str] = set()
    release_source_withdrawn: set[str] = set()
    release_source_unlicensed: set[str] = set()

    for rel in releases:
        rid = str(rel.get("id") or rel.get("release_id") or "").strip()
        if not rid:
            continue
        releases_by_id[rid] = rel
        status = str(rel.get("status") or "").strip().lower()
        review_status = str(rel.get("review_status") or "").strip().lower()
        rights_status = str(rel.get("rights_status") or "").strip().lower()
        withdrawn_at = rel.get("withdrawn_at")
        source_id = str(rel.get("source_id") or "").strip()

        is_withdrawn = (
            withdrawn_at is not None
            or rights_status in {"revoked", "quarantined"}
            or status in {"rejected", "withdrawn"}
            or review_status in {"rejected", "withdrawn"}
        )
        is_active = (
            not is_withdrawn
            and (status == "active" or (not status and review_status == "approved"))
            and (not review_status or review_status == "approved")
        )
        is_licensed = rights_status == "licensed"

        if is_withdrawn:
            withdrawn_release_ids.add(rid)
            if source_id:
                release_source_withdrawn.add(source_id)
        elif is_active and is_licensed:
            active_licensed_release_ids.add(rid)
            if source_id:
                release_source_active.add(source_id)
        else:
            unlicensed_release_ids.add(rid)
            if source_id:
                release_source_unlicensed.add(source_id)

    active_licensed_evidence_ids: set[str] = set()
    withdrawn_evidence_ids: set[str] = set()
    unlicensed_evidence_ids: set[str] = set()
    active_licensed_source_ids: set[str] = set(release_source_active)
    seen_withdrawn_sources: set[str] = set(release_source_withdrawn)
    seen_unlicensed_sources: set[str] = set(release_source_unlicensed)

    for ev in evidence_rows:
        eid = str(ev.get("evidence_id") or "").strip()
        if not eid:
            continue
        sid = str(ev.get("source_id") or "").strip()
        rid = str(ev.get("release_id") or "").strip()
        vstat = str(ev.get("verification_status") or "").strip().lower()
        erights = str(ev.get("rights_status") or "").strip().lower()

        if (
            rid in withdrawn_release_ids
            or vstat in {"revoked", "quarantined"}
            or erights
            in {
                "revoked",
                "quarantined",
            }
        ):
            withdrawn_evidence_ids.add(eid)
            if sid:
                seen_withdrawn_sources.add(sid)
        elif rid:
            if rid in active_licensed_release_ids:
                active_licensed_evidence_ids.add(eid)
                if sid:
                    active_licensed_source_ids.add(sid)
            else:
                unlicensed_evidence_ids.add(eid)
                if sid:
                    seen_unlicensed_sources.add(sid)
        else:
            if erights == "licensed":
                active_licensed_evidence_ids.add(eid)
                if sid:
                    active_licensed_source_ids.add(sid)
            else:
                unlicensed_evidence_ids.add(eid)
                if sid:
                    seen_unlicensed_sources.add(sid)

    withdrawn_source_ids = seen_withdrawn_sources - active_licensed_source_ids
    unlicensed_source_ids = (
        seen_unlicensed_sources - active_licensed_source_ids - withdrawn_source_ids
    )

    approved_graph_evidence_ids: set[str] | None = None
    if graph_reviews:
        approved_graph_evidence_ids = {
            str(r.get("evidence_id") or "").strip()
            for r in graph_reviews
            if str(r.get("review_status") or "").strip().lower() == "approved"
            and str(r.get("evidence_id") or "").strip()
        }

    return {
        "releases_count": len(releases),
        "canonical_evidence_count": len(evidence_rows),
        "active_licensed_release_ids": sorted(active_licensed_release_ids),
        "withdrawn_release_ids": sorted(withdrawn_release_ids),
        "unlicensed_release_ids": sorted(unlicensed_release_ids),
        "active_licensed_evidence_ids": sorted(active_licensed_evidence_ids),
        "withdrawn_evidence_ids": sorted(withdrawn_evidence_ids),
        "unlicensed_evidence_ids": sorted(unlicensed_evidence_ids),
        "active_licensed_source_ids": sorted(active_licensed_source_ids),
        "withdrawn_source_ids": sorted(withdrawn_source_ids),
        "unlicensed_source_ids": sorted(unlicensed_source_ids),
        "approved_graph_evidence_ids": (
            sorted(approved_graph_evidence_ids) if approved_graph_evidence_ids is not None else None
        ),
        "_sets": {
            "releases_by_id": set(releases_by_id.keys()),
            "active_licensed_release_ids": active_licensed_release_ids,
            "withdrawn_release_ids": withdrawn_release_ids,
            "unlicensed_release_ids": unlicensed_release_ids,
            "active_licensed_evidence_ids": active_licensed_evidence_ids,
            "withdrawn_evidence_ids": withdrawn_evidence_ids,
            "unlicensed_evidence_ids": unlicensed_evidence_ids,
            "active_licensed_source_ids": active_licensed_source_ids,
            "withdrawn_source_ids": withdrawn_source_ids,
            "unlicensed_source_ids": unlicensed_source_ids,
            "approved_graph_evidence_ids": approved_graph_evidence_ids,
        },
    }


def check_memgraph_state(memgraph_uri: str, *, tenant_id: str | None = None) -> dict[str, Any]:
    from neo4j import GraphDatabase

    tenant = (tenant_id or "").strip()
    user = (os.environ.get("RECONCILE_MEMGRAPH_USER") or os.environ.get("NEO4J_USER") or "").strip()
    password = (
        os.environ.get("RECONCILE_MEMGRAPH_PASSWORD") or os.environ.get("NEO4J_PASSWORD") or ""
    ).strip()
    auth = (user, password) if user or password else None

    with GraphDatabase.driver(memgraph_uri, auth=auth, connection_timeout=5) as driver:
        with driver.session() as session:
            rel_rec = session.run(
                "MATCH (priv)-[r]-(pub) "
                "WHERE (priv:User OR priv:GlobalMemory OR priv:SeekerTurn) "
                "AND (pub:TUTeachingUnit OR pub:Concept) "
                "RETURN count(r) AS cnt"
            ).single()
            label_rec = session.run(
                "MATCH (n) "
                "WHERE (n:User OR n:GlobalMemory OR n:SeekerTurn) "
                "AND (n:TUTeachingUnit OR n:Concept) "
                "RETURN count(n) AS cnt"
            ).single()
            private_mixing_count = int((rel_rec["cnt"] if rel_rec else 0) or 0) + int(
                (label_rec["cnt"] if label_rec else 0) or 0
            )
            tu_rows = [
                dict(row)
                for row in session.run(
                    "MATCH (u:TUTeachingUnit) "
                    "WHERE ($tenant_id = '' OR u.tenant_id = $tenant_id) "
                    "RETURN u.evidence_id AS evidence_id, u.release_id AS release_id, "
                    "u.source_id AS source_id, u.tenant_id AS tenant_id, "
                    "u.release_status AS release_status, u.rights_status AS rights_status",
                    tenant_id=tenant,
                )
            ]
            flagged_rows = [
                dict(row)
                for row in session.run(
                    "MATCH (n) "
                    "WHERE (n:TUTeachingUnit OR n:Concept OR n:GovernedEvidenceProjection) "
                    "AND ($tenant_id = '' OR n.tenant_id = $tenant_id) "
                    "AND (n.release_status = 'withdrawn' "
                    "OR n.rights_status IN ['revoked', 'quarantined'] "
                    "OR (n.release_status IS NOT NULL AND n.release_status <> 'active')) "
                    "RETURN labels(n) AS labels, n.evidence_id AS evidence_id, "
                    "n.release_id AS release_id, n.source_id AS source_id, "
                    "n.release_status AS release_status, n.rights_status AS rights_status",
                    tenant_id=tenant,
                )
            ]
            governed_rows = [
                dict(row)
                for row in session.run(
                    "MATCH (n) "
                    "WHERE (n:Concept OR n:GovernedEvidenceProjection) "
                    "AND ($tenant_id = '' OR n.tenant_id = $tenant_id) "
                    "AND NOT n:TUTeachingUnit "
                    "AND n.release_status = 'active' "
                    "AND (n.release_id IS NOT NULL OR n.evidence_id IS NOT NULL OR n.source_id IS NOT NULL) "
                    "RETURN labels(n) AS labels, n.evidence_id AS evidence_id, "
                    "n.release_id AS release_id, n.source_id AS source_id, "
                    "n.release_status AS release_status, n.rights_status AS rights_status",
                    tenant_id=tenant,
                )
            ]
    return {
        "private_mixing_count": private_mixing_count,
        "teaching_unit_count": len(tu_rows),
        "teaching_units": tu_rows,
        "flagged_nodes": flagged_rows,
        "governed_nodes": governed_rows,
    }


def find_drift(
    qdrant: dict[str, Any],
    *,
    qdrant_points: list[dict[str, Any]] | None = None,
    postgres: dict[str, Any] | None = None,
    memgraph: dict[str, Any] | None = None,
) -> list[str]:
    facets = qdrant["facets"]
    drift: list[str] = []
    unexpected = [
        (v, c) for v, c in facets.get("record_type", []) if v not in EXPECTED_RECORD_TYPES
    ]
    if unexpected:
        drift.append(f"unexpected record_type: {unexpected}")
    bad = [(v, c) for v, c in facets.get("domain_rights_status", []) if v not in ALLOWED_RIGHTS]
    if bad:
        drift.append(f"unexpected domain_rights_status: {bad}")

    pg_sets = postgres.get("_sets") if postgres else None

    if pg_sets is not None and qdrant_points is not None:
        licensed_qdrant_eids: set[str] = set()
        withdrawn_qdrant: list[str] = []
        unlicensed_qdrant: list[str] = []

        for pt in qdrant_points:
            pl = pt.get("payload") or {}
            pid = str(pt.get("id") or "")
            d_rights = str(pl.get("domain_rights_status") or "").strip().lower()
            r_status = str(pl.get("rights_status") or "").strip().lower()
            eid = str(pl.get("evidence_id") or "").strip()
            rid = str(pl.get("release_id") or "").strip()
            sid = str(pl.get("source_id") or "").strip()

            if d_rights == "licensed" and eid:
                licensed_qdrant_eids.add(eid)

            if d_rights in {"revoked", "quarantined"} or r_status in {"revoked", "quarantined"}:
                withdrawn_qdrant.append(eid or rid or pid)
                continue

            if d_rights == "licensed" or r_status == "licensed":
                if (
                    (rid and rid in pg_sets["withdrawn_release_ids"])
                    or (eid and eid in pg_sets["withdrawn_evidence_ids"])
                    or (not rid and sid and sid in pg_sets["withdrawn_source_ids"])
                ):
                    withdrawn_qdrant.append(eid or rid or sid or pid)
                elif (
                    (
                        rid
                        and (
                            rid in pg_sets["unlicensed_release_ids"]
                            or (
                                pg_sets["releases_by_id"]
                                and rid not in pg_sets["active_licensed_release_ids"]
                            )
                        )
                    )
                    or (eid and eid in pg_sets["unlicensed_evidence_ids"])
                    or (not rid and sid and sid in pg_sets["unlicensed_source_ids"])
                ):
                    unlicensed_qdrant.append(eid or rid or sid or pid)

        missing_active = sorted(pg_sets["active_licensed_evidence_ids"] - licensed_qdrant_eids)
        if missing_active:
            drift.append(
                f"missing_active_evidence: {missing_active[:10]} (total={len(missing_active)})"
            )
        if withdrawn_qdrant:
            drift.append(
                f"withdrawn_release_in_qdrant: {withdrawn_qdrant[:10]} "
                f"(total={len(withdrawn_qdrant)})"
            )
        if unlicensed_qdrant:
            drift.append(
                f"unlicensed_release_in_qdrant: {unlicensed_qdrant[:10]} "
                f"(total={len(unlicensed_qdrant)})"
            )

    if memgraph is not None:
        if memgraph.get("private_mixing_count", 0) > 0:
            drift.append(
                f"private_node_contamination_in_memgraph: count={memgraph['private_mixing_count']}"
            )

        withdrawn_nodes: list[str] = []
        memgraph_tu_ids: set[str] = set()

        for node in [*memgraph.get("flagged_nodes", []), *memgraph.get("governed_nodes", [])]:
            labels = set(node.get("labels") or [])
            eid = str(node.get("evidence_id") or "").strip()
            rid = str(node.get("release_id") or "").strip()
            sid = str(node.get("source_id") or "").strip()
            rstat = str(node.get("release_status") or "").strip().lower()
            rights = str(node.get("rights_status") or "").strip().lower()
            ident = eid or rid or sid or "unknown"

            if (
                rstat == "withdrawn"
                or rights in {"revoked", "quarantined"}
                or (rstat and rstat != "active")
            ):
                if "TUTeachingUnit" in labels or rstat == "active":
                    withdrawn_nodes.append(ident)
                    continue
                if "Concept" in labels or "GovernedEvidenceProjection" in labels:
                    withdrawn_nodes.append(ident)
                    continue

            if pg_sets is not None and rstat == "active":
                if (
                    (rid and rid in pg_sets["withdrawn_release_ids"])
                    or (eid and eid in pg_sets["withdrawn_evidence_ids"])
                    or (not rid and sid and sid in pg_sets["withdrawn_source_ids"])
                    or (eid and eid in pg_sets["unlicensed_evidence_ids"])
                ):
                    withdrawn_nodes.append(ident)

        for tu in memgraph.get("teaching_units", []):
            eid = str(tu.get("evidence_id") or "").strip()
            rid = str(tu.get("release_id") or "").strip()
            sid = str(tu.get("source_id") or "").strip()
            rstat = str(tu.get("release_status") or "").strip().lower()
            rights = str(tu.get("rights_status") or "").strip().lower()
            if eid:
                memgraph_tu_ids.add(eid)
            ident = eid or rid or sid or "unknown"
            if (
                rstat == "withdrawn"
                or rights in {"revoked", "quarantined"}
                or (rstat and rstat != "active")
            ):
                if ident not in withdrawn_nodes:
                    withdrawn_nodes.append(ident)
            elif pg_sets is not None:
                is_pg_withdrawn = (
                    (rid and rid in pg_sets["withdrawn_release_ids"])
                    or (eid and eid in pg_sets["withdrawn_evidence_ids"])
                    or (not rid and sid and sid in pg_sets["withdrawn_source_ids"])
                )
                is_pg_inactive = (
                    rid
                    and pg_sets["releases_by_id"]
                    and rid not in pg_sets["active_licensed_release_ids"]
                ) or (
                    eid
                    and pg_sets["active_licensed_evidence_ids"] is not None
                    and eid not in pg_sets["active_licensed_evidence_ids"]
                )
                if is_pg_withdrawn or is_pg_inactive:
                    if ident not in withdrawn_nodes:
                        withdrawn_nodes.append(ident)

        if withdrawn_nodes:
            drift.append(
                f"withdrawn_node_in_memgraph: {withdrawn_nodes[:10]} (total={len(withdrawn_nodes)})"
            )

        if pg_sets is not None:
            approved = pg_sets.get("approved_graph_evidence_ids")
            expected_tu = (
                pg_sets["active_licensed_evidence_ids"] & approved
                if approved is not None
                else pg_sets["active_licensed_evidence_ids"]
            )
            missing_tu = sorted(expected_tu - memgraph_tu_ids)
            if missing_tu:
                drift.append(
                    f"missing_active_evidence_in_memgraph: {missing_tu[:10]} (total={len(missing_tu)})"
                )

    return drift


def check_okf_drift() -> dict[str, Any]:
    compiled_path = ROOT / "memory" / "okf" / "compiled.json"
    if not compiled_path.is_file():
        raise FileNotFoundError(f"OKF compiled file missing: {compiled_path}")
    data = json.loads(compiled_path.read_text(encoding="utf-8"))
    entries = data.get("entries", [])
    verified_count = sum(1 for e in entries if e.get("verified") is True)
    unverified_count = len(entries) - verified_count
    return {
        "present": True,
        "version": data.get("version"),
        "entries": len(entries),
        "verified": verified_count,
        "unverified": unverified_count,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Cross-store reconciliation audit (read-only)")
    parser.add_argument(
        "--qdrant-url", default=os.environ.get("QDRANT_URL", "http://127.0.0.1:6333")
    )
    parser.add_argument(
        "--collection",
        default=os.environ.get("FIRST_PERSON_CONTEXT_COLLECTION", "first_person_v13_shadow"),
    )
    parser.add_argument(
        "--postgrest-url",
        default=os.environ.get("RECONCILE_POSTGREST_URL", ""),
        help="Optional PostgREST base URL for source_releases & canonical_evidence reconciliation",
    )
    parser.add_argument(
        "--memgraph-uri",
        "--neo4j-uri",
        dest="memgraph_uri",
        default=os.environ.get("RECONCILE_MEMGRAPH_URI")
        or os.environ.get("RECONCILE_NEO4J_URI", ""),
        help="Optional Memgraph Bolt URI (e.g. bolt://127.0.0.1:7687)",
    )
    parser.add_argument(
        "--check-all",
        action="store_true",
        help="Require and check all stores (Qdrant, OKF, Postgres, Memgraph)",
    )
    parser.add_argument(
        "--tenant-id",
        default=os.environ.get("RECONCILE_TENANT_ID", ""),
        help="Optional tenant scope filter for Qdrant/Postgres/Memgraph checks",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report")
    args = parser.parse_args()
    tenant_id = (getattr(args, "tenant_id", "") or "").strip() or None

    postgrest_url = (args.postgrest_url or "").strip()
    memgraph_uri = (args.memgraph_uri or "").strip()
    if args.check_all:
        if not postgrest_url:
            postgrest_url = (os.environ.get("POSTGREST_URL") or "").strip()
        if not memgraph_uri:
            memgraph_uri = (
                os.environ.get("MEMGRAPH_URI") or os.environ.get("NEO4J_URI") or ""
            ).strip()

    check_postgres = bool(postgrest_url) or args.check_all
    check_memgraph = bool(memgraph_uri) or args.check_all

    errors: list[str] = []
    try:
        qdrant = check_qdrant_drift(args.qdrant_url, args.collection)
    except Exception as exc:
        errors.append(f"qdrant: {type(exc).__name__}: {exc}")
        qdrant = {"facets": {}, "errors": []}
    errors.extend(f"qdrant {e}" for e in qdrant["errors"])

    okf: dict[str, Any] = {}
    try:
        okf = check_okf_drift()
    except Exception as exc:
        errors.append(f"okf: {type(exc).__name__}: {exc}")

    qdrant_points: list[dict[str, Any]] | None = None
    unindexed_keys: list[str] = list(qdrant.get("unindexed_facet_keys") or [])
    need_scroll = (
        (check_postgres or check_memgraph or bool(unindexed_keys) or tenant_id is not None)
        and not qdrant["errors"]
        and not errors
    )
    if need_scroll:
        try:
            qdrant_points = scroll_qdrant_points(
                args.qdrant_url,
                args.collection,
                tenant_id=tenant_id if (not unindexed_keys or tenant_id is not None) else None,
            )
        except Exception as exc:
            errors.append(f"qdrant scroll: {type(exc).__name__}: {exc}")
        if qdrant_points is not None:
            if tenant_id is not None:
                qdrant["points_count"] = len(qdrant_points)
                qdrant["points_missing_record_type"] = sum(
                    1 for pt in qdrant_points if not (pt.get("payload") or {}).get("record_type")
                )
            keys_to_tally = (
                sorted(set(qdrant["facets"].keys()) | set(unindexed_keys))
                if tenant_id is not None
                else unindexed_keys
            )
            for key in keys_to_tally:
                counts: dict[Any, int] = {}
                for pt in qdrant_points:
                    val = (pt.get("payload") or {}).get(key)
                    if val is None:
                        continue
                    vals = val if isinstance(val, list) else [val]
                    for item in vals:
                        counts[item] = counts.get(item, 0) + 1
                sorted_hits = sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))[
                    :FACET_LIMIT
                ]
                qdrant["facets"][key] = sorted_hits
                if len(counts) > FACET_LIMIT:
                    errors.append(
                        f"qdrant facet {key}: result exceeded limit {FACET_LIMIT}; truncated"
                    )

    postgres: dict[str, Any] | None = None
    if check_postgres:
        if not postgrest_url:
            errors.append("postgres: --check-all requested but no PostgREST URL configured")
        else:
            try:
                postgres = check_postgres_state(postgrest_url, tenant_id=tenant_id)
            except Exception as exc:
                errors.append(f"postgres: {type(exc).__name__}: {exc}")

    memgraph: dict[str, Any] | None = None
    if check_memgraph:
        if not memgraph_uri:
            errors.append("memgraph: --check-all requested but no Memgraph URI configured")
        else:
            try:
                memgraph = check_memgraph_state(memgraph_uri, tenant_id=tenant_id)
            except Exception as exc:
                errors.append(f"memgraph: {type(exc).__name__}: {exc}")

    not_checked = sorted(
        name
        for name, checked in (("memgraph", check_memgraph), ("postgres", check_postgres))
        if not checked
    )

    drift = (
        find_drift(
            qdrant,
            qdrant_points=qdrant_points,
            postgres=postgres,
            memgraph=memgraph,
        )
        if not qdrant["errors"] and not errors
        else []
    )
    unverified_rights = sum(
        c for v, c in qdrant["facets"].get("domain_rights_status", []) if v == "unverified"
    )
    postgres_public = (
        {k: v for k, v in postgres.items() if k != "_sets"} if postgres is not None else None
    )
    report: dict[str, Any] = {
        "info": {
            "unverified_rights_points": unverified_rights,
            "points_missing_record_type": qdrant.get("points_missing_record_type"),
        },
        "qdrant": qdrant,
        "okf": okf,
        "not_checked": not_checked,
        "errors": errors,
        "drift": drift,
    }
    if postgres_public is not None:
        report["postgres"] = postgres_public
    if memgraph is not None:
        report["memgraph"] = memgraph

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("=== Cross-Store Reconciliation Report ===")
        print(json.dumps(report, indent=2))
        if not_checked:
            print(f"NOT CHECKED: {', '.join(not_checked)}")
        for e in errors:
            print(f"ERROR: {e}")
        for d in drift:
            print(f"DRIFT: {d}")
    if errors:
        return 2
    return 1 if drift else 0


if __name__ == "__main__":
    raise SystemExit(main())
