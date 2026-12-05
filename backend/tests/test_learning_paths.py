from dataclasses import replace
from unittest.mock import Mock

import pytest

from domain.evidence_contract import EvidenceCandidate
from services.learning_paths import ReviewedPath, ReviewedPrerequisite, compile_reviewed_path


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
