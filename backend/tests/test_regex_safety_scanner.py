from __future__ import annotations

import importlib.util
from pathlib import Path

# The scanner lives at the repo-root scripts/security/; backend tests run from backend/,
# where `scripts` resolves to backend/scripts (a namespace package), so a dotted import
# fails in CI (ModuleNotFoundError). Load the file by path instead.
_SCANNER = Path(__file__).resolve().parents[2] / "scripts" / "security" / "check_regex_safety.py"
_spec = importlib.util.spec_from_file_location("check_regex_safety", _SCANNER)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
_has_ambiguous_nested_quantifier = _mod._has_ambiguous_nested_quantifier
scan = _mod.scan


def test_scanner_rejects_canonical_unbounded_nested_quantifier() -> None:
    assert _has_ambiguous_nested_quantifier(r"^(a+)+$")


def test_scanner_accepts_bounded_runtime_patterns() -> None:
    assert not _has_ambiguous_nested_quantifier(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})\b")


def test_current_runtime_tree_has_no_known_evil_literals() -> None:
    assert scan() == []
