"""Seed governed first-person passages with real ONNX BGE-M3 vectors for live chat E2E."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

PASSAGES = (
    (
        "dQw4w9WgXcQ",
        "Stillness in daily meditation begins when you notice the breath and allow each thought "
        "to pass without following where it leads.",
    ),
    (
        "jNQXAC9IVRw",
        "During daily meditation you can notice the space between two breaths and return to "
        "that quiet moment whenever attention wanders.",
    ),
)

REVIEWER_ID = "81818181-2222-4222-8222-222222222222"


def seed() -> dict[str, object]:
    from services.embedding_service import EmbeddingService
    from services.first_person_store import FirstPersonStore

    postgrest_url = os.environ.get(
        "SEEKER_LIVE_POSTGREST_URL", "http://editorial-integration-rest:3000"
    ).rstrip("/")
    qdrant_url = os.environ.get("SEEKER_LIVE_QDRANT_URL", "http://qdrant:6333").rstrip("/")
    tenant = os.environ.get("DEFAULT_TENANT_ID", "oneness")
    corpus = os.environ.get("DEFAULT_CORPUS_ID", "oneness")
    collection = os.environ.get("FIRST_PERSON_COLLECTION", "first_person_v1")

    embedder = EmbeddingService()
    encoded_list = [embedder.encode_single_full(text) for _, text in PASSAGES]
    vectors = [list(item["dense"]) for item in encoded_list]
    sparses = [item.get("sparse") or {} for item in encoded_list]
    dimension = len(vectors[0])

    clips: list[dict[str, object]] = []
    with (
        SyncPostgrestClient(postgrest_url) as db,
        closing(QdrantClient(url=qdrant_url, timeout=10)) as qdrant,
    ):
        FirstPersonStore(
            collection=collection, client=qdrant, dimension=dimension
        ).init_collection()
        points: list[models.PointStruct] = []
        for idx, ((vid, text), vec, sp) in enumerate(zip(PASSAGES, vectors, sparses, strict=True)):
            evidence_id = str(uuid4())
            url = f"https://www.youtube.com/watch?v={vid}"
            checksum = hashlib.sha256(text.encode("utf-8")).hexdigest()
            release_id = (
                db.rpc(
                    "register_evidence_source",
                    {
                        "p_corpus_id": corpus,
                        "p_tenant_id": tenant,
                        "p_source_url": url,
                        "p_source_identity": vid,
                        "p_checksum": checksum,
                        "p_spans": [
                            {
                                "evidence_id": evidence_id,
                                "source_id": vid,
                                "source_type": "video",
                                "canonical_uri": url,
                                "source_version": "1",
                                "original_text": text,
                                "source_title": f"Live stillness fixture {idx + 1}",
                                "content_hash": checksum,
                                "start_time_ms": 12000,
                                "end_time_ms": 28000,
                            }
                        ],
                    },
                )
                .execute()
                .data
            )
            db.table("evidence_speaker_reviews").insert(
                {
                    "evidence_id": evidence_id,
                    "teacher_id": "preethaji",
                    "reviewer_id": REVIEWER_ID,
                    "evidence_ref": "synthetic seeker live E2E speaker fixture",
                }
            ).execute()
            db.rpc(
                "approve_source_release",
                {"p_release_id": release_id, "p_approved_by": REVIEWER_ID},
            ).execute()
            db.table("source_releases").update(
                {"rights_status": "licensed", "rights_basis_ref": "synthetic seeker live fixture"}
            ).eq("id", release_id).execute()
            db.rpc("activate_source_release", {"p_release_id": release_id}).execute()

            payload = {
                "evidence_id": evidence_id,
                "release_id": release_id,
                "source_version": "1",
                "video_id": vid,
                "source_url": url,
                "url": f"{url}&t=12s",
                "start_ms": 12000,
                "end_ms": 28000,
                "speaker": "Sri Preethaji",
                "teacher_id": "preethaji",
                "speaker_verified": True,
                "voice_verification_method": "human_listen_v1",
                "is_verbatim": True,
                "first_person_eligible": True,
                "rights_cleared": True,
                "domain_rights_status": "licensed",
                "verbatim_text": text,
                "transcript_hash": checksum,
                "caption_status": "auto_transcript",
            }
            sparse_vec = models.SparseVector(
                indices=[int(k) for k in sp.keys()],
                values=[float(v) for v in sp.values()],
            )
            point_vectors: dict[str, object] = {"passage_dense": vec, "question_dense": vec}
            if sparse_vec.indices:
                point_vectors["passage_sparse"] = sparse_vec
            points.append(models.PointStruct(id=evidence_id, payload=payload, vector=point_vectors))
            clips.append(
                {
                    "evidence_id": evidence_id,
                    "release_id": release_id,
                    "video_id": vid,
                    "verbatim_text": text,
                }
            )
        qdrant.upsert(collection, points)

    return {"collection": collection, "dimension": dimension, "clips": clips}


def withdraw(release_id: str) -> dict[str, str]:
    postgrest_url = os.environ.get(
        "SEEKER_LIVE_POSTGREST_URL", "http://editorial-integration-rest:3000"
    ).rstrip("/")
    with SyncPostgrestClient(postgrest_url) as db:
        db.rpc(
            "withdraw_evidence_release",
            {"p_release_id": release_id, "p_reason": "Seeker live browser withdrawal check"},
        ).execute()
    return {"withdrawn_release_id": release_id}


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "seed"
    if cmd == "seed":
        print(json.dumps(seed()))
    elif cmd == "withdraw":
        if len(sys.argv) < 3:
            raise SystemExit("Usage: seed_seeker_live.py withdraw <release_id>")
        print(json.dumps(withdraw(sys.argv[2])))
    else:
        raise SystemExit(f"Unknown command: {cmd}")


if __name__ == "__main__":
    main()
