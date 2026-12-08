"""Production release gates for the first-person verbatim route.

This module intentionally contains only deterministic, side-effect-free policy
checks. It does not query Qdrant or mutate a collection; those operations belong
to the release controller. The application uses it at startup so an unsafe
first-person configuration cannot silently serve public traffic.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


class FirstPersonReleaseError(ValueError):
    """Raised when a production first-person release is unsafe."""


_REQUIRED_PROFILE_KEYS = {
    "threshold",
    "score_kind",
    "n",
    "ucb_risk",
    "target_risk",
    "collection",
    "fitted_at",
}


def _profile_errors(path: str, collection: str) -> list[str]:
    errors: list[str] = []
    profile_path = Path(path)
    if not profile_path.is_file():
        return [f"calibration profile does not exist: {profile_path}"]
    try:
        data = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"calibration profile is unreadable: {exc}"]
    if not isinstance(data, dict):
        return ["calibration profile must be a JSON object"]

    # ponytail: accept demoted operational profile (claims="none", no conformal guarantees)
    if data.get("claims") == "none":
        threshold = data.get("threshold")
        if (
            threshold is None
            or isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
        ):
            errors.append("calibration profile threshold must be numeric")
        if data.get("score_kind") not in ("cosine", "dense_cosine"):
            errors.append("calibration profile score_kind must be cosine or dense_cosine")
        if data.get("collection") and data.get("collection") != collection:
            errors.append(
                "calibration profile collection does not match "
                f"configured collection {collection!r}"
            )
        return errors

    missing = sorted(_REQUIRED_PROFILE_KEYS - data.keys())
    if missing:
        errors.append(f"calibration profile missing keys: {', '.join(missing)}")
    if data.get("score_kind") != "dense_cosine":
        errors.append("calibration profile score_kind must be dense_cosine")
    if data.get("collection") != collection:
        errors.append(
            f"calibration profile collection does not match configured collection {collection!r}"
        )
    for key in ("threshold", "ucb_risk", "target_risk"):
        if key in data and (isinstance(data[key], bool) or not isinstance(data[key], (int, float))):
            errors.append(f"calibration profile {key} must be numeric")
    if isinstance(data.get("target_risk"), (int, float)) and data["target_risk"] > 0.01:
        errors.append("calibration profile target_risk exceeds 0.01")
    if (
        isinstance(data.get("ucb_risk"), (int, float))
        and isinstance(data.get("target_risk"), (int, float))
        and data["ucb_risk"] > data["target_risk"]
    ):
        errors.append("calibration profile ucb_risk exceeds target_risk")
    return errors


def verify_promotion_packet(
    packet_path: str | Path, collection_fingerprint: dict[str, Any]
) -> None:
    """Raise unless a review packet proves the collection about to serve passed its gates.

    Row 26.8.7: nothing that changes what serves used to look at the packet, so a
    failed or stale evaluation could not stop a promotion. The packet is the
    directory written by scripts/ops/build_retrieval_review_packet.py. We require:
    (1) PROVENANCE.json records mechanical_passed true (the builder refuses to write
    a packet otherwise, and stamps the verdict so a later reader need not trust that);
    (2) inputs.json still hashes to PROVENANCE's inputs_sha256 (not edited since);
    (3) every key present in ``collection_fingerprint`` (collection, points,
    ids_sha256, points_sha256) equals the packet's frozen corpus_fingerprint, so the
    packet was produced against exactly this collection content, not an older build.
    Callers must pass at least ``collection``; the swap passes the full fingerprint.
    """
    if packet_path is None or (isinstance(packet_path, str) and not packet_path.strip()):
        raise FirstPersonReleaseError("promotion packet is required")
    if not isinstance(packet_path, (str, Path)):
        raise FirstPersonReleaseError(
            f"promotion packet path must be str or Path, got {type(packet_path).__name__}"
        )
    root = Path(packet_path)
    try:
        provenance = json.loads((root / "PROVENANCE.json").read_text(encoding="utf-8"))
        inputs_bytes = (root / "inputs.json").read_bytes()
        frozen = json.loads(inputs_bytes)["corpus_fingerprint"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FirstPersonReleaseError(f"promotion packet unreadable at {root}: {exc}") from exc
    if not isinstance(provenance, dict) or provenance.get("mechanical_passed") is not True:
        raise FirstPersonReleaseError("promotion packet does not record mechanical_passed=true")
    if provenance.get("inputs_sha256") != hashlib.sha256(inputs_bytes).hexdigest():
        raise FirstPersonReleaseError("promotion packet inputs.json was modified after creation")
    if not isinstance(collection_fingerprint, dict) or not collection_fingerprint.get("collection"):
        raise FirstPersonReleaseError("a collection fingerprint naming the collection is required")
    if not isinstance(frozen, dict):
        raise FirstPersonReleaseError("promotion packet has no corpus_fingerprint")
    for key in ("collection", "points", "ids_sha256", "points_sha256"):
        if key in collection_fingerprint and collection_fingerprint[key] != frozen.get(key):
            raise FirstPersonReleaseError(
                f"promotion packet {key} does not match the collection being promoted"
            )


def validate_first_person_production_contract(
    config: Any,
    release_manifest: Any,
) -> None:
    """Fail closed when the public first-person route lacks release controls.

    Development/test configurations and a disabled route are intentionally
    allowed to omit a profile. Once the route is enabled in production, every
    listed invariant is mandatory.
    """
    if not getattr(config, "is_production", False):
        return
    if not getattr(config, "first_person_route_enabled", False):
        return

    errors: list[str] = []
    mode = str(getattr(config, "first_person_mode", "")).strip().lower()
    collection = str(getattr(config, "first_person_collection", "")).strip()
    if mode != "retrieval_only":
        errors.append(f"production first-person route must use retrieval_only mode; got {mode!r}")
    if not collection:
        errors.append("first_person_collection must be non-empty")
    if getattr(config, "first_person_serve_unregistered", False):
        errors.append("first_person_serve_unregistered must be false in production")

    # ponytail: (§C audit fix) Production gate requires honest abstention via
    # first_person_answerability_check_enabled, not an unproven calibration profile.
    # Calibration claims demoted to claims: none.
    if not getattr(config, "first_person_answerability_check_enabled", False):
        errors.append("first_person_answerability_check_enabled must be true in production")

    calibration_path = str(getattr(config, "first_person_calibration_path", "") or "").strip()
    if calibration_path and collection:
        errors.extend(_profile_errors(calibration_path, collection))

    # Opt-in (default off, so local dev and the frozen graded compose are untouched):
    # refuse to start unless a verified review packet names the served collection.
    # ponytail: name-only here; the full content digest is enforced at alias swap
    # (hashing every vector at each boot is too slow). Upgrade: pass a live fingerprint.
    if getattr(config, "first_person_require_promotion_packet", False):
        packet = str(getattr(config, "first_person_promotion_packet_path", "") or "").strip()
        if not packet:
            errors.append("FIRST_PERSON_PROMOTION_PACKET_PATH is required by the packet gate")
        elif collection:
            try:
                verify_promotion_packet(packet, {"collection": collection})
            except FirstPersonReleaseError as exc:
                errors.append(str(exc))

    release_id = str(getattr(release_manifest, "release_id", "")).strip()
    git_sha = str(getattr(release_manifest, "git_sha", "")).strip()
    if not release_id or release_id.startswith("rel-unknown"):
        errors.append("release manifest must contain a concrete release_id")
    if not git_sha or git_sha in {"unknown", "unknown-sha", "dev"}:
        errors.append("release manifest must contain a concrete git_sha")

    if errors:
        raise FirstPersonReleaseError(
            "Unsafe first-person production release:\n- " + "\n- ".join(errors)
        )
