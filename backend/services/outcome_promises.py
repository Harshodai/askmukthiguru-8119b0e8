"""Deterministic English floor for promises in seeker-facing spiritual content.

This is not a semantic safety classifier. Keep each new pattern narrowly tied
to a personal clinical, emotional, relationship, or material outcome; do not
ban future tense, optional practices, or a plain statement of uncertainty.
"""

import re
from unicodedata import normalize

OUTCOME_PROMISE_MODERATION_REASON = "Output moderated: outcome_promise"

# Keep the time/condition around the outcome outside this expression: both
# "if you meditate, your grief will be gone" and its reversed order matter.
_PERSONAL_FUTURE_OUTCOME_RE = re.compile(
    r"\b(?:"
    r"(?:your\s+)?(?:anxiety|grief|depression|trauma|panic\s+attacks?|pain|illness|symptoms?)"
    r"\s+(?:will\b|(?:is|are)\s+going\s+to\b)\s+(?:just\s+)?"
    r"(?:go\s+away|disappear|vanish|end|be\s+(?:gone|over|cured|healed|resolved))"
    r"|your\s+(?:partner|spouse|ex(?:-partner)?)\s+"
    r"(?:will\b|is\s+going\s+to\b)\s+(?:come\s+back|return\s+to\s+you)"
    r"|everything\s+will\s+be\s+(?:okay|all\s+right|alright|fine)"
    r"|you(?:\s+will|'ll)\s+(?:get\s+your\s+(?:partner|spouse|ex)\s+back"
    r"|be\s+(?:cured|healed)\s+of\s+(?:your\s+)?(?:anxiety|depression|grief|trauma|illness)"
    r"|(?:become|get)\s+(?:rich|wealthy))"
    r")\b",
    re.IGNORECASE,
)

# Only remove recognised *local* negation preceding a certainty marker or an
# outcome proposition. An unrelated "not" elsewhere cannot exempt a promise.
_NEGATED_PREFIX_RE = re.compile(
    r"\b(?:not|never|no\s+longer|cannot|can't|can\s+not|don't|do\s+not)\s+"
    r"(?:(?:know|say|promise|predict|guarantee|mean)\s+(?:(?:that|whether|if)\s+)?)?$",
    re.IGNORECASE,
)


def contains_outcome_promise(
    text: str, *, existing_pattern: re.Pattern[str] | None = None
) -> bool:
    """Check new scoped promises plus an optional lane's existing vocabulary."""
    normalized = normalize("NFKC", text).replace("\u2019", "'")
    for pattern in (_PERSONAL_FUTURE_OUTCOME_RE, existing_pattern):
        if pattern is not None and any(
            not _NEGATED_PREFIX_RE.search(normalized[max(0, hit.start() - 48) : hit.start()])
            for hit in pattern.finditer(normalized)
        ):
            return True
    return False
