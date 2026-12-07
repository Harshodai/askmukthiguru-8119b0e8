"""Row 26.8.7: nothing that changes what serves may skip the review-packet verdict."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from qdrant_client.http import models

from services.first_person_release import (
    FirstPersonReleaseError,
    validate_first_person_production_contract,
    verify_promotion_packet,
)
from services.qdrant_aliases import QdrantAliasManager

BACKEND = Path(__file__).resolve().parents[1]
FP = {
    "collection": "first_person_v14",
    "points": 3,
    "ids_sha256": "a" * 64,
    "points_sha256": "b" * 64,
}


def make_packet(root: Path, *, passed: bool = True, tamper: bool = False) -> Path:
    root.mkdir()
    inputs = (json.dumps({"corpus_fingerprint": FP}) + "\n").encode()
    (root / "inputs.json").write_bytes(inputs)
    (root / "PROVENANCE.json").write_text(
        json.dumps(
            {"inputs_sha256": hashlib.sha256(inputs).hexdigest(), "mechanical_passed": passed}
        )
    )
    if tamper:
        (root / "inputs.json").write_bytes(inputs + b" ")
    return root


def test_good_packet_passes_and_partial_fingerprint_checks_only_given_keys(tmp_path):
    packet = make_packet(tmp_path / "p")
    verify_promotion_packet(packet, dict(FP))
    verify_promotion_packet(packet, {"collection": FP["collection"]})


@pytest.mark.parametrize(
    "kwargs,fp",
    [
        ({"passed": False}, FP),
        ({"tamper": True}, FP),
        ({}, {**FP, "points_sha256": "c" * 64}),
        ({}, {**FP, "collection": "other"}),
        ({}, {}),
    ],
)
def test_bad_packet_or_fingerprint_raises(tmp_path, kwargs, fp):
    with pytest.raises(FirstPersonReleaseError):
        verify_promotion_packet(make_packet(tmp_path / "p", **kwargs), fp)


def test_missing_packet_raises(tmp_path):
    with pytest.raises(FirstPersonReleaseError):
        verify_promotion_packet(tmp_path / "nope", dict(FP))


def _manager(tmp_path: Path):
    client = MagicMock()
    client.get_aliases.return_value = models.CollectionsAliasesResponse(aliases=[])
    client.update_collection_aliases.return_value = True
    return client, QdrantAliasManager(client=client, ledger_path=str(tmp_path / "ledger.json"))


def test_swap_refuses_without_valid_packet_and_never_touches_aliases(tmp_path, monkeypatch):
    client, mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_target_fingerprint", lambda name: {**FP, "points_sha256": "d" * 64})
    with pytest.raises(FirstPersonReleaseError):
        mgr.atomic_alias_swap("a", FP["collection"], promotion_packet=make_packet(tmp_path / "p"))
    client.update_collection_aliases.assert_not_called()
    with pytest.raises(TypeError):  # the packet is a required argument
        mgr.atomic_alias_swap("a", FP["collection"])  # type: ignore[call-arg]


def test_swap_proceeds_with_matching_packet_and_rollback_is_exempt(tmp_path, monkeypatch):
    client, mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_target_fingerprint", lambda name: dict(FP))
    client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(aliases=[]),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
    ]
    out = mgr.atomic_alias_swap("a", FP["collection"], promotion_packet=make_packet(tmp_path / "p"))
    assert out["status"] == "success"
    # rollback needs no packet
    client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name="old")]
        ),
    ]
    assert mgr.rollback_alias("a", "old")["status"] == "success"


def _cfg(tmp_path, **over):
    base = dict(
        is_production=True,
        first_person_route_enabled=True,
        first_person_mode="retrieval_only",
        first_person_collection=FP["collection"],
        first_person_serve_unregistered=False,
        first_person_answerability_check_enabled=True,
        first_person_calibration_path="",
        first_person_require_promotion_packet=False,
        first_person_promotion_packet_path="",
    )
    base.update(over)
    return SimpleNamespace(**base)


MANIFEST = SimpleNamespace(release_id="rel-1", git_sha="abc123")


def test_startup_flag_off_ignores_packet(tmp_path):
    validate_first_person_production_contract(_cfg(tmp_path), MANIFEST)


def test_startup_flag_on_needs_verified_packet(tmp_path):
    with pytest.raises(Exception, match="PACKET_PATH"):
        validate_first_person_production_contract(
            _cfg(tmp_path, first_person_require_promotion_packet=True), MANIFEST
        )
    bad = make_packet(tmp_path / "bad", passed=False)
    with pytest.raises(Exception, match="mechanical_passed"):
        validate_first_person_production_contract(
            _cfg(
                tmp_path,
                first_person_require_promotion_packet=True,
                first_person_promotion_packet_path=str(bad),
            ),
            MANIFEST,
        )
    good = make_packet(tmp_path / "good")
    validate_first_person_production_contract(
        _cfg(
            tmp_path,
            first_person_require_promotion_packet=True,
            first_person_promotion_packet_path=str(good),
        ),
        MANIFEST,
    )


def test_flag_defaults_off():
    from app.config import Settings

    assert Settings.model_fields["first_person_require_promotion_packet"].default is False


# Only qdrant_aliases.py may move an alias (it holds the packet gate). The release drill
# swaps aliases inside a throwaway drill collection set, never the serving alias, so it is
# the one explicit exception.
ALIAS_WRITE_ALLOWLIST = {"services/qdrant_aliases.py", "scripts/ops/release_corpus_drill.py"}


def test_no_alias_write_outside_qdrant_aliases():
    offenders = []
    for path in list(BACKEND.rglob("*.py")):
        rel = path.relative_to(BACKEND).as_posix()
        if (
            rel.startswith((".venv", "venv", "tests/", "node_modules"))
            or "site-packages" in rel
            or rel in ALIAS_WRITE_ALLOWLIST
        ):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "update_collection_aliases":
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, offenders
