"""Seed synthetic authorized video clips and governed Qdrant projections for live E2E."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from domain.evidence_contract import CanonicalEvidenceRecord, SourceType  # noqa: E402
from ingest.caption_timing_intake import register_timed_caption_source  # noqa: E402
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection  # noqa: E402
from services.evidence_governance import EvidenceGovernanceStore  # noqa: E402


def _make_clip(path: Path, *, color: str, freq_hz: int, duration_s: int = 3) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=320x240:r=24:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:sample_rate=44100:duration={duration_s}",
            "-shortest",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _activate_release(
    client: SyncPostgrestClient,
    *,
    release_id: str,
    evidence_id: str,
    teacher: str,
    reviewer: str,
    tag: str,
) -> None:
    client.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": evidence_id,
            "teacher_id": teacher,
            "reviewer_id": reviewer,
            "evidence_ref": f"speaker-{tag}",
        }
    ).execute()
    client.rpc(
        "approve_source_release",
        {"p_release_id": release_id, "p_approved_by": reviewer},
    ).execute()
    client.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": f"rights-{tag}"}
    ).eq("id", release_id).execute()
    client.rpc("activate_source_release", {"p_release_id": release_id}).execute()


def cmd_seed() -> dict[str, object]:
    postgrest_url = os.environ.get(
        "EDITORIAL_LIVE_POSTGREST_URL", "http://editorial-integration-rest:3000"
    ).rstrip("/")
    qdrant_url = os.environ.get("EDITORIAL_LIVE_QDRANT_URL", "http://qdrant:6333").rstrip("/")
    collection = os.environ.get(
        "CANONICAL_EVIDENCE_COLLECTION", "governed_evidence_editorial_live"
    )
    corpus_id = os.environ.get("DEFAULT_CORPUS_ID", "editorial-live")
    tenant_id = os.environ.get("DEFAULT_TENANT_ID", "oneness")
    media_root = Path(os.environ.get("EDITORIAL_MEDIA_ROOT", "/media"))

    client = SyncPostgrestClient(postgrest_url)
    store = EvidenceGovernanceStore(client)
    reviewer = str(uuid4())

    ev_a = str(uuid4())
    ev_b = str(uuid4())
    src_a = str(uuid4())
    src_b = str(uuid4())

    text_a = "Quiet awareness listens without judgment."
    text_b = "Gentle compassion restores balance in daily life."

    span_a = CanonicalEvidenceRecord(
        evidence_id=ev_a,
        source_id=src_a,
        source_type=SourceType.VIDEO,
        source_title="Authorized Practice Clip Alpha",
        canonical_uri=f"https://example.invalid/{src_a}",
        original_text=text_a,
        start_time_ms=0,
        end_time_ms=3000,
        source_version="1",
        content_hash=hashlib.sha256(text_a.encode()).hexdigest(),
    )
    span_b = CanonicalEvidenceRecord(
        evidence_id=ev_b,
        source_id=src_b,
        source_type=SourceType.VIDEO,
        source_title="Authorized Practice Clip Beta",
        canonical_uri=f"https://example.invalid/{src_b}",
        original_text=text_b,
        start_time_ms=0,
        end_time_ms=3000,
        source_version="1",
        content_hash=hashlib.sha256(text_b.encode()).hexdigest(),
    )

    vtt_a = (
        "WEBVTT\n\n"
        "00:00:00.250 --> 00:00:00.750\n"
        "Quiet awareness\n\n"
        "00:00:00.750 --> 00:00:01.250\n"
        "listens\n\n"
        "00:00:01.250 --> 00:00:02.250\n"
        "without judgment.\n"
    )

    rel_a, intake_a = register_timed_caption_source(
        store,
        corpus_id=corpus_id,
        source_identity=src_a,
        tenant_id=tenant_id,
        source_checksum=f"rel-live-{src_a}-v1",
        spans=[span_a],
        vtt_by_evidence_id={ev_a: vtt_a},
    )
    # Deliberately omit timed cues on span B so a clipped render surfaces a real
    # missing-timing coverage gap (`clipped_range_requires_cue_timestamps`).
    rel_b, _ = register_timed_caption_source(
        store,
        corpus_id=corpus_id,
        source_identity=src_b,
        tenant_id=tenant_id,
        source_checksum=f"rel-live-{src_b}-v1",
        spans=[span_b],
    )

    _activate_release(
        client,
        release_id=rel_a,
        evidence_id=ev_a,
        teacher="preethaji",
        reviewer=reviewer,
        tag="live-a",
    )
    _activate_release(
        client,
        release_id=rel_b,
        evidence_id=ev_b,
        teacher="krishnaji",
        reviewer=reviewer,
        tag="live-b",
    )

    sources_dir = media_root / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)
    tmp_a = sources_dir / f"tmp-a-{uuid4()}.mp4"
    tmp_b = sources_dir / f"tmp-b-{uuid4()}.mp4"
    sha_a = _make_clip(tmp_a, color="blue", freq_hz=440, duration_s=3)
    sha_b = _make_clip(tmp_b, color="red", freq_hz=660, duration_s=3)
    clip_a = tmp_a.replace(sources_dir / f"{sha_a}.mp4")
    clip_b = tmp_b.replace(sources_dir / f"{sha_b}.mp4")

    client.table("editorial_media_assets").insert(
        [
            {
                "release_id": rel_a,
                "asset_sha256": sha_a,
                "byte_size": clip_a.stat().st_size,
                "render_grant_ref": "grant-render-live-a",
                "preview_grant_ref": "grant-preview-live-a",
            },
            {
                "release_id": rel_b,
                "asset_sha256": sha_b,
                "byte_size": clip_b.stat().st_size,
                "render_grant_ref": "grant-render-live-b",
                "preview_grant_ref": "grant-preview-live-b",
            },
        ]
    ).execute()

    qdrant = QdrantClient(url=qdrant_url)
    if not qdrant.collection_exists(collection):
        qdrant.create_collection(
            collection_name=collection,
            vectors_config={"passage_dense": VectorParams(size=3, distance=Distance.COSINE)},
        )

    projection = GovernedQdrantProjection(
        client,
        qdrant,
        collection,
        embed=lambda _: [0.9, 0.1, 0.0],
    )
    projected = 0
    while store.dispatch_one("qdrant", projection.apply):
        projected += 1

    manifest = {
        "tenant_id": tenant_id,
        "corpus_id": corpus_id,
        "collection": collection,
        "projected_count": projected,
        "evidence_a": {
            "evidence_id": ev_a,
            "source_id": src_a,
            "release_id": rel_a,
            "asset_sha256": sha_a,
            "title": "Authorized Practice Clip Alpha",
            "text": text_a,
            "intake_coverage": intake_a["spans"][0]["coverage"],
        },
        "evidence_b": {
            "evidence_id": ev_b,
            "source_id": src_b,
            "release_id": rel_b,
            "asset_sha256": sha_b,
            "title": "Authorized Practice Clip Beta",
            "text": text_b,
        },
    }
    (media_root / "seed_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def cmd_withdraw(release_id: str, reason: str) -> dict[str, str]:
    postgrest_url = os.environ.get(
        "EDITORIAL_LIVE_POSTGREST_URL", "http://editorial-integration-rest:3000"
    ).rstrip("/")
    client = SyncPostgrestClient(postgrest_url)
    client.rpc(
        "withdraw_evidence_release",
        {"p_release_id": release_id, "p_reason": reason},
    ).execute()
    return {"status": "withdrawn", "release_id": release_id, "reason": reason}


def main() -> int:
    parser = argparse.ArgumentParser(description="Disposable editorial live E2E fixture CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed")
    w = sub.add_parser("withdraw")
    w.add_argument("--release-id", required=True)
    w.add_argument("--reason", default="e2e synthetic withdrawal")
    args = parser.parse_args()
    if args.command == "seed":
        print(json.dumps(cmd_seed()))
    elif args.command == "withdraw":
        print(json.dumps(cmd_withdraw(args.release_id, args.reason)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
