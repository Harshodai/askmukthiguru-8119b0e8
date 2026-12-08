from dataclasses import replace
from unittest.mock import Mock

import pytest

from domain.evidence_contract import EvidenceCandidate
from services.learning_paths import (
    ReviewedPath,
    ReviewedPrerequisite,
    compile_reviewed_path,
    require_objectives_and_pacing,
)


def candidate(evidence_id, url="https://example.com/teaching"):
    return EvidenceCandidate(
        evidence_id=evidence_id,
        source_id=evidence_id,
        source_title="Teaching",
        source_url=url,
        text="fixture",
        retrieval_source="registry",
    )


def path():
    return ReviewedPath(
        "path",
        "Awareness",
        ("a", "b"),
        (ReviewedPrerequisite("a", "b", "Introduces the foundation", "edge-review", "reviewer"),),
        "path-review",
        "reviewer",
        "approved",
    )


def test_reviewed_path_resolves_current_scope_and_explains_order():
    resolver = Mock()
    resolver.resolve.return_value = {"a": candidate("a"), "b": candidate("b")}
    result = compile_reviewed_path(path(), resolver, tenant_id="tenant", corpus_id="corpus")
    resolver.resolve.assert_called_once_with(["a", "b"], tenant_id="tenant", corpus_id="corpus")
    assert result["steps"][0]["source_url"] == "https://example.com/teaching"
    assert result["steps"][1]["prerequisites"][0]["explanation"] == "Introduces the foundation"


@pytest.mark.parametrize(
    "bad_path",
    [
        replace(path(), status="proposal"),
        replace(path(), reviewer_id=""),
        replace(path(), evidence_ids=("a", "a")),
        replace(
            path(), prerequisites=(ReviewedPrerequisite("b", "a", "reverse", "r", "reviewer"),)
        ),
        replace(path(), prerequisites=(ReviewedPrerequisite("a", "b", "reason", "", "reviewer"),)),
    ],
)
def test_unreviewed_or_invalid_order_is_refused(bad_path):
    with pytest.raises(ValueError):
        compile_reviewed_path(bad_path, Mock(), tenant_id="tenant", corpus_id="corpus")


def test_withdrawal_or_unsafe_url_refuses_the_whole_path():
    resolver = Mock()
    resolver.resolve.return_value = {"a": candidate("a")}
    with pytest.raises(ValueError, match="withdrawn"):
        compile_reviewed_path(path(), resolver, tenant_id="tenant", corpus_id="corpus")
    resolver.resolve.return_value = {"a": candidate("a"), "b": candidate("b", "javascript:bad")}
    with pytest.raises(ValueError, match="URL"):
        compile_reviewed_path(path(), resolver, tenant_id="tenant", corpus_id="corpus")


def test_compiled_path_echoes_reviewer_objectives_and_pacing():
    resolver = Mock()
    resolver.resolve.return_value = {"a": candidate("a"), "b": candidate("b")}
    reviewed = replace(
        path(), objectives=("Notice a thought",), session_minutes=20, sessions_per_week=3
    )
    out = compile_reviewed_path(reviewed, resolver, tenant_id="t", corpus_id="c")
    assert out["objectives"] == ["Notice a thought"]
    assert out["pacing"] == {"session_minutes": 20, "sessions_per_week": 3}


@pytest.mark.parametrize(
    "objectives,minutes,per_week",
    [
        ([], 20, 3),
        (["  "], 20, 3),
        (["ok"], None, 3),
        (["ok"], 20, None),
        (["ok"], 0, 3),
        (["ok"], 241, 3),
        (["ok"], 20, 15),
    ],
)
def test_approval_refused_without_objectives_or_bounded_pacing(objectives, minutes, per_week):
    with pytest.raises(ValueError):
        require_objectives_and_pacing(objectives, minutes, per_week)


def test_valid_objectives_and_pacing_pass():
    require_objectives_and_pacing(["ok"], 20, 3)
