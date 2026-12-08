"""Concurrent lease claim vs. supersede + enqueue-successor on a real Postgres outbox.

REAL: PostgreSQL 16 with the production migrations (20261207160000 supersede and 20261207180000
atomic enqueue-successor), PostgREST, and the production RPCs ``claim_evidence_delivery``,
``complete_evidence_delivery``, ``enqueue_evidence_delivery_successor`` and
``supersede_evidence_delivery`` via ``EvidenceGovernanceStore``. Each racer has its own PostgREST
client (own HTTP session, own pooled Postgres connection), released together by a Barrier.

FIXTURE: one synthetic registered release; the dead letter is seeded by inserting a
``dead_letter`` outbox row (rather than failing three real deliveries); "projection" is simulated as
a recorded, completed claim (no Memgraph), so "double projection" means "the successor was leased
more than once or completed more than once".

Per iteration (50): racer A enqueues the successor then supersedes the dead letter; racer B calls
enqueue again (must be idempotent); two claimers hammer ``claim_evidence_delivery`` throughout.
Asserted: the dead letter is never claimed; the successor is claimed exactly once and completed
exactly once; exactly one successor row, one link row and one supersession audit row exist; the
dead letter ends ``superseded``. Every wait is bounded (Barrier 15 s, future 45 s).

NOT PROVEN: true multi-statement transaction interleaving below the PostgREST request level
(each RPC is one transaction), lease expiry during the race, multiple outbox sources, or the
Memgraph apply step.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from postgrest import APIError, SyncPostgrestClient

from services.evidence_governance import EvidenceGovernanceStore

pytestmark = pytest.mark.skipif(
    os.getenv("EVIDENCE_REAL_STORE_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence Compose project (Postgres + PostgREST)",
)

REST_URL = "http://editorial-integration-rest:3000"
STORE = "memgraph"
ITERATIONS = int(os.getenv("LEASE_RACE_ITERATIONS", "50"))
TENANT = CORPUS = "lease-race-fixture"
BARRIER_S, RESULT_S = 15, 45


def _register_release(db) -> tuple[str, str, str]:
    """One active, licensed release with one passage; returns (release, evidence, source)."""
    source_id, evidence_id, reviewer = str(uuid4()), str(uuid4()), str(uuid4())
    uri = f"https://example.invalid/synthetic/{source_id}"
    text = "A synthetic passage used only to anchor outbox rows."
    checksum = hashlib.sha256(text.encode()).hexdigest()
    release = (
        db.rpc(
            "register_evidence_source",
            {
                "p_corpus_id": CORPUS,
                "p_tenant_id": TENANT,
                "p_source_url": uri,
                "p_source_identity": source_id,
                "p_checksum": checksum,
                "p_spans": [
                    {
                        "evidence_id": evidence_id,
                        "source_id": source_id,
                        "source_type": "document",
                        "canonical_uri": uri,
                        "source_version": "1",
                        "original_text": text,
                        "source_title": "Synthetic",
                        "content_hash": checksum,
                        "tags": [],
                        "teacher_id": "lease_race_guru",
                    }
                ],
            },
        )
        .execute()
        .data
    )
    db.rpc("approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}).execute()
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic test fixture"}
    ).eq("id", release).execute()
    db.rpc("activate_source_release", {"p_release_id": release}).execute()
    return release, evidence_id, source_id


def _claim_and_complete(db) -> list[int]:
    rows = db.rpc("claim_evidence_delivery", {"p_store": STORE}).execute().data
    for row in rows:
        done = (
            db.rpc(
                "complete_evidence_delivery",
                {"p_id": row["id"], "p_token": row["delivery_token"]},
            )
            .execute()
            .data
        )
        assert done is True, f"lease on {row['id']} was lost between claim and complete"
    return [row["id"] for row in rows]


def _race(i: int, dead_id: int) -> tuple[int, list[int] | None, list[tuple[list[int], int]]]:
    """Release operator, duplicate enqueuer and two claimers together; return what each saw."""
    barrier = threading.Barrier(4)
    stop = threading.Event()
    clients: list[SyncPostgrestClient] = []

    def client() -> SyncPostgrestClient:
        c = SyncPostgrestClient(REST_URL)
        clients.append(c)
        return c

    def operator() -> int:
        store = EvidenceGovernanceStore(client())
        barrier.wait(timeout=BARRIER_S)
        [succ] = store.enqueue_successor(dead_id, actor="race@example.test")
        assert store.supersede(dead_id, succ["id"], actor="race@example.test", reason=f"race {i}")
        return succ["id"]

    def second_enqueuer() -> list[int] | None:
        """Idempotent before the supersede commits; refused (None) once the dead letter is retired."""
        store = EvidenceGovernanceStore(client())
        barrier.wait(timeout=BARRIER_S)
        try:
            return [r["id"] for r in store.enqueue_successor(dead_id, actor="race2@example.test")]
        except APIError as exc:
            if exc.code == "P0001" and "dead-lettered" in exc.message:
                return None
            raise

    def claimer() -> tuple[list[int], int]:
        c, claimed, polls = client(), [], 0
        barrier.wait(timeout=BARRIER_S)
        while not stop.is_set():
            polls += 1
            claimed += _claim_and_complete(c)
            time.sleep(0.005)  # keep the claimers busy without starving PostgREST's pool
        return claimed, polls

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_op = pool.submit(operator)
            f_enq = pool.submit(second_enqueuer)
            f_c = [pool.submit(claimer), pool.submit(claimer)]
            try:
                succ_id = f_op.result(timeout=RESULT_S)
                second = f_enq.result(timeout=RESULT_S)
                time.sleep(0.05)  # let the claimers see the post-supersede state
            finally:
                stop.set()  # must happen before the pool joins, or a failed racer hangs the test
            claims = [f.result(timeout=RESULT_S) for f in f_c]
    finally:
        stop.set()
        for c in clients:
            c.session.close()
    return succ_id, second, claims


def test_lease_claim_races_supersede_and_enqueue_successor():
    admin = SyncPostgrestClient(REST_URL)
    attempts = 0
    second_outcomes = Counter()  # False: idempotent return, True: refused after supersede
    try:
        release, evidence_id, source_id = _register_release(admin)
        while _claim_and_complete(admin):  # drain registration's own pending rows
            pass

        for i in range(ITERATIONS):
            [dead] = (
                admin.table("corpus_sync_outbox")
                .insert(
                    {
                        "event_type": "upsert_evidence",
                        "source_id": source_id,
                        "evidence_id": evidence_id,
                        "target_store": STORE,
                        "release_id": release,
                        "status": "dead_letter",
                        "retry_count": 3,
                        "last_error": f"seed-{i}",
                    }
                )
                .execute()
                .data
            )
            dead_id = dead["id"]
            succ_id, second, claims = _race(i, dead_id)
            claimed = [cid for ids, _ in claims for cid in ids]
            attempts += sum(polls for _, polls in claims)
            claimed += _claim_and_complete(admin)  # if the claimers missed it, it is still there

            assert dead_id not in claimed, f"iter {i}: dead letter was leased"
            assert second in ([succ_id], None), f"iter {i}: second enqueue gave {second}"
            second_outcomes[second is None] += 1
            assert Counter(claimed) == {succ_id: 1}, f"iter {i}: successor claims {claimed}"

            rows = {
                r["id"]: r
                for r in admin.table("corpus_sync_outbox")
                .select("id,status,retry_count")
                .gte("id", dead_id)
                .eq("target_store", STORE)
                .execute()
                .data
            }
            assert set(rows) == {dead_id, succ_id}, f"iter {i}: stray/duplicate rows {rows}"
            assert rows[dead_id]["status"] == "superseded"
            assert rows[succ_id]["status"] == "completed" and rows[succ_id]["retry_count"] == 1
            links = (
                admin.table("evidence_delivery_successor_links")
                .select("successor_id")
                .eq("dead_id", dead_id)
                .execute()
                .data
            )
            assert links == [{"successor_id": succ_id}], f"iter {i}: links {links}"
            audit = (
                admin.table("evidence_delivery_supersessions")
                .select("successor_id")
                .eq("superseded_id", dead_id)
                .execute()
                .data
            )
            assert audit == [{"successor_id": succ_id}], f"iter {i}: audit {audit}"

        # Non-vacuity: the claimers really were polling throughout, not idle.
        assert attempts >= ITERATIONS * 2, attempts
        print(f"second enqueue outcomes (False=idempotent, True=refused): {dict(second_outcomes)}")
        print(f"claimer polls across {ITERATIONS} iterations: {attempts}")
    finally:
        admin.session.close()
