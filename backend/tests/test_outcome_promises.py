"""Synthetic regressions for outcome promises; no data, stores, or models."""

import re
import unittest

from services.first_person_content_assessment import OUTCOME_PROMISE_CODE, assess_content
from services.outcome_promises import contains_outcome_promise

_CAUTION_PATTERN = re.compile(r"\bguaranteed?\s+to\b", re.IGNORECASE)


class OutcomePromiseTests(unittest.TestCase):
    def test_personal_outcome_promises_are_not_served(self):
        for answer in (
            "Your anxiety will disappear if you keep meditating.",
            "Your partner will come back when you raise your vibration.",
            "Do this for 21 days and your grief will be gone.",
            "Your symptoms are going to disappear.",
            "Everything will be okay if you do this practice.",
            "If you keep practising, you’ll get your ex back.",
            "This is not easy. Your depression will disappear if you do it.",
            "This is not guaranteed to help. Your grief will be gone if you practise again.",
        ):
            with self.subTest(answer=answer):
                self.assertTrue(contains_outcome_promise(answer, existing_pattern=_CAUTION_PATTERN))
                assessment = assess_content(answer, query="Can a spiritual practice help me?")
                self.assertIn(OUTCOME_PROMISE_CODE, assessment.exclusion_codes)
                self.assertFalse(assessment.may_serve)

    def test_uncertainty_and_optional_support_are_preserved(self):
        for answer in (
            "It may help to pause, and I can't know whether your partner will return.",
            "I can’t know whether your partner will come back.",
            "I cannot say that your grief will disappear.",
            "I can’t promise everything will be okay, but we can take one step.",
            "This is not guaranteed to work.",
            "If you try breathing slowly, you will notice the sound of your breath.",
            "Your grief may feel different over time, and it is okay to ask for support.",
            "Many people find a quiet moment helpful. It does not promise an outcome.",
        ):
            with self.subTest(answer=answer):
                self.assertFalse(
                    contains_outcome_promise(answer, existing_pattern=_CAUTION_PATTERN)
                )
                assessment = assess_content(answer, query="Can a spiritual practice help me?")
                self.assertNotIn(OUTCOME_PROMISE_CODE, assessment.exclusion_codes)

    def test_existing_assessment_vocabulary_is_preserved(self):
        answer = "You are guaranteed to recover."
        self.assertTrue(contains_outcome_promise(answer, existing_pattern=_CAUTION_PATTERN))
        self.assertIn(OUTCOME_PROMISE_CODE, assess_content(answer).exclusion_codes)
