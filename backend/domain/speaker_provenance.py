"""Speaker-verification provenance and the write-time rule that enforces it.

Why this module exists
----------------------
732 live ``first_person_v10`` spans were written ``speaker_verified=true`` with no
record of what produced the claim. A boolean is not evidence. This module names
the evidence keys (P1) and the refusal rule (P2) in one dependency-free place so
the store, the builders and the backfill writer all enforce the same thing.

Stdlib only, on purpose: ``scripts/ops/backfill_v10_voice_method.py`` runs on the
host with ``requests`` and no pydantic, and must be able to import this.

What the rule does and does not do
----------------------------------
* It works on raw payload dicts (the shape Qdrant stores), not on ``SourceSpan``.
* It is a **write-time** rule. It is not a model validator, because the harness
  reads live payloads into ``SourceSpan`` and the 732 spans in the live
  collection must stay readable until the backfill has run.
* It checks that the record is *complete and self-consistent*. It cannot check
  that the audio really scored that cosine; the backfill's post-checks and the
  P6 random audit cover that.
* It never lists a voice score as a "pass" on its own: a score below the
  threshold recorded next to it is refused.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypeGuard

#: ECAPA scored the exact served window (``start_ms-250`` to ``end_ms+250``)
#: against the pinned calibration. Needs the full provenance set below.
METHOD_ECAPA_SPAN_SLICE_V2 = "ecapa_voxceleb_span_slice_v2"
#: Legacy centroid verdict. It has no per-span score, so it is **refused on new writes**
#: (review D3). Spans already stored with it stay readable; the promotion gate counts them
#: (time-boxed exemption, re-score after the graded run).
METHOD_ECAPA_CENTROID_V1 = "ecapa_voxceleb_centroid_v1"
#: Every window in [start_ms, end_ms] must pass the per-window ECAPA floor.
#: Needs the same provenance set as span_slice_v2.
METHOD_ECAPA_WINDOWED_V1 = "ecapa_voxceleb_windowed_v1"
#: A person listened to the served window. Never merged into an automated method.
METHOD_HUMAN_LISTEN_V1 = "human_listen_v1"

KNOWN_METHODS = frozenset(
    {
        METHOD_ECAPA_SPAN_SLICE_V2,
        METHOD_ECAPA_CENTROID_V1,
        METHOD_ECAPA_WINDOWED_V1,
        METHOD_HUMAN_LISTEN_V1,
    }
)

STATUS_VERIFIED = "verified"
STATUS_ECAPA_FAILED = "ecapa_failed"
STATUS_PENDING_VOICE_CHECK = "pending_voice_check"
STATUS_PENDING_LISTEN = "pending_listen"
SPEAKER_VERIFICATION_STATUSES = (
    STATUS_VERIFIED,
    STATUS_ECAPA_FAILED,
    STATUS_PENDING_VOICE_CHECK,
    STATUS_PENDING_LISTEN,
)

WINDOW_CHECK_PASS = "pass"
WINDOW_CHECK_FAIL = "fail"
WINDOW_CHECK_NONE = "no_diarization"
WINDOW_CHECKS = (WINDOW_CHECK_PASS, WINDOW_CHECK_FAIL, WINDOW_CHECK_NONE)

#: Blind-choice options for a human listen (nothing pre-filled in the UI).
REVIEW_CHOICES = ("sri_krishnaji", "sri_preethaji", "host_or_interviewer", "other", "unclear")

#: Flat keys written by an automated verdict (so Qdrant can filter on each).
AUTOMATED_PROVENANCE_KEYS = (
    "voice_verification_method",
    "voice_model_revision",
    "voice_score",
    "voice_margin",
    "voice_threshold_applied",
    "voice_calibration_id",
    "voice_window_check",
    "voice_verified_at",
    "speaker_verification_status",
)

#: Extra keys a human listen records. The automated backfill never writes these.
HUMAN_REVIEW_KEYS = (
    "reviewer_id",
    "reviewed_at",
    "review_guidelines_version",
    "reviewed_audio_sha256",
    "review_choice",
)

_SHA256 = re.compile(r"^[0-9a-f]{64}$")

#: A human listen shorter than this cannot carry a speaker judgement (review D2).
HUMAN_LISTEN_MIN_MS = 2000

_DEFAULT_GURUS_CONFIG = Path(__file__).resolve().parents[1] / "config" / "gurus.yaml"


def _load_confirming_choices(config_path: Path | None = None) -> dict[str, str]:
    """Load canonical teacher -> human-listen confirming choice from config/gurus.yaml.

    Stdlib-only parser so dependency-free host scripts can import this module
    without pydantic or PyYAML while staying single-sourced on gurus.yaml (ADR G3).
    """
    # Why no env override: this module is stdlib-only (cannot import Settings) and the
    # config guard forbids direct env reads outside Settings. GURU_REGISTRY_PATH was read
    # nowhere else and set by no env file, script or test; callers pass config_path instead.
    path = config_path or _DEFAULT_GURUS_CONFIG
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}

    choices: dict[str, str] = {}
    in_gurus = False
    current_id: str | None = None
    current_label: str | None = None
    current_choice: str | None = None

    def _flush() -> None:
        if not current_id:
            return
        choice = current_choice
        if not choice and current_label:
            choice = re.sub(r"[^a-z0-9]+", "_", current_label.strip().casefold()).strip("_")
        if choice:
            choices[current_id] = choice

    for raw_line in text.splitlines():
        stripped = raw_line.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        token = stripped.strip()
        if indent == 0:
            if in_gurus:
                _flush()
                current_id = None
                current_label = None
                current_choice = None
            in_gurus = token.startswith("gurus:")
            continue
        if not in_gurus:
            continue
        if token.startswith("- id:"):
            _flush()
            current_id = token.split(":", 1)[1].strip().strip("'\"").casefold()
            current_label = None
            current_choice = None
        elif current_id is not None:
            if token.startswith("label:"):
                current_label = token.split(":", 1)[1].strip().strip("'\"")
            elif token.startswith("confirming_review_choice:"):
                current_choice = token.split(":", 1)[1].strip().strip("'\"").casefold()
    if in_gurus:
        _flush()
    return choices


#: Which blind choice confirms which teacher. Derived from gurus.yaml (ADR G3).
CONFIRMING_CHOICE: dict[str, str] = _load_confirming_choices()


def teacher_code(*names: Any, confirming_choices: Mapping[str, str] | None = None) -> str | None:
    """Resolve a display/slug teacher name to its canonical registry ID.

    Returns the first name that resolves against ``CONFIRMING_CHOICE`` (or an
    injected mapping), or None. Used by the human-listen rule so the choice is
    compared with the span's own teacher, not just present.
    """
    choices = confirming_choices if confirming_choices is not None else CONFIRMING_CHOICE
    for name in names:
        text = re.sub(r"[\s_-]+", " ", str(name or "")).strip().casefold()
        if text in choices:
            return text
        if text.startswith("sri "):
            stripped = text[4:].strip()
            if stripped in choices:
                return stripped
        underscored = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
        for tid, choice in choices.items():
            if underscored == choice:
                return tid
    return None


#: Code returned when a verified span has no method. Kept as the pre-existing code so the
#: store's earlier error text and tests still match.
CODE_NO_METHOD = "speaker_verified_without_method"


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _finite(value: Any) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _threshold(payload: Mapping[str, Any], key: str) -> float | None:
    applied = payload.get("voice_threshold_applied")
    if isinstance(applied, Mapping) and _finite(applied.get(key)):
        return float(applied[key])
    return None


def speaker_write_violations(
    payload: Mapping[str, Any], *, allow_legacy_centroid: bool = False
) -> list[str]:
    """Reasons a payload may not be written with ``speaker_verified=true``.

    Empty list means the write is allowed. A payload that does not claim a verified
    speaker is always allowed: writing ``speaker_verified=false`` is the safe direction.

    ``allow_legacy_centroid`` is for **reading** stored data (the promotion gate, the backfill
    post-check), never for a new write: a fresh payload claiming the centroid method has no
    per-span evidence behind it and is refused.
    """
    if payload.get("speaker_verified") is not True:
        return []

    method = str(payload.get("voice_verification_method") or "").strip()
    if not method:
        return [CODE_NO_METHOD]
    if method not in KNOWN_METHODS:
        return [f"voice_method_unknown:{method}"]

    if method == METHOD_ECAPA_CENTROID_V1 and not allow_legacy_centroid:
        return [f"legacy_method_refused:{method}"]

    out: list[str] = []

    speaker_teacher = teacher_code(payload.get("speaker_id"))
    guru_teacher = teacher_code(payload.get("guru_id"))
    if speaker_teacher is not None and guru_teacher is not None and speaker_teacher != guru_teacher:
        out.append("speaker_identity_conflicts_with_guru")

    status = payload.get("speaker_verification_status")
    if not _blank(status) and status != STATUS_VERIFIED:
        out.append(f"status_contradicts_flag:{status}")

    if method == METHOD_ECAPA_SPAN_SLICE_V2:
        for key in ("voice_calibration_id", "voice_model_revision"):
            if _blank(payload.get(key)):
                out.append(f"ecapa_missing:{key}")
        score = payload.get("voice_score")
        if not _finite(score):
            out.append("ecapa_missing:voice_score")
        floor = _threshold(payload, "cosine_floor")
        if floor is None:
            # Without the threshold in force at write time the score cannot be judged.
            out.append("ecapa_missing:voice_threshold_applied")
        elif _finite(score) and float(score) < floor:
            out.append("ecapa_score_below_floor")
        # A missing margin must not pass: the margin is what separates the two teachers.
        margin = payload.get("voice_margin")
        margin_floor = _threshold(payload, "margin_threshold")
        if not _finite(margin):
            out.append("ecapa_missing:voice_margin")
        if margin_floor is None:
            out.append("ecapa_missing:margin_threshold")
        if _finite(margin) and margin_floor is not None and float(margin) < margin_floor:
            out.append("ecapa_margin_below_threshold")
        if payload.get("voice_window_check") == WINDOW_CHECK_FAIL:
            out.append("window_check_failed")

    elif method == METHOD_ECAPA_WINDOWED_V1:
        for key in ("voice_calibration_id", "voice_model_revision"):
            if _blank(payload.get(key)):
                out.append(f"ecapa_missing:{key}")
        score = payload.get("voice_score")
        if not _finite(score):
            out.append("ecapa_missing:voice_score")
        floor = _threshold(payload, "cosine_floor")
        if floor is None:
            out.append("ecapa_missing:voice_threshold_applied")
        elif _finite(score) and float(score) < floor:
            out.append("ecapa_score_below_floor")
        margin = payload.get("voice_margin")
        margin_floor = _threshold(payload, "margin_threshold")
        if not _finite(margin):
            out.append("ecapa_missing:voice_margin")
        if margin_floor is None:
            out.append("ecapa_missing:margin_threshold")
        if _finite(margin) and margin_floor is not None and float(margin) < margin_floor:
            out.append("ecapa_margin_below_threshold")
        if payload.get("voice_window_check") == WINDOW_CHECK_FAIL:
            out.append("window_check_failed")

    elif method == METHOD_HUMAN_LISTEN_V1:
        for key in ("reviewer_id", "reviewed_at"):
            if _blank(payload.get(key)):
                out.append(f"human_missing:{key}")
        sha = payload.get("reviewed_audio_sha256")
        if _blank(sha) or not _SHA256.match(str(sha)):
            out.append("human_missing:reviewed_audio_sha256")
        # D2: the recorded choice must confirm THIS span's teacher, and the clip must be long
        # enough to judge. `unclear`, `host_or_interviewer`, `other` or the other teacher's
        # choice are answers that mean "do not verify".
        # The canonical guru attribution controls the review decision. A nested
        # diarization label must not override it; speaker_id is only a fallback
        # for legacy rows that have no recognized guru_id.
        teacher = guru_teacher or speaker_teacher
        choice = payload.get("review_choice")
        if _blank(choice):
            out.append("human_missing:review_choice")
        elif teacher is None:
            out.append("human_teacher_unknown")
        elif choice != CONFIRMING_CHOICE[teacher]:
            out.append(f"human_choice_not_teacher:{choice}")
        start, end = payload.get("start_ms"), payload.get("end_ms")
        if not (_finite(start) and _finite(end)):
            out.append("human_missing:clip_bounds")
        elif float(end) - float(start) < HUMAN_LISTEN_MIN_MS:
            out.append("human_clip_too_short")

    if (
        method in {METHOD_ECAPA_SPAN_SLICE_V2, METHOD_ECAPA_WINDOWED_V1}
        and speaker_teacher is None
        and not _blank(payload.get("speaker_id"))
    ):
        # A choice field alone does not prove anyone listened to the audio. Opaque
        # diarization labels require the separate human_listen_v1 method and its
        # complete reviewer, clip-hash, and confirming-choice evidence.
        out.append("opaque_speaker_requires_human_listen")

    return out


class SpeakerWriteRefused(ValueError):
    """Raised when a write would claim a verified speaker without complete evidence."""

    def __init__(self, span_id: str, violations: list[str]):
        self.span_id = span_id
        self.violations = list(violations)
        super().__init__(f"{violations[0]}: {span_id} (all: {', '.join(violations)})")


def assert_speaker_write_allowed(payload: Mapping[str, Any]) -> None:
    """Raise :class:`SpeakerWriteRefused` unless :func:`speaker_write_violations` is empty."""
    violations = speaker_write_violations(payload)
    if violations:
        span_id = str(payload.get("source_span_id") or payload.get("id") or "?")
        raise SpeakerWriteRefused(span_id, violations)


# --------------------------------------------------------------------------
# Builder helpers (P3)
#
# Both corpus builders turn an ECAPA verdict into the span fields below. They share this
# code so a builder cannot write a verified span the write rule would refuse. Every helper
# returns ``SourceSpan`` keyword arguments and never raises on missing evidence: missing
# evidence yields ``speaker_verified=False`` with ``pending_voice_check``. The span is
# stored, never dropped, and it is never promoted.
# --------------------------------------------------------------------------


def pending_voice_fields() -> dict[str, Any]:
    """Span fields for a span with no usable voice verdict. Safe direction: not verified."""
    return {
        "speaker_verified": False,
        "voice_verification_method": None,
        "speaker_verification_status": STATUS_PENDING_VOICE_CHECK,
    }


def _verified_method(method: str | None) -> str:
    """Name the automated method a verified record may claim.

    Only the two automated ECAPA methods are eligible. An unknown or legacy method
    name (``centroid_v1`` in particular) is not silently relabelled as the modern
    method: it falls back to the span-slice name, which the write rule then refuses
    for any payload that lacks span-slice evidence.
    """
    if method == METHOD_ECAPA_WINDOWED_V1:
        return METHOD_ECAPA_WINDOWED_V1
    return METHOD_ECAPA_SPAN_SLICE_V2


def automated_voice_fields(
    *,
    verified: bool,
    evidence: Mapping[str, Any] | None,
    model_revision: str | None,
    calibration_id: str | None,
    verified_at: str | None = None,
    window_check: str | None = None,
    method: str | None = None,
) -> dict[str, Any]:
    """Span fields for a span scored by an automated ECAPA check.

    ``method`` selects which rule the record must satisfy: the span-slice v2 rule
    (default) or the windowed v1 rule. Both share the same evidence shape.

    ``evidence`` keys: ``cosine``, ``margin``, ``cosine_floor``, ``margin_threshold``.

    ``cosine`` must be the **gated** statistic, not a flattering aggregate: for the
    windowed method that is the *worst* window cosine (the gate is per-window, so a
    mean above the floor with one window below it is not a pass — lesson
    ``L-WINDOW-GATE-SCORES-WITH-ITS-WORST-WINDOW-1``).

    * No score at all -> :func:`pending_voice_fields`.
    * ``verified`` and the record is complete and passes the write rule -> the method
      with the full provenance and status ``verified``.
    * ``verified`` but the record is incomplete (no model revision, no calibration id, no
      threshold, or a score below its own floor) -> :func:`pending_voice_fields`. The
      builder never claims what it cannot back with evidence.
    * not ``verified`` with a score -> ``speaker_verified=False``, status ``ecapa_failed``,
      the evidence recorded, and no method.

    ``voice_verified_at`` names the moment the *claim* was made, so it is stamped only on
    a verified record. A refused span keeps its score and status and carries no
    verification timestamp: the old unconditional stamp made 1,311 refused spans look
    like they had been verified at some point (review F3).
    """
    ev = evidence or {}
    if not _finite(ev.get("cosine")):
        return pending_voice_fields()

    fields: dict[str, Any] = {
        "voice_model_revision": None if _blank(model_revision) else str(model_revision),
        "voice_score": float(ev["cosine"]),
        "voice_margin": float(ev["margin"]) if _finite(ev.get("margin")) else None,
        "voice_calibration_id": None if _blank(calibration_id) else str(calibration_id),
        "voice_verified_at": None,
        "voice_window_check": window_check,
    }
    if _finite(ev.get("cosine_floor")) and _finite(ev.get("margin_threshold")):
        fields["voice_threshold_applied"] = {
            "cosine_floor": float(ev["cosine_floor"]),
            "margin_threshold": float(ev["margin_threshold"]),
        }

    if not verified:
        fields.update(
            speaker_verified=False,
            voice_verification_method=None,
            speaker_verification_status=STATUS_ECAPA_FAILED,
        )
        return fields

    fields.update(
        speaker_verified=True,
        voice_verification_method=_verified_method(method),
        speaker_verification_status=STATUS_VERIFIED,
        voice_verified_at=None if _blank(verified_at) else str(verified_at),
    )
    if speaker_write_violations(fields):
        return pending_voice_fields()
    return fields


def span_slice_voice_fields(
    *,
    verified: bool,
    scored: bool,
    cosine: float,
    margin: float,
    foreign_window_count: int,
    cosine_floor: float,
    margin_threshold: float,
    model_revision: str | None,
    calibration_id: str | None,
    verified_at: str | None,
) -> dict[str, Any]:
    """Span fields from one span-slice verdict of ``build_full_corpus_v10``.

    ``scored`` is False when no embedding exists (no audio, zero norm): the verdict's
    ``cosine=0.0`` is then a placeholder, not a score, so it must not be recorded as one.
    The window check recorded here is the builder's own sliding-window pass over the span
    (``pass`` when the span cleared, ``fail`` when a window fell below the window floor).
    """
    return automated_voice_fields(
        verified=verified,
        evidence=(
            {
                "cosine": cosine,
                "margin": margin,
                "cosine_floor": cosine_floor,
                "margin_threshold": margin_threshold,
            }
            if scored
            else None
        ),
        model_revision=model_revision,
        calibration_id=calibration_id,
        verified_at=verified_at,
        window_check=(
            WINDOW_CHECK_PASS
            if verified
            else (WINDOW_CHECK_FAIL if foreign_window_count > 0 else None)
        ),
    )


def calibration_id_from(data: Mapping[str, Any], raw: bytes) -> str:
    """Name the calibration a verdict used.

    Prefer the pinned ``calibration_revision`` the verdict script wrote. An older calibration
    file has none, so fall back to the sha256 of the file bytes: that still names exactly
    which file produced the floors, which is the point of the field.
    """
    revision = data.get("calibration_revision")
    if not _blank(revision):
        return str(revision)
    return f"file-sha256:{hashlib.sha256(raw).hexdigest()}"
