"""The verified crisis block lists only lines that can answer now (2026-12-10).

Why: the owner call-verified all ten registry lines on 2026-11-15, so the default
verified block grew to every region, SMS shortcodes and office-hours lines under
"If you're in immediate crisis". A seeker in India (the default audience) got US/UK
numbers and lines that may not pick up. The block now matches the chat error card
(src/lib/crisisHelplines.ts ERROR_CARD_CRISIS_LINES): India call-verified 24/7 lines,
Tele-MANAS first, plus OUTSIDE_INDIA_LINE; an explicit US/UK region keeps its own lines.

Real: services.crisis_helplines over the real config/helplines.yaml.
"""

from __future__ import annotations

import pytest

from services import crisis_helplines as ch

INDIA_247 = ["14416", "112", "022 2754 6669", "+91 9999 666 555"]
NOT_NOW = ["9152987821", "044-24640050"]  # iCall (Mon-Sat), Sneha (hours vary)
FOREIGN = ["988", "741741", "116 123", "85258"]


@pytest.mark.parametrize("region", [None, "India", "Atlantis"])
def test_default_and_india_block_is_india_24_7_only(region):
    block = ch.format_helplines_block(region=region, verified_only=True)
    for number in INDIA_247:
        assert number in block, number
    for number in NOT_NOW + FOREIGN:
        assert number not in block, number
    assert block.index("14416") < block.index("022 2754 6669")  # Tele-MANAS first
    assert block.endswith(ch.OUTSIDE_INDIA_LINE)


@pytest.mark.parametrize(
    ("region", "expected"),
    [("United States", ["988", "741741"]), ("United Kingdom", ["116 123", "85258"])],
)
def test_foreign_region_keeps_its_own_verified_lines(region, expected):
    block = ch.format_helplines_block(region=region, verified_only=True)
    for number in expected:
        assert number in block
    assert "14416" not in block


def test_unverified_mode_is_unchanged():
    # verified_only=False is the full directory (admin/reference use); not narrowed.
    block = ch.format_helplines_block()
    for number in INDIA_247 + NOT_NOW + FOREIGN:
        assert number in block
