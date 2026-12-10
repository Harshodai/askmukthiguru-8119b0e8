"""Spec 18.3: the runtime-critical durability/governance flags must be discoverable in .env.example.

Why: these flags change where editorial state lives, whether rights are enforced at
publication and whether the comprehension journey is on; an operator copying
.env.example must see them (commented defaults are enough - values mirror Settings).
"""

import re
from pathlib import Path

from app.config import Settings

_KEYS = (
    "EDITORIAL_PERSISTENCE_ENABLED",
    "CORPUS_PUBLICATION_ENFORCEMENT_ENABLED",
    "FEDERATED_INGEST_ENABLED",
    "CANONICAL_MEMORY_ENABLED",
    "SEEKER_COMPREHENSION_RECOVERY_ENABLED",
)
_TEXT = (Path(__file__).resolve().parents[1] / ".env.example").read_text()


def test_critical_flags_documented_with_settings_default():
    for key in _KEYS:
        m = re.search(rf"^\s*#?\s*{key}=(\w*)\s*$", _TEXT, re.M)
        assert m, f"{key} missing from backend/.env.example"
        default = Settings.model_fields[key.lower()].default
        assert m.group(1).lower() == str(default).lower(), f"{key} example != Settings default"
