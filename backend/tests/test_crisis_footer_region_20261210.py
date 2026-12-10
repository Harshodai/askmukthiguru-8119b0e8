"""Crisis footer names the region the block is for (2026-12-10).

Why: a US/UK region block (its own call-verified lines since 2026-11-15) ended with
"If you are outside India, ...", which is wrong for a seeker in the US or UK. The
India/default block keeps the owner's 2026-11-07 wording verbatim; a foreign-region
block says "outside <region>". Still no phone number (T4-07). Safety copy: owner
review pending (D-22).

Real: services.crisis_helplines over config/helplines.yaml.
"""

from __future__ import annotations

import re

import pytest

from services import crisis_helplines as ch


@pytest.mark.parametrize("region", [None, "India", "Atlantis"])
def test_default_and_india_keep_owner_wording(region):
    block = ch.format_helplines_block(region=region, verified_only=True)
    assert block.endswith(ch.OUTSIDE_INDIA_LINE)


@pytest.mark.parametrize("region", ["United States", "United Kingdom"])
def test_foreign_region_footer_names_that_region(region):
    block = ch.format_helplines_block(region=region, verified_only=True)
    footer = block.splitlines()[-1]
    assert footer == f"If you are outside {region}, call your local emergency number now."
    assert "India" not in footer
    assert not re.search(r"\d", footer)
    assert block.count("call your local emergency number now.") == 1
