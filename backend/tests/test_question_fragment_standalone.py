"""A clip that is mostly the seeker's question is not a standalone teaching (2026-12-08 eval, q016)."""

from services.first_person_evidence_policy import _standalone_problem

Q016_CLIP = (
    "How can unity exist when we still feel separation and disconnection? "
    "We unite only when there is a knowing that we are one."
)
REAL_TEACHING_WITH_RHETORICAL_QUESTION = (
    "Why do we suffer when we are surrounded by love? Because we look for love outside us. "
    "When you turn inward and find the source of peace within your own heart, the restlessness "
    "of the mind dissolves naturally and you begin to live in a state of quiet and fullness."
)


def test_question_dominated_fragment_is_rejected() -> None:
    assert _standalone_problem(Q016_CLIP) == "question_fragment"


def test_teaching_that_answers_a_rhetorical_question_is_not_rejected_by_this_rule() -> None:
    assert _standalone_problem(REAL_TEACHING_WITH_RHETORICAL_QUESTION) != "question_fragment"


def test_clip_without_question_mark_is_unaffected() -> None:
    text = (
        "When you turn inward and find the source of peace within your own heart, the restlessness "
        "of the mind dissolves naturally and you begin to live in a state of quiet and fullness."
    )
    assert _standalone_problem(text) != "question_fragment"


if __name__ == "__main__":
    test_question_dominated_fragment_is_rejected()
    test_teaching_that_answers_a_rhetorical_question_is_not_rejected_by_this_rule()
    test_clip_without_question_mark_is_unaffected()
    print("ok")
