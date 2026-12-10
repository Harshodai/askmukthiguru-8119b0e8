"""Single source of the release/ontology/corpus fingerprint every answer cache carries.

Why: the response exact+hot cache bakes this into its key, but the shared
semantic and TurboQuant vector tiers are keyed by embedding similarity, not by
the composite key. They stamp this value on write and compare on read, so an
answer cached under release/ontology/collection N is a miss under N+1.
"""

from __future__ import annotations

import hashlib

from app.config import settings
from app.release_manifest import get_release_manifest


def release_version_scope() -> str:
    manifest = get_release_manifest()
    collection = (
        getattr(settings, "first_person_collection", "")
        or getattr(settings, "qdrant_collection", "")
        or getattr(manifest, "corpus_version", "")
        or "v10"
    )
    prompt_version = getattr(settings, "prompt_version", "v1")
    cache_version = getattr(settings, "cache_key_version", "v2")
    ontology_version = getattr(settings, "ontology_version", "v1")
    version_scope_str = (
        f":rel:{manifest.release_id}:pol:{manifest.policy_version}"
        f":col:{collection}:ont:{ontology_version}:pv:{prompt_version}:cv:{cache_version}"
    )
    if any(
        ":" in part
        for part in (
            manifest.release_id,
            manifest.policy_version,
            collection,
            ontology_version,
            prompt_version,
            cache_version,
        )
    ):
        return f":rel:{hashlib.sha256(version_scope_str.encode()).hexdigest()[:16]}"
    return version_scope_str
