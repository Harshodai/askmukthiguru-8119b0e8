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


def make_packet(
    root: Path, *, fp: dict | None = None, passed: bool = True, tamper: bool = False
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    inputs = (json.dumps({"corpus_fingerprint": fp or FP}) + "\n").encode()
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
    old_fp = {
        "collection": "first_person_v13",
        "points": 2,
        "ids_sha256": "c" * 64,
        "points_sha256": "d" * 64,
    }
    fps = {"first_person_v13": dict(old_fp), FP["collection"]: dict(FP)}
    client, mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_target_fingerprint", lambda name: dict(fps[name]))

    # Step 1: Promote first_person_v13 with a valid packet.
    client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(aliases=[]),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name="first_person_v13")]
        ),
    ]
    assert (
        mgr.atomic_alias_swap(
            "a", "first_person_v13", promotion_packet=make_packet(tmp_path / "p_old", fp=old_fp)
        )["status"]
        == "success"
    )

    # Step 2: Promote first_person_v14 with its packet (records from_fingerprint for v13).
    client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name="first_person_v13")]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
    ]
    out = mgr.atomic_alias_swap("a", FP["collection"], promotion_packet=make_packet(tmp_path / "p"))
    assert out["status"] == "success"

    # Step 3: Valid fingerprinted rollback to v13 needs no packet when alias still points to v14.
    client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name="first_person_v13")]
        ),
    ]
    assert mgr.rollback_alias("a", "first_person_v13")["status"] == "success"


def test_rollback_refuses_arbitrary_stale_and_mismatched_alias_targets(tmp_path, monkeypatch):
    old_fp = {
        "collection": "first_person_v13",
        "points": 2,
        "ids_sha256": "c" * 64,
        "points_sha256": "d" * 64,
    }
    other_fp = {
        "collection": "arbitrary_col",
        "points": 5,
        "ids_sha256": "e" * 64,
        "points_sha256": "f" * 64,
    }
    fps = {
        "first_person_v13": dict(old_fp),
        FP["collection"]: dict(FP),
        "arbitrary_col": dict(other_fp),
    }
    client, mgr = _manager(tmp_path)
    monkeypatch.setattr(mgr, "_target_fingerprint", lambda name: dict(fps[name]))

    # Promote v13 -> v14 so ledger records v13 as a fingerprinted predecessor.
    client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(aliases=[]),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name="first_person_v13")]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name="first_person_v13")]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
    ]
    mgr.atomic_alias_swap(
        "a", "first_person_v13", promotion_packet=make_packet(tmp_path / "p_old", fp=old_fp)
    )
    mgr.atomic_alias_swap("a", FP["collection"], promotion_packet=make_packet(tmp_path / "p_new"))
    client.update_collection_aliases.reset_mock()

    # 1. Arbitrary non-ledger collection without packet is refused.
    client.get_aliases.side_effect = None
    client.get_aliases.return_value = models.CollectionsAliasesResponse(
        aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
    )
    with pytest.raises(FirstPersonReleaseError, match="promotion_packet"):
        mgr.rollback_alias("a", "arbitrary_col")
    client.update_collection_aliases.assert_not_called()

    # 2. Mismatched live alias state (alias moved outside ledger) is refused without packet.
    client.get_aliases.return_value = models.CollectionsAliasesResponse(
        aliases=[models.AliasDescription(alias_name="a", collection_name="external_target")]
    )
    with pytest.raises(FirstPersonReleaseError, match="promotion_packet"):
        mgr.rollback_alias("a", "first_person_v13")
    client.update_collection_aliases.assert_not_called()

    # 3. Stale/drifted fingerprint on the predecessor collection is refused without packet.
    client.get_aliases.return_value = models.CollectionsAliasesResponse(
        aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
    )
    fps["first_person_v13"] = {**old_fp, "points_sha256": "0" * 64}
    with pytest.raises(FirstPersonReleaseError, match="promotion_packet"):
        mgr.rollback_alias("a", "first_person_v13")
    client.update_collection_aliases.assert_not_called()

    # 4. Non-ledger target with a valid matching packet succeeds; invalid packet fails.
    with pytest.raises(FirstPersonReleaseError):
        mgr.rollback_alias(
            "a", "arbitrary_col", promotion_packet=make_packet(tmp_path / "bad_pkt", fp=old_fp)
        )
    client.update_collection_aliases.assert_not_called()

    client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name=FP["collection"])]
        ),
        models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="a", collection_name="arbitrary_col")]
        ),
    ]
    res = mgr.rollback_alias(
        "a", "arbitrary_col", promotion_packet=make_packet(tmp_path / "good_other", fp=other_fp)
    )
    assert res["status"] == "success"
    assert res["collection_name"] == "arbitrary_col"


def _fp(name: str, ch: str) -> dict:
    return {"collection": name, "points": 1, "ids_sha256": ch * 64, "points_sha256": ch * 64}


def test_rollback_to_older_predecessor_needs_packet_and_cas_refuses_moved_alias(
    tmp_path, monkeypatch
):
    client, mgr = _manager(tmp_path)
    fps = {n: _fp(n, c) for n, c in (("v1", "1"), ("v2", "2"), ("v3", "3"))}
    monkeypatch.setattr(mgr, "_target_fingerprint", lambda name: dict(fps[name]))
    # Ledger: v1 -> v2 -> v3. Only v2 is the immediate predecessor of the head v3.
    mgr._append_ledger_entry("a", None, "v1", to_fingerprint=fps["v1"])
    mgr._append_ledger_entry("a", "v1", "v2", from_fingerprint=fps["v1"], to_fingerprint=fps["v2"])
    mgr._append_ledger_entry("a", "v2", "v3", from_fingerprint=fps["v2"], to_fingerprint=fps["v3"])
    at = lambda t: models.CollectionsAliasesResponse(  # noqa: E731
        aliases=[models.AliasDescription(alias_name="a", collection_name=t)]
    )
    client.get_aliases.return_value = at("v3")

    # v1 was served once but is not the immediate predecessor: packet required.
    with pytest.raises(FirstPersonReleaseError, match="immediate predecessor"):
        mgr.rollback_alias("a", "v1")
    client.update_collection_aliases.assert_not_called()

    # CAS: alias moved between validation and swap -> refused, nothing written.
    with pytest.raises(Exception, match="moved"):
        mgr._swap_alias_unchecked("a", "v2", expected_current="v1", check_expected_current=True)
    client.update_collection_aliases.assert_not_called()

    # The immediate predecessor with matching fingerprint rolls back without a packet.
    client.get_aliases.side_effect = [at("v3"), at("v3"), at("v2")]
    assert mgr.rollback_alias("a", "v2")["status"] == "success"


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
