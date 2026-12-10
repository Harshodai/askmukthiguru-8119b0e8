"""Serving-contract separation between the legacy clip store and the fp-context store.

Public-release blocker **B4** (``docs/FIRST_PERSON_PUBLIC_RELEASE_STATUS_2026-10-21.md``):
``FIRST_PERSON_COLLECTION`` and ``FIRST_PERSON_CONTEXT_COLLECTION`` could point
at the same collection, and the legacy clip store filters on
``first_person_eligible`` — a field the fp-context-v1 schema does not carry.
The result was a route that silently served nothing (or, once the harness is
wired, one that reads context records through a legacy path).

This module makes the separation explicit and checkable:

* a **contract file** declares, per collection, its payload schema, its corpus
  version, the payload fields the path requires, and the evidence policy the
  collection is allowed to assert;
* :func:`validate_serving_contract` turns that declaration into a report of
  errors and warnings;
* :func:`assert_startup_safe` decides whether those errors must stop the
  process. In production they always do. Outside production they stop the
  process only when the affected path is actually enabled — otherwise the
  module logs them and the affected route refuses to serve instead of reading
  the wrong schema.

The module is deliberately offline and deterministic: it never contacts
Qdrant, never mutates an alias and never mutates a collection. The optional
live probe (:func:`probe_collection_payload_fields`) is used by the ops
verification script, not by the request path.

Cache fingerprinting
--------------------
The exact-answer cache key must change when *what may be served* changes.
:data:`REQUIRED_FINGERPRINT_COMPONENTS` names the four inputs that must ride
in the serving-policy fingerprint: the collection, its payload schema, its
corpus version and its evidence policy. :func:`fingerprint_components` returns
them so the pipeline and the tests cannot drift apart.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

LEGACY_SCHEMA = "first-person-legacy-clip-v1"
CONTEXT_SCHEMA = "fp-context-v1"

ROLE_LEGACY = "legacy"
ROLE_CONTEXT = "context"

# Fields every legacy clip-store record must carry for the legacy path to be
# schema-compatible at all.
LEGACY_REQUIRED_PAYLOAD_FIELDS: tuple[str, ...] = (
    "first_person_eligible",
    "teacher_id",
    "verbatim_text",
    "video_id",
)

# Fields every fp-context record must carry for the context path to be
# schema-compatible at all.
CONTEXT_REQUIRED_PAYLOAD_FIELDS: tuple[str, ...] = (
    "record_type",
    "source_span_id",
    "parent_unit_id",
    "guru_id",
    "verbatim_text",
    "source_text_hash",
    "transcript_hash",
    "speaker_verified",
    "rights_cleared",
    "corpus_version",
)

# The four serving-policy inputs that must ride in the cache fingerprint.
REQUIRED_FINGERPRINT_COMPONENTS: tuple[str, ...] = (
    "collection",
    "schema",
    "corpus_version",
    "evidence_policy",
)

CONTRACT_SCHEMA = "fp-serving-contract-v1"

DEFAULT_CONTRACT_PATH = "config/first_person_serving_contract.json"


class FirstPersonServingContractError(RuntimeError):
    """Raised when a first-person serving configuration is unsafe."""


@dataclass(frozen=True)
class CollectionContract:
    """The declared contract of one collection."""

    name: str
    schema: str
    role: str
    corpus_version: str
    required_payload_fields: tuple[str, ...]
    evidence_policy: str
    source: str = ""
    # RET-07 / T3-12: optional encoder fingerprint of the index. Empty / 0 means
    # "not declared" and the serve-time encoder check is a no-op for it.
    embedding_model: str = ""
    embedding_dimension: int = 0
    # DATA-06 / T3-02: optional signed collection digest. Empty string means
    # "not declared" and the startup digest check is a no-op for it.
    collection_digest: str = ""
    # DATA-16 / T3-05: optional approved corpus version. When declared, must match
    # corpus_version to guarantee approved version == served version.
    approved_corpus_version: str = ""
    # ADR G8 / G12: legacy collections are scoped to one tenant/corpus and frozen P&K-only.
    tenant_id: str = "oneness"
    corpus_id: str = ""
    frozen_legacy_pnk_only: bool = True

    @property
    def is_legacy(self) -> bool:
        return self.role == ROLE_LEGACY

    @property
    def is_context(self) -> bool:
        return self.role == ROLE_CONTEXT


@dataclass(frozen=True)
class ContractReport:
    """Outcome of validating a serving configuration against the contract."""

    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    legacy_collection: str = ""
    context_collection: str = ""
    legacy_ok: bool = True
    context_ok: bool = True
    fingerprint_components: Mapping[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def raise_if_unsafe(self) -> None:
        if self.errors:
            raise FirstPersonServingContractError(
                "Unsafe first-person serving contract:\n- " + "\n- ".join(self.errors)
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "legacy_collection": self.legacy_collection,
            "context_collection": self.context_collection,
            "legacy_ok": self.legacy_ok,
            "context_ok": self.context_ok,
            "fingerprint_components": dict(self.fingerprint_components),
        }


# ---------------------------------------------------------------------------
# contract loading
# ---------------------------------------------------------------------------
def default_contract_path() -> Path:
    """Resolve the contract file.

    The default sits next to the backend package (``backend/config/…``) so the
    same relative path works on the host and inside the image
    (``COPY backend/ .`` -> ``/app``). An override is passed in by the caller
    (the route and the pipeline read it from ``settings``) — this module never
    reads the environment directly, because every env value must reach the app
    through ``Settings`` (see ``tests/test_settings_guards.py``).
    """
    return Path(__file__).resolve().parents[1] / "config" / "first_person_serving_contract.json"


@lru_cache(maxsize=4)
def load_contract_cached(path: str | None = None) -> dict[str, CollectionContract]:
    """Cached contract loader. Raises on an unreadable/invalid contract."""
    return load_contract(Path(path) if path else default_contract_path())


# ---------------------------------------------------------------------------
# rights register artifact
# ---------------------------------------------------------------------------
# The corpus rights register is a dated, reviewed artifact: rebuilds must pin the
# same file, so its location is one constant rather than a literal repeated in
# the serving pipeline and the corpus builder (a drifted literal would silently
# pin a different file).
RIGHTS_MANIFEST_RELPATH = "audits/evidence/public_release_phase4_rights_manifest_2026-10-22.json"


def rights_manifest_path() -> Path:
    """Absolute path to the pinned rights register (``RIGHTS_MANIFEST_RELPATH``)."""
    p = Path(__file__).resolve().parents[2] / RIGHTS_MANIFEST_RELPATH
    if not p.is_file():
        p_container = Path(__file__).resolve().parents[1] / RIGHTS_MANIFEST_RELPATH
        if p_container.is_file():
            return p_container
    return p


def rights_register_status() -> dict:
    """Presence, sha256 prefix and asset count of the pinned rights register.

    T3-01 (DATA-02): a missing register makes every clip unlicensed, so callers
    (startup check, health payload) need a path-free summary. Never includes the
    filesystem path.
    """
    import hashlib

    candidates = [Path(RIGHTS_MANIFEST_RELPATH), rights_manifest_path()]
    path = next((c for c in candidates if c.is_file()), None)
    if path is None:
        return {"present": False, "asset_count": 0, "sha256_prefix": None}
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
        assets = data.get("assets", []) if isinstance(data, dict) else []
        count = len(assets) if isinstance(assets, list) else 0
    except (OSError, ValueError):
        return {"present": False, "asset_count": 0, "sha256_prefix": None}
    return {
        "present": True,
        "asset_count": count,
        "sha256_prefix": hashlib.sha256(raw).hexdigest()[:12],
    }


def load_contract(path: str | Path) -> dict[str, CollectionContract]:
    """Load and validate the contract file. Fails closed."""
    contract_path = Path(path)
    try:
        raw = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FirstPersonServingContractError(
            f"first-person serving contract is unreadable: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise FirstPersonServingContractError("first-person serving contract must be a JSON object")
    if raw.get("schema") != CONTRACT_SCHEMA:
        raise FirstPersonServingContractError(
            f"first-person serving contract schema must be {CONTRACT_SCHEMA!r}; "
            f"got {raw.get('schema')!r}"
        )
    collections = raw.get("collections")
    if not isinstance(collections, dict) or not collections:
        raise FirstPersonServingContractError(
            "first-person serving contract declares no collections"
        )

    out: dict[str, CollectionContract] = {}
    for name, entry in collections.items():
        if not isinstance(entry, dict):
            raise FirstPersonServingContractError(f"contract entry for {name!r} must be an object")
        schema = str(entry.get("schema") or "")
        role = str(entry.get("role") or "")
        if schema not in (LEGACY_SCHEMA, CONTEXT_SCHEMA):
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has an unknown schema {schema!r}"
            )
        if role not in (ROLE_LEGACY, ROLE_CONTEXT):
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has an unknown role {role!r}"
            )
        expected_fields = (
            LEGACY_REQUIRED_PAYLOAD_FIELDS
            if role == ROLE_LEGACY
            else CONTEXT_REQUIRED_PAYLOAD_FIELDS
        )
        fields = entry.get("required_payload_fields")
        if not isinstance(fields, list) or not fields:
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} declares no required_payload_fields"
            )
        missing = [f for f in expected_fields if f not in fields]
        if missing:
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} omits required payload fields: {missing}"
            )
        enc_model = entry.get("embedding_model", "")
        enc_dim = entry.get("embedding_dimension", 0)
        if not isinstance(enc_model, str):
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has a non-string embedding_model"
            )
        if isinstance(enc_dim, bool) or not isinstance(enc_dim, int) or enc_dim < 0:
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has an invalid embedding_dimension {enc_dim!r}"
            )
        col_digest = entry.get("collection_digest", "")
        if not isinstance(col_digest, str):
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has a non-string collection_digest"
            )
        appr_corpus = entry.get("approved_corpus_version", "")
        if not isinstance(appr_corpus, str):
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has a non-string approved_corpus_version"
            )
        c_tenant = entry.get("tenant_id", "oneness")
        if not isinstance(c_tenant, str) or not c_tenant.strip():
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has an invalid tenant_id {c_tenant!r}"
            )
        c_corpus = entry.get("corpus_id", "")
        if not isinstance(c_corpus, str):
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has a non-string corpus_id"
            )
        c_frozen = entry.get("frozen_legacy_pnk_only", True)
        if not isinstance(c_frozen, bool):
            raise FirstPersonServingContractError(
                f"contract entry for {name!r} has a non-boolean frozen_legacy_pnk_only"
            )
        out[str(name)] = CollectionContract(
            name=str(name),
            schema=schema,
            role=role,
            corpus_version=str(entry.get("corpus_version") or ""),
            required_payload_fields=tuple(str(f) for f in fields),
            evidence_policy=str(entry.get("evidence_policy") or ""),
            source=str(contract_path),
            embedding_model=enc_model.strip(),
            embedding_dimension=enc_dim,
            collection_digest=col_digest.strip(),
            approved_corpus_version=appr_corpus.strip(),
            tenant_id=c_tenant.strip(),
            corpus_id=c_corpus.strip(),
            frozen_legacy_pnk_only=c_frozen,
        )
    return out


# ---------------------------------------------------------------------------
# v10-only mode
# ---------------------------------------------------------------------------
def is_protected_upload_target(collection: str) -> bool:
    """Keep direct uploads out of registered evidence and serving collections."""
    from app.config import settings

    normalized = collection.casefold()
    configured = (
        settings.first_person_collection,
        settings.first_person_context_collection,
        settings.first_person_active_collection,
        settings.canonical_evidence_collection,
    )
    return normalized.startswith(("first_person", "fp_context", "governed_evidence_")) or any(
        normalized == name.strip().casefold() for name in configured if name
    )


def legacy_slot_aliases_context(legacy_collection: object, context_collection: object) -> bool:
    """True when the legacy slot and the context slot name the same collection.

    Only a real ``str`` can alias: a test double or an unset value never does.
    """
    if not isinstance(legacy_collection, str) or not isinstance(context_collection, str):
        return False
    legacy_name = legacy_collection.strip()
    return bool(legacy_name) and legacy_name == context_collection.strip()


def v10_only_mode_active(
    *,
    legacy_collection: object,
    context_collection: object,
    context_harness_enabled: object,
    context_terminal_enabled: object,
) -> bool:
    """True for the owner's v10-only serving posture (2026-10-30).

    All three must hold: the legacy slot names the context collection, the
    context harness is on, and the terminal flag is on. The terminal flag is
    what makes the harness the only reader (``FirstPersonPipeline`` abstains
    instead of falling through to the legacy store). ``is True`` on the
    terminal flag matches the pipeline's own check, so a patched or mock
    settings object cannot switch the mode on.
    """
    return (
        legacy_slot_aliases_context(legacy_collection, context_collection)
        and bool(context_harness_enabled)
        and context_terminal_enabled is True
    )


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------
def encoder_mismatch_errors(
    entries: Iterable[CollectionContract],
    *,
    embedding_model: str,
    embedding_dimension: int,
) -> list[str]:
    """Compare the serve-time encoder with what each entry declares (RET-07)."""
    errors: list[str] = []
    serve_model = str(embedding_model or "").strip()
    for entry in entries:
        if entry.embedding_model and serve_model and entry.embedding_model != serve_model:
            errors.append(
                f"encoder mismatch: collection {entry.name!r} was indexed with "
                f"{entry.embedding_model!r} but the serving encoder is {serve_model!r}"
            )
        if (
            entry.embedding_dimension
            and embedding_dimension
            and entry.embedding_dimension != int(embedding_dimension)
        ):
            errors.append(
                f"encoder mismatch: collection {entry.name!r} has dimension "
                f"{entry.embedding_dimension} but the serving encoder produces "
                f"{int(embedding_dimension)}"
            )
    return errors


def compute_collection_digest(points: Iterable[Any]) -> str:
    """Compute deterministic SHA256 digest of collection points (DATA-06 / T3-02).

    Hash is computed over sorted tuples:
    `{point_id}:{source_text_hash or span_text_sha256 or transcript_hash}`
    prefixed by `count={N};`.
    """
    elements: list[str] = []
    for p in points:
        if isinstance(p, dict):
            pid = str(p.get("id", ""))
            payload = p.get("payload", {}) or {}
        else:
            pid = str(getattr(p, "id", ""))
            payload = getattr(p, "payload", {}) or {}
        thash = str(
            payload.get("span_text_sha256")
            or payload.get("source_text_hash")
            or payload.get("transcript_hash")
            or ""
        )
        elements.append(f"{pid}:{thash}")
    elements.sort()
    header = f"count={len(elements)};"
    body = ",".join(elements)
    return hashlib.sha256((header + body).encode("utf-8")).hexdigest()


def collection_digest_mismatch_errors(
    entries: Iterable[CollectionContract],
    *,
    active_collection_digest: str,
) -> list[str]:
    """Compare active collection digest against declared collection_digest (DATA-06 / T3-02)."""
    errors: list[str] = []
    active_digest = str(active_collection_digest or "").strip()
    if not active_digest:
        return errors
    for entry in entries:
        if entry.collection_digest and entry.collection_digest != active_digest:
            errors.append(
                f"collection digest mismatch: collection {entry.name!r} has signed digest "
                f"{entry.collection_digest!r} but active digest is {active_digest!r}"
            )
    return errors


def approved_corpus_version_mismatch_errors(
    entries: Iterable[CollectionContract],
) -> list[str]:
    """Flag any served collection whose declared corpus_version != approved_corpus_version (DATA-16)."""
    errors: list[str] = []
    for entry in entries:
        if entry.approved_corpus_version and entry.approved_corpus_version != entry.corpus_version:
            errors.append(
                f"Collection {entry.name!r} declared corpus_version '{entry.corpus_version}' "
                f"does not match approved_corpus_version '{entry.approved_corpus_version}' (DATA-16)"
            )
    return errors


def validate_serving_contract(
    *,
    contract: Mapping[str, CollectionContract],
    legacy_collection: str,
    context_collection: str = "",
    context_harness_enabled: bool = False,
    legacy_route_enabled: bool = True,
    context_terminal_enabled: bool = False,
    active_collection: str = "",
    embedding_model: str = "",
    embedding_dimension: int = 0,
    active_collection_digest: str = "",
    scd_fingerprint: Optional[str] = None,
) -> ContractReport:
    """Check a configuration against the declared contract. Never raises.

    ``embedding_model`` / ``embedding_dimension`` are the serve-time encoder. When
    a served collection declares its index encoder in the contract, a different
    serve-time encoder is an error (RET-07): query vectors from another model or
    size cannot be compared with the index. Undeclared fields are not checked.

    ``active_collection`` is the single name the deployment says it serves
    (``FIRST_PERSON_ACTIVE_COLLECTION``). When given it must be declared in the
    contract, and in v10-only posture (harness + terminal on) both slots must equal
    it: a leftover FIRST_PERSON_COLLECTION override naming another collection stops
    startup instead of silently serving it.

    ``context_terminal_enabled`` admits exactly one exception to the
    "two slots, two collections" rule: v10-only mode (see
    :func:`v10_only_mode_active`). There the legacy slot may name the context
    collection, because the legacy path is never reached. Every context-side
    check still runs, and without the harness AND the terminal flag the
    aliasing stays an error.
    """
    errors: list[str] = []
    warnings: list[str] = []

    legacy_name = str(legacy_collection or "").strip()
    context_name = str(context_collection or "").strip()
    v10_only = v10_only_mode_active(
        legacy_collection=legacy_name,
        context_collection=context_name,
        context_harness_enabled=context_harness_enabled,
        context_terminal_enabled=context_terminal_enabled,
    )

    if not legacy_name:
        errors.append("legacy first-person collection must be non-empty")
        legacy_entry: Optional[CollectionContract] = None
    elif v10_only:
        # The legacy slot is an alias of the context collection. Its entry is
        # validated below as the context entry; here we only need it for the
        # fingerprint, and we record that the legacy path is inert.
        legacy_entry = contract.get(legacy_name)
        warnings.append(
            f"v10-only mode: legacy first-person slot aliases context collection "
            f"{legacy_name!r}; the context harness is terminal and no legacy clip is served"
        )
    else:
        legacy_entry = contract.get(legacy_name)
        if legacy_entry is None:
            errors.append(
                f"legacy collection {legacy_name!r} is not declared in the serving contract"
            )
        else:
            if legacy_entry.schema == CONTEXT_SCHEMA:
                errors.append(
                    f"legacy first-person store points at {legacy_name!r}, which is an "
                    "fp-context collection; the legacy path filters on "
                    "first_person_eligible, a field the fp-context schema does not carry"
                )
            if legacy_entry.role != ROLE_LEGACY:
                errors.append(
                    f"legacy first-person store points at {legacy_name!r}, whose declared "
                    f"role is {legacy_entry.role!r} (expected {ROLE_LEGACY!r})"
                )
            if not legacy_entry.required_payload_fields:
                errors.append(
                    f"legacy collection {legacy_name!r} declares no required payload fields"
                )
            if not legacy_entry.corpus_version:
                errors.append(f"legacy collection {legacy_name!r} declares no corpus version")
            if not legacy_entry.evidence_policy:
                errors.append(f"legacy collection {legacy_name!r} declares no evidence policy")

    context_entry: Optional[CollectionContract] = None
    if context_name:
        context_entry = contract.get(context_name)
        if context_entry is None:
            errors.append(
                f"context collection {context_name!r} is not declared in the serving contract"
            )
        else:
            if context_entry.schema == LEGACY_SCHEMA:
                errors.append(
                    f"context first-person store points at {context_name!r}, which is a "
                    "legacy-only collection; the context path requires the fp-context "
                    "parent/child schema"
                )
            if context_entry.role != ROLE_CONTEXT:
                errors.append(
                    f"context first-person store points at {context_name!r}, whose declared "
                    f"role is {context_entry.role!r} (expected {ROLE_CONTEXT!r})"
                )
            if not context_entry.required_payload_fields:
                errors.append(
                    f"context collection {context_name!r} declares no required payload fields"
                )
            if not context_entry.corpus_version:
                errors.append(f"context collection {context_name!r} declares no corpus version")
            if not context_entry.evidence_policy:
                errors.append(f"context collection {context_name!r} declares no evidence policy")
    elif context_harness_enabled:
        errors.append(
            "the first-person context harness is enabled but no context collection is set"
        )

    if legacy_name and context_name and legacy_name == context_name and not v10_only:
        errors.append(
            f"the legacy and context first-person stores both point at {legacy_name!r}; "
            "one collection cannot satisfy two payload schemas"
        )
    if (
        context_entry is not None
        and context_name == V13_SHADOW_COLLECTION
        and not context_entry.collection_digest
    ):
        errors.append(
            f"context collection {V13_SHADOW_COLLECTION!r} must declare a collection_digest (ADR G8)"
        )

    active_name = str(active_collection or "").strip()
    if active_name:
        if active_name not in contract:
            errors.append(
                f"context serving: active collection {active_name!r} is not declared "
                "in the serving contract"
            )
        elif contract[active_name].role != ROLE_CONTEXT:
            errors.append(
                f"context serving: active collection {active_name!r} is a legacy clip store; "
                "FIRST_PERSON_ACTIVE_COLLECTION names the fp-context collection. Roll back with "
                "FIRST_PERSON_COLLECTION=<legacy collection> and the harness flags off"
            )
        if context_harness_enabled and context_terminal_enabled is True:
            for slot, name in (("legacy", legacy_name), ("context", context_name)):
                if name != active_name:
                    errors.append(
                        f"context serving: the {slot} first-person slot is {name!r} but the "
                        f"active collection is {active_name!r}; the context harness is "
                        "terminal, so every slot must serve the active collection "
                        "(unset the override or change FIRST_PERSON_ACTIVE_COLLECTION)"
                    )

    if legacy_route_enabled and legacy_entry is None and legacy_name:
        warnings.append(
            f"legacy first-person route is enabled against undeclared collection "
            f"{legacy_name!r}; it will refuse to serve"
        )

    served_names = {n for n in (legacy_name, context_name, active_name) if n}
    errors.extend(
        encoder_mismatch_errors(
            [contract[n] for n in sorted(served_names) if n in contract],
            embedding_model=embedding_model,
            embedding_dimension=embedding_dimension,
        )
    )
    errors.extend(
        collection_digest_mismatch_errors(
            [contract[n] for n in sorted(served_names) if n in contract],
            active_collection_digest=active_collection_digest,
        )
    )
    errors.extend(
        approved_corpus_version_mismatch_errors(
            [contract[n] for n in sorted(served_names) if n in contract]
        )
    )

    fingerprint = fingerprint_components(legacy_entry, scd_fingerprint=scd_fingerprint)
    missing_fingerprint = [
        key for key in REQUIRED_FINGERPRINT_COMPONENTS if not fingerprint.get(key)
    ]
    if legacy_entry is not None and missing_fingerprint:
        errors.append(
            f"the serving-policy fingerprint is missing required components: {missing_fingerprint}"
        )

    return ContractReport(
        errors=tuple(errors),
        warnings=tuple(warnings),
        legacy_collection=legacy_name,
        context_collection=context_name,
        legacy_ok=not errors,
        context_ok=not errors,
        fingerprint_components=fingerprint,
    )


def fingerprint_components(
    entry: Optional[CollectionContract],
    release_version: Optional[int | str] = None,
    scd_fingerprint: Optional[str] = None,
) -> dict[str, str]:
    """The cache-fingerprint inputs for a collection contract."""
    rel_ver = str(
        release_version
        if release_version is not None
        else (getattr(entry, "release_version", "") or "")
    )
    if entry is None:
        res = {
            "collection": "",
            "schema": "",
            "corpus_version": "",
            "evidence_policy": "",
            "release_version": rel_ver,
        }
    else:
        res = {
            "collection": entry.name,
            "schema": entry.schema,
            "corpus_version": entry.corpus_version,
            "evidence_policy": entry.evidence_policy,
            "release_version": rel_ver,
        }
    if scd_fingerprint:
        res["scd_fingerprint"] = str(scd_fingerprint)
    return res


def assert_startup_safe(
    report: ContractReport,
    *,
    is_production: bool,
    legacy_route_enabled: bool,
    context_harness_enabled: bool,
    context_terminal_enabled: Optional[bool] = None,
    serving_posture: str = "",
) -> None:
    """Fail closed where an unsafe configuration could actually serve.

    * In production the two v10 flags must agree (``context_terminal_enabled``
      is checked only when the caller passes it). Exactly one on is a
      half-applied v10-only rollout: the slot resolver then leaves the legacy
      slot on the v8 clip store, so the process would silently serve v8. Both
      off (the declared ``v8_bridge`` posture) and both on (v10-only) pass.
    * In production every error stops the process: a deployment that cannot
      state which schema it serves must not take traffic at all.
    * Outside production the **context harness** path stops the process when
      its contract is broken, because the harness would otherwise serve
      context records through a mismatched collection.
    * Outside production the **legacy** path does not stop the whole
      application. It fails closed at the path instead: the first-person
      pipeline refuses to serve and reports
      ``serving_contract_violation``. Taking the entire backend down for a
      first-person mis-configuration would be a larger blast radius than the
      defect, and the safe behaviour (serve nothing) is unchanged.

    The path-scoped behaviour is covered by tests, not by assumption.

    ``serving_posture`` (A-32, ``FIRST_PERSON_SERVING_POSTURE``) is an explicit
    assertion, so a mismatch stops the process in every environment: ``v10_only``
    needs both flags on and both slots on ``first_person_v10``; ``v8_bridge``
    needs both flags off. Empty keeps the behaviour above unchanged.
    """
    _check_declared_posture(
        report,
        serving_posture=serving_posture,
        context_harness_enabled=bool(context_harness_enabled),
        context_terminal_enabled=context_terminal_enabled is True,
    )
    if (
        is_production
        and context_terminal_enabled is not None
        and bool(context_harness_enabled) != (context_terminal_enabled is True)
    ):
        raise FirstPersonServingContractError(
            "Unsafe first-person serving configuration in production: "
            "FIRST_PERSON_CONTEXT_HARNESS_ENABLED and FIRST_PERSON_CONTEXT_TERMINAL_ENABLED "
            "must both be true (v10-only) or both be false (v8 rollback); exactly one is on, "
            "which would silently serve the legacy clip store"
        )
    if not report.errors:
        return
    if is_production:
        raise FirstPersonServingContractError(
            "Unsafe first-person serving configuration in production:\n- "
            + "\n- ".join(report.errors)
        )
    if context_harness_enabled and any(
        error.startswith("context") or "fp-context" in error for error in report.errors
    ):
        raise FirstPersonServingContractError(
            "Unsafe first-person context configuration:\n- " + "\n- ".join(report.errors)
        )
    # legacy_route_enabled is intentionally not a raise trigger outside
    # production: the legacy path fails closed on its own (see
    # legacy_store_preflight and FirstPersonPipeline._serving_contract_error).
    _ = legacy_route_enabled


V10_COLLECTION = "first_person_v10"
V12_SHADOW_COLLECTION = "first_person_v12_shadow"
V13_SHADOW_COLLECTION = "first_person_v13_shadow"
POSTURE_V10_ONLY = "v10_only"
POSTURE_V12_SHADOW = "v12_shadow"
POSTURE_V13_SHADOW = "v13_shadow"
POSTURE_V8_BRIDGE = "v8_bridge"

# Production posture, owner decision 2026-11-20/21 (promoted to v13_shadow with corpus gaps added).
# The single machine-readable source; tests/test_production_posture_drift_2026_11_20.py compares
# .railway/railway.ts and backend/.env.example against it. Code defaults in app/config.py
# (min score 3) and the frozen docker-compose.graded.yml are intentionally different.
PRODUCTION_POSTURE: dict[str, str] = {
    "FIRST_PERSON_RELEVANCE_MIN_SCORE": "2",
    "FIRST_PERSON_RELEVANCE_MODEL": "anthropic/claude-haiku-5.5",
    "FIRST_PERSON_SERVING_POSTURE": POSTURE_V13_SHADOW,
    "FIRST_PERSON_ACTIVE_COLLECTION": V13_SHADOW_COLLECTION,
    "FIRST_PERSON_CONTEXT_HARNESS_ENABLED": "true",
    "FIRST_PERSON_CONTEXT_TERMINAL_ENABLED": "true",
    "FIRST_PERSON_ANSWERABILITY_CHECK_ENABLED": "true",
    # Personal-KG retrieval signal (owner decision 2026-12-10): ships OFF. "false" means the
    # deploy config may omit it (code default False); it must never be set true there.
    "PERSONAL_KG_RETRIEVAL_SIGNAL_ENABLED": "false",
}


def assert_legacy_collection_scope_and_freeze(
    entry: CollectionContract,
    *,
    tenant_id: str,
    corpus_id: str | None = None,
    guru_id: str | None = None,
) -> None:
    """Enforce tenant/corpus binding and frozen P&K-only invariant on a legacy contract (ADR G8)."""
    from services.guru_registry import canonical_guru_id, shared_attribution

    clean_tenant = (tenant_id or "").strip().lower()
    if not clean_tenant or clean_tenant != entry.tenant_id.strip().lower():
        raise FirstPersonServingContractError(
            f"Collection {entry.name!r} is scoped to tenant {entry.tenant_id!r}, "
            f"cannot serve tenant {tenant_id!r}"
        )
    if corpus_id is not None and entry.corpus_id and corpus_id.strip() != entry.corpus_id.strip():
        raise FirstPersonServingContractError(
            f"Collection {entry.name!r} is scoped to corpus {entry.corpus_id!r}, "
            f"cannot serve corpus {corpus_id!r}"
        )
    if guru_id and entry.frozen_legacy_pnk_only:
        primary, shared_ids = shared_attribution()
        allowed = set(shared_ids) | ({primary} if primary else set())
        canon = canonical_guru_id(guru_id)
        if canon is None or canon not in allowed:
            raise FirstPersonServingContractError(
                f"Frozen P&K collection {entry.name!r} refuses non-P&K guru_id {guru_id!r}"
            )


def _check_declared_posture(
    report: ContractReport,
    *,
    serving_posture: str,
    context_harness_enabled: bool,
    context_terminal_enabled: bool,
) -> None:
    """Raise when the resolved flags or slots contradict a declared posture (A-32)."""
    flags = (
        f"FIRST_PERSON_CONTEXT_HARNESS_ENABLED={str(context_harness_enabled).lower()}, "
        f"FIRST_PERSON_CONTEXT_TERMINAL_ENABLED={str(context_terminal_enabled).lower()}"
    )
    if serving_posture == POSTURE_V10_ONLY:
        slots = (report.legacy_collection, report.context_collection)
        if context_harness_enabled and context_terminal_enabled and slots == (V10_COLLECTION,) * 2:
            return
        problem = (
            f"needs both flags true and both slots on {V10_COLLECTION!r}; got {flags}, "
            f"FIRST_PERSON_COLLECTION={slots[0]!r}, FIRST_PERSON_CONTEXT_COLLECTION={slots[1]!r}"
        )
    elif serving_posture == POSTURE_V12_SHADOW:
        slots = (report.legacy_collection, report.context_collection)
        if (
            context_harness_enabled
            and context_terminal_enabled
            and slots == (V12_SHADOW_COLLECTION,) * 2
        ):
            return
        problem = (
            f"needs both flags true and both slots on {V12_SHADOW_COLLECTION!r}; got {flags}, "
            f"FIRST_PERSON_COLLECTION={slots[0]!r}, FIRST_PERSON_CONTEXT_COLLECTION={slots[1]!r}"
        )
    elif serving_posture == POSTURE_V13_SHADOW:
        slots = (report.legacy_collection, report.context_collection)
        if (
            context_harness_enabled
            and context_terminal_enabled
            and slots == (V13_SHADOW_COLLECTION,) * 2
        ):
            return
        problem = (
            f"needs both flags true and both slots on {V13_SHADOW_COLLECTION!r}; got {flags}, "
            f"FIRST_PERSON_COLLECTION={slots[0]!r}, FIRST_PERSON_CONTEXT_COLLECTION={slots[1]!r}"
        )
    elif serving_posture == POSTURE_V8_BRIDGE:
        if not context_harness_enabled and not context_terminal_enabled:
            return
        problem = f"needs both flags false; got {flags}"
    elif serving_posture:
        problem = "must be 'v10_only', 'v12_shadow', 'v13_shadow', 'v8_bridge' or empty"
    else:
        return
    raise FirstPersonServingContractError(
        f"FIRST_PERSON_SERVING_POSTURE={serving_posture!r} {problem}"
    )


def legacy_store_preflight(
    *,
    contract: Mapping[str, CollectionContract],
    legacy_collection: str,
    context_collection: str = "",
    context_harness_enabled: bool = False,
    context_terminal_enabled: bool = False,
) -> ContractReport:
    """Check the legacy store's own collection before it searches.

    The legacy route calls this per request (it is a dict lookup, not a network
    call). An incompatible collection means the route refuses to serve instead
    of reading context records through a legacy path.

    The three ``context_*`` arguments matter only for v10-only mode, where the
    legacy slot aliases the context collection. Callers pass them when (and only
    when) the two slots name the same collection; otherwise the check is the
    legacy-only check it always was.
    """
    return validate_serving_contract(
        contract=contract,
        legacy_collection=legacy_collection,
        context_collection=context_collection,
        context_harness_enabled=context_harness_enabled,
        legacy_route_enabled=True,
        context_terminal_enabled=context_terminal_enabled,
    )


# ---------------------------------------------------------------------------
# live probe (ops use only; never on the request path)
# ---------------------------------------------------------------------------
def probe_collection_payload_fields(
    client: Any,
    collection: str,
    required_fields: Iterable[str],
    *,
    sample_size: int = 32,
) -> dict[str, Any]:
    """Read a bounded sample of a collection and report which fields are absent.

    Read-only. Used by the ops verification script to prove that the declared
    required payload fields really exist in the live collection.
    """
    required = list(required_fields)
    records = client.scroll(
        collection_name=collection,
        limit=sample_size,
        with_payload=True,
        with_vectors=False,
    )
    payload_rows = records if isinstance(records, list) else records[0]
    seen_fields: set[str] = set()
    sampled = 0
    for record in payload_rows:
        payload = getattr(record, "payload", None) or {}
        sampled += 1
        seen_fields.update(str(key) for key in payload)
    missing = [name for name in required if name not in seen_fields]
    return {
        "collection": collection,
        "sampled_points": sampled,
        "required_fields": required,
        "missing_fields": missing,
        "compatible": not missing,
    }


# ---------------------------------------------------------------------------
# Guru Co-Identity & Lineage (User Directive 1)
# ---------------------------------------------------------------------------
# Guru Co-Identity (User Directive 1)
# ---------------------------------------------------------------------------
# Ekam founders and co-teachers share one common mission and philosophy.
# In this system, they are ONE COMMON GURU. Co-occurrence of co-teachers
# is recognized as valid Ekam lineage and is NEVER flagged as
# cross_guru_contamination. External gurus remain distinct.


def _shared_lineage_ids() -> frozenset[str]:
    from services.guru_registry import shared_attribution

    primary, ids = shared_attribution()
    out = set(ids or [])
    if primary:
        out.add(primary)
    out.add("ekam")
    return frozenset(out)


EKAM_COIDENTITY_GURU_IDS: frozenset[str] = _shared_lineage_ids()


def is_ekam_coidentity(guru_a: str | None, guru_b: str | None) -> bool:
    """Return True if both gurus belong to the shared Ekam lineage (co-teachers)."""
    ga = (guru_a or "").strip().lower()
    gb = (guru_b or "").strip().lower()
    if not ga or not gb:
        return False
    if ga == gb:
        return True
    shared = _shared_lineage_ids()
    return ga in shared and gb in shared


def validate_guru_lineage(guru_ids: Iterable[str]) -> Optional[str]:
    """Validate guru IDs within a serving unit.

    Founders are co-teachers of Ekam and are recognized as one common guru.
    Spans across both are never flagged as cross_guru_contamination.
    External or cross-tradition teachers return 'cross_guru_contamination'.
    """
    gurus = {str(gid).strip().lower() for gid in guru_ids if gid}
    if not gurus:
        return None
    if len(gurus) == 1:
        return None
    shared = _shared_lineage_ids()
    if gurus.issubset(shared):
        return None
    return "cross_guru_contamination"


__all__ = [
    "CONTEXT_REQUIRED_PAYLOAD_FIELDS",
    "CONTEXT_SCHEMA",
    "CollectionContract",
    "ContractReport",
    "DEFAULT_CONTRACT_PATH",
    "EKAM_COIDENTITY_GURU_IDS",
    "FirstPersonServingContractError",
    "LEGACY_REQUIRED_PAYLOAD_FIELDS",
    "LEGACY_SCHEMA",
    "REQUIRED_FINGERPRINT_COMPONENTS",
    "ROLE_CONTEXT",
    "ROLE_LEGACY",
    "assert_startup_safe",
    "collection_digest_mismatch_errors",
    "compute_collection_digest",
    "fingerprint_components",
    "is_ekam_coidentity",
    "legacy_slot_aliases_context",
    "legacy_store_preflight",
    "load_contract",
    "probe_collection_payload_fields",
    "v10_only_mode_active",
    "validate_guru_lineage",
    "validate_serving_contract",
]
