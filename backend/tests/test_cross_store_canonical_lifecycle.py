"""End-to-end cross-store canonical identity & takedown reconciliation tests (Section 21.2)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from domain.evidence_contract import CanonicalEvidenceRecord, SourceType, make_evidence_id
from services.corpus_takedown import CorpusTakedownEngine
from services.evidence_adapters.memgraph_projection import GovernedMemgraphProjection
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection

_PLANNER_PATH = Path(__file__).parents[2] / "scripts/ops/plan_governed_qdrant_release.py"
_PLANNER_SPEC = importlib.util.spec_from_file_location(
    "plan_governed_qdrant_release", _PLANNER_PATH
)
assert _PLANNER_SPEC and _PLANNER_SPEC.loader
_planner = importlib.util.module_from_spec(_PLANNER_SPEC)
_PLANNER_SPEC.loader.exec_module(_planner)


def test_canonical_identity_parity_across_planner_qdrant_memgraph_and_takedown(tmp_path):
    tenant_id = "oneness"
    corpus_id = "askmukthiguru"
    source_id = "src-vid-canon-1"
    release_id = "rel-canon-1"
    text = "Awareness precedes reaction."
    content_hash = hashlib.sha256(text.encode()).hexdigest()
    evidence_id = make_evidence_id(
        source_id=source_id,
        source_version="1",
        segment_version="1",
        locator="chars:0-28",
        text_hash=content_hash,
    )
    record = CanonicalEvidenceRecord(
        evidence_id=evidence_id,
        source_id=source_id,
        source_type=SourceType.VIDEO,
        source_title="Canonical Video",
        canonical_uri="https://youtube.com/watch?v=vid_canon_1",
        original_text=text,
        source_version="1",
        transcript_version="1",
        segment_version="1",
        chunker_version="boundary_v1:chars",
        content_hash=content_hash,
        provenance={"start_char": 0, "end_char": len(text), "release_checksum": "chk-1"},
    )

    row = {
        "evidence_id": record.evidence_id,
        "source_id": record.source_id,
        "tenant_id": tenant_id,
        "corpus_id": corpus_id,
        "source_version": "1",
        "release_version": "1",
        "content_hash": content_hash,
        "computed_content_hash": content_hash,
        "release_checksum": "chk-1",
        "content_checksum": "chk-1",
        "release_id": release_id,
        "chunker_version": record.chunker_version,
        "canonical_uri": record.canonical_uri,
        "source_url": record.canonical_uri,
        "verification_status": "verified",
        "status": "active",
        "withdrawn_at": None,
        "rights_status": "licensed",
        "rights_basis_ref": "license-ref-1",
        "approved_by": "owner-1",
        "approved_at": "2026-12-09T00:00:00Z",
        "speaker_verified": True,
        "teacher_id": "preethaji",
        "reviewer_id": "rev-1",
        "evidence_ref": "ref-1",
        "reviewed_at": "2026-12-09T00:00:00Z",
    }
    checkpoint = _planner.build_checkpoint(
        rows=[row],
        tenant=tenant_id,
        corpus=corpus_id,
        target="governed_evidence_askmukthiguru_r1",
        active_collection="",
        collections=set(),
        aliases=set(),
        dense_dimension=3,
        index_contract={"model": "bge-m3"},
        outbox_watermark=1,
    )
    planned_point_id = checkpoint["expected_points"][0]["point_id"]
    qdrant_proj_client = MagicMock()
    qdrant_proj_client.get_aliases.return_value = SimpleNamespace(aliases=[])
    qdrant_proj_client.get_collection.return_value = SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(vectors={"passage_dense": SimpleNamespace(size=3)})
        )
    )
    q_snap = {
        "tenant_id": tenant_id,
        "corpus_id": corpus_id,
        "evidence_id": evidence_id,
        "release_id": release_id,
        "candidate": {
            "source_id": source_id,
            "source_type": "video",
            "source_title": "Canonical Video",
            "source_url": record.canonical_uri,
            "source_version": "1",
            "content_hash": content_hash,
            "rights_status": "licensed",
            "speaker_verified": True,
            "teacher_id": "preethaji",
            "text": text,
            "start_time": None,
            "end_time": None,
            "page_number": None,
            "chapter": None,
            "language": "en",
            "provenance": {"release_checksum": "chk-1", "start_char": 0, "end_char": len(text)},
        },
    }
    canon_db = MagicMock()
    canon_db.rpc.return_value.execute.return_value.data = q_snap
    projector = GovernedQdrantProjection(
        canon_db,
        qdrant_proj_client,
        "governed_evidence_askmukthiguru_r1",
        lambda _t: [0.1, 0.2, 0.3],
        ensure_indexes=False,
    )
    projector.apply(
        {"id": 10, "delivery_token": "tok", "evidence_id": evidence_id, "release_id": release_id}
    )
    upserted_point = qdrant_proj_client.upsert.call_args.kwargs["points"][0]
    assert upserted_point.id == planned_point_id

    # Memgraph projection uses the same (tenant_id, evidence_id, release_id) identity.
    expected_mg_key = hashlib.sha256(
        json.dumps([tenant_id, evidence_id, release_id]).encode("utf-8")
    ).hexdigest()
    mg_calls = []

    class _Tx:
        def run(self, cypher, **params):
            mg_calls.append((cypher, params))
            m = MagicMock()
            m.single.return_value = {"delivery_id": 10}
            return m

    mg_snapshot = {
        "tenant_id": tenant_id,
        "corpus_id": corpus_id,
        "evidence_id": evidence_id,
        "release_id": release_id,
        "candidate": {
            "source_id": source_id,
            "source_version": "1",
            "teacher_id": "preethaji",
            "rights_status": "licensed",
            "text": text,
            "provenance": {"start_char": 0, "end_char": len(text), "release_checksum": "chk-1"},
        },
        "concepts": [
            {
                "concept_id": "awareness",
                "name": "Awareness",
                "review_ref": "ref-1",
                "reviewer_id": "rev-1",
                "reviewed_at": "2026-12-09T00:00:00Z",
            }
        ],
    }
    assert GovernedMemgraphProjection._reconcile(_Tx(), expected_mg_key, 10, mg_snapshot) is False
    proj_params = next(p for c, p in mg_calls if "SET p:TUTeachingUnit" in c)
    assert proj_params["projection_key"] == expected_mg_key
    assert proj_params["source"]["source_id"] == source_id
    assert proj_params["source"]["release_id"] == release_id

    # Cross-store takedown revokes Qdrant, Memgraph, OKF, and writes durable audit entry.
    q_point = SimpleNamespace(
        id=planned_point_id,
        payload={
            "tenant_id": tenant_id,
            "corpus_id": corpus_id,
            "quality_status": "quarantined",
            "rights_status": "revoked",
        },
    )
    qdrant = MagicMock()
    qdrant.scroll.return_value = ([q_point], None)
    qdrant.retrieve.return_value = [q_point]

    class _MgSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def run(self, cypher, **params):
            m = MagicMock()
            if "remaining" in cypher:
                m.single.return_value = {"remaining": 0}
            else:
                m.single.return_value = {"cnt": 1}
            return m

    okf_dir = tmp_path / "okf"
    (okf_dir / "shared").mkdir(parents=True)
    okf_note = okf_dir / "shared" / "awareness.md"
    okf_note.write_text(
        f"---\ntype: teaching\ntitle: Awareness\ntenant_id: {tenant_id}\ncorpus_id: {corpus_id}\nsource_id: {source_id}\nrights_status: licensed\n---\n\n{text}\n",
        encoding="utf-8",
    )

    engine = CorpusTakedownEngine(
        qdrant_client=qdrant,
        redis_client=MagicMock(
            scan=MagicMock(return_value=(0, [])), exists=MagicMock(return_value=0)
        ),
        supabase_client=MagicMock(
            table=MagicMock(
                return_value=MagicMock(
                    select=MagicMock(
                        return_value=MagicMock(
                            in_=MagicMock(
                                return_value=MagicMock(
                                    order=MagicMock(
                                        return_value=MagicMock(
                                            range=MagicMock(
                                                return_value=MagicMock(
                                                    execute=MagicMock(
                                                        return_value=SimpleNamespace(data=[])
                                                    )
                                                )
                                            )
                                        )
                                    )
                                )
                            )
                        )
                    )
                )
            )
        ),
        audit_log_path=tmp_path / "takedown_audit.jsonl",
        memgraph_driver=SimpleNamespace(session=lambda: _MgSession()),
        okf_dir=okf_dir,
    )
    receipt = engine.takedown(
        source_id,
        "owner withdrawal",
        collections=("governed_evidence_askmukthiguru_r1",),
        tenant_id=tenant_id,
        corpus_id=corpus_id,
    )
    assert receipt["success"] is True
    assert receipt["qdrant"]["quarantined_points"] == 1
    assert receipt["memgraph"]["quarantined_nodes"] == 1
    assert receipt["okf"]["quarantined_entries"] == 1
    assert not okf_note.exists()
