"""
Test ontology canonical unification across query, ingestion, and domain layers.
Verifies identical case-insensitive normalization and canonical entity resolution.
"""

import pytest

from domain.spiritual_ontology import (
    canonical_entity_id as domain_canonical_entity_id,
)
from rag.nodes.utils import (
    DOCTRINE_SYNONYMS,
)
from rag.nodes.utils import (
    canonical_entity_id as rag_canonical_entity_id,
)
from services.spiritual_ontology import (
    canonical_entity_id as service_canonical_entity_id,
)

REQUIRED_CORE_ENTITIES = {
    "beautiful state": "Beautiful State",
    "suffering state": "Suffering State",
    "four sacred secrets": "Four Sacred Secrets",
    "soul sync": "Soul Sync",
    "deeksha": "Deeksha",
    "ekam": "Ekam",
    "serene mind": "Serene Mind",
    "aham": "Aham",
}


@pytest.mark.parametrize("input_name,expected_canonical", REQUIRED_CORE_ENTITIES.items())
def test_canonical_entity_id_required_entities_lowercase(input_name, expected_canonical):
    """Verify all 8 required core entities resolve to exact canonical IDs."""
    assert domain_canonical_entity_id(input_name) == expected_canonical
    assert service_canonical_entity_id(input_name) == expected_canonical
    assert rag_canonical_entity_id(input_name) == expected_canonical


@pytest.mark.parametrize("input_name,expected_canonical", REQUIRED_CORE_ENTITIES.items())
def test_canonical_entity_id_case_insensitivity(input_name, expected_canonical):
    """Verify uppercase, titlecase, and mixed case strings resolve to canonical entity."""
    assert domain_canonical_entity_id(input_name.upper()) == expected_canonical
    assert domain_canonical_entity_id(input_name.title()) == expected_canonical
    assert service_canonical_entity_id(input_name.upper()) == expected_canonical
    assert rag_canonical_entity_id(input_name.upper()) == expected_canonical

    # Mixed case
    mixed = "".join(c.upper() if i % 2 == 0 else c.lower() for i, c in enumerate(input_name))
    assert domain_canonical_entity_id(mixed) == expected_canonical
    assert service_canonical_entity_id(mixed) == expected_canonical
    assert rag_canonical_entity_id(mixed) == expected_canonical


@pytest.mark.parametrize("input_name,expected_canonical", REQUIRED_CORE_ENTITIES.items())
def test_canonical_entity_id_whitespace_normalization(input_name, expected_canonical):
    """Verify extra whitespace and inner multi-spaces are cleanly normalized."""
    padded = f"   {input_name.replace(' ', '   ')}   "
    assert domain_canonical_entity_id(padded) == expected_canonical
    assert service_canonical_entity_id(padded) == expected_canonical
    assert rag_canonical_entity_id(padded) == expected_canonical


def test_canonical_entity_aliases_coverage():
    """Verify aliases and variants for core entities resolve properly."""
    variants = {
        # Beautiful state variants
        "the beautiful state": "Beautiful State",
        "blissful state": "Beautiful State",
        "state of bliss": "Beautiful State",
        "beautiful_state": "Beautiful State",
        # Suffering state variants
        "the suffering state": "Suffering State",
        "state of suffering": "Suffering State",
        "painful state": "Suffering State",
        # Four Sacred Secrets variants
        "4 sacred secrets": "Four Sacred Secrets",
        "the four sacred secrets": "Four Sacred Secrets",
        "sacred secrets": "Four Sacred Secrets",
        # Soul Sync variants
        "soul synchronization": "Soul Sync",
        "soul sync meditation": "Soul Sync",
        # Deeksha variants
        "diksha": "Deeksha",
        "oneness blessing": "Deeksha",
        "divine blessing": "Deeksha",
        # Ekam variants
        "ekam world": "Ekam",
        "world centre for enlightenment": "Ekam",
        # Serene Mind variants
        "serene mind practice": "Serene Mind",
        "serene mind meditation": "Serene Mind",
        # Aham variants
        "ahamkara": "Aham",
        "ahamkar": "Aham",
        "i-ness": "Aham",
    }
    for alias, expected in variants.items():
        assert domain_canonical_entity_id(alias) == expected
        assert service_canonical_entity_id(alias) == expected
        assert rag_canonical_entity_id(alias) == expected


def test_honorific_stripping():
    """Verify honorific prefixes and suffixes are cleanly resolved to canonical IDs."""
    teacher_variants = {
        "Sri Preethaji": "Sri Preethaji",
        "Guru Preethaji": "Sri Preethaji",
        "Preethaji": "Sri Preethaji",
        "sri preethaji": "Sri Preethaji",
        "Sri Krishnaji": "Sri Krishnaji",
        "Guruji Krishnaji": "Sri Krishnaji",
        "Krishnaji": "Sri Krishnaji",
        "Swami Preethaji": "Sri Preethaji",
    }
    for variant, expected in teacher_variants.items():
        assert domain_canonical_entity_id(variant) == expected
        assert service_canonical_entity_id(variant) == expected
        assert rag_canonical_entity_id(variant) == expected


def test_unmapped_entity_fallback():
    """Verify unmapped concepts retain normalized form without crashing."""
    unmapped = "  unmapped custom concept   "
    assert domain_canonical_entity_id(unmapped) == "unmapped custom concept"
    assert service_canonical_entity_id(unmapped) == "unmapped custom concept"
    assert rag_canonical_entity_id(unmapped) == "unmapped custom concept"

    empty = ""
    assert domain_canonical_entity_id(empty) == ""
    assert service_canonical_entity_id(empty) == ""
    assert rag_canonical_entity_id(empty) == ""


def test_layer_equivalence_parity():
    """Verify complete parity across domain, service, and rag layers."""
    test_suite = [
        "beautiful state",
        "BEAUTIFUL STATE",
        "suffering state",
        "four sacred secrets",
        "soul sync",
        "deeksha",
        "ekam",
        "serene mind",
        "aham",
        "Sri Preethaji",
        "O&O Academy",
        "Bhagavad Gita",
        "random concept",
    ]
    for term in test_suite:
        d_res = domain_canonical_entity_id(term)
        s_res = service_canonical_entity_id(term)
        r_res = rag_canonical_entity_id(term)
        assert d_res == s_res == r_res, (
            f"Drift detected for '{term}': domain={d_res}, service={s_res}, rag={r_res}"
        )


def test_doctrine_synonyms_alignment_with_canonical_id():
    """Verify DOCTRINE_SYNONYMS keys align with canonical_entity_id mappings."""
    for required_key in REQUIRED_CORE_ENTITIES:
        assert required_key in DOCTRINE_SYNONYMS, f"Missing {required_key} in DOCTRINE_SYNONYMS"
        # Each primary entry in DOCTRINE_SYNONYMS should resolve to its canonical entity
        canon = domain_canonical_entity_id(required_key)
        assert canon == REQUIRED_CORE_ENTITIES[required_key]


def test_all_defined_aliases_are_idempotent_and_consistent_across_layers():
    """Every defined alias in CANONICAL_ENTITY_ALIASES resolves idempotently across layers."""
    from domain.spiritual_ontology import CANONICAL_ENTITY_ALIASES

    assert CANONICAL_ENTITY_ALIASES
    for alias, expected_canonical in CANONICAL_ENTITY_ALIASES.items():
        assert alias == alias.strip().lower(), f"Alias '{alias}' must be normalized lowercase"
        d_res = domain_canonical_entity_id(alias)
        s_res = service_canonical_entity_id(alias)
        r_res = rag_canonical_entity_id(alias)
        assert d_res == s_res == r_res == expected_canonical
        assert domain_canonical_entity_id(expected_canonical) == expected_canonical


def test_multilingual_indic_aliases_and_review_packet_parity(tmp_path):
    """Unreviewed Indic aliases stay out of live canonicalization until signed approved."""
    import csv
    import unicodedata
    from pathlib import Path

    from domain.spiritual_ontology import (
        APPROVED_MULTILINGUAL_ALIASES,
        CANONICAL_ENTITY_ALIASES,
        MULTILINGUAL_CONCEPT_ALIASES,
        canonical_candidate_entity_id,
        load_approved_multilingual_aliases,
    )

    assert MULTILINGUAL_CONCEPT_ALIASES
    # NFD/NFKC equivalence on combining characters works across layers on approved terms
    nfd_diacritic = unicodedata.normalize("NFD", "sākṣī bhāva")
    assert domain_canonical_entity_id(nfd_diacritic) == "Witness Awareness"
    assert service_canonical_entity_id(nfd_diacritic) == "Witness Awareness"
    assert rag_canonical_entity_id(nfd_diacritic) == "Witness Awareness"

    # Candidate helper handles NFD Indic scripts for audit/review verification
    nfd_hindi = unicodedata.normalize("NFD", "श्री कृष्णजी")
    assert canonical_candidate_entity_id(nfd_hindi) == "Sri Krishnaji"

    packet_path = (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "reviews"
        / "2026-11-29-multilingual-ontology-aliases.csv"
    )
    assert packet_path.exists()
    with packet_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    languages = {row["language"] for row in rows}
    assert {"hi", "te", "ta", "kn", "ml", "mr", "bn"} <= languages

    def normalize(value):
        return unicodedata.normalize("NFKC", value).strip().lower()

    identities = [
        (normalize(row["script_alias"]), row["canonical_entity"], row["language"]) for row in rows
    ]
    assert len(identities) == len(set(identities))
    assert len({row["id"] for row in rows}) == len(rows)
    packet_pairs = {(alias, target) for alias, target, _locale in identities}
    candidate_pairs = {
        (normalize(alias), CANONICAL_ENTITY_ALIASES[target])
        for alias, target in MULTILINGUAL_CONCEPT_ALIASES.items()
    }
    assert packet_pairs == candidate_pairs
    assert load_approved_multilingual_aliases(packet_path) == APPROVED_MULTILINGUAL_ALIASES
    for row in rows:
        decision = row["reviewer_decision"].strip().lower()
        assert decision in {"", "pending", "approved", "rejected"}
        assert row["source_basis"].strip()
        if decision in {"approved", "rejected"}:
            assert row["reviewer_id"].strip() and row["reviewed_at"].strip()
        norm_alias = normalize(row["script_alias"])
        # Every listed locale must approve the same target for global activation.
        if norm_alias not in APPROVED_MULTILINGUAL_ALIASES:
            assert norm_alias not in CANONICAL_ENTITY_ALIASES
            assert domain_canonical_entity_id(row["script_alias"]) != row["canonical_entity"]
            assert service_canonical_entity_id(row["script_alias"]) != row["canonical_entity"]
            assert rag_canonical_entity_id(row["script_alias"]) != row["canonical_entity"]
        assert canonical_candidate_entity_id(row["script_alias"]) == row["canonical_entity"]

    approved_csv = tmp_path / "approved-aliases.csv"
    approved_csv.write_text(
        "id,language,script_alias,canonical_entity,source_basis,reviewer_decision,reviewer_id,reviewed_at\n"
        "ont-hi-03,hi,एकम,Ekam,domain/spiritual_ontology.py::MULTILINGUAL_CONCEPT_ALIASES,approved,native-hi-1,2026-11-29T16:00:00Z\n"
        "ont-hi-04,hi,सुंदर अवस्था,Beautiful State,domain/spiritual_ontology.py::MULTILINGUAL_CONCEPT_ALIASES,rejected,native-hi-1,2026-11-29T16:00:00Z\n"
        "ont-hi-07,hi,दीक्षा,Deeksha,domain/spiritual_ontology.py::MULTILINGUAL_CONCEPT_ALIASES,approved,,\n",
        encoding="utf-8",
    )
    assert load_approved_multilingual_aliases(approved_csv) == {"एकम": "Ekam"}


def test_multilingual_alias_requires_unanimous_signed_locale_approvals(tmp_path):
    from domain.spiritual_ontology import load_approved_multilingual_aliases

    packet = tmp_path / "locale-approvals.csv"
    packet.write_text(
        "id,language,script_alias,canonical_entity,source_basis,reviewer_decision,reviewer_id,reviewed_at\n"
        "eka-hi,hi,एकम,Ekam,source,approved,reviewer-hi,2026-11-29T16:00:00Z\n"
        "eka-mr,mr,एकम,Ekam,source,approved,reviewer-mr,2026-11-29T16:01:00Z\n"
        "partial-hi,hi,सुंदर अवस्था,Beautiful State,source,approved,reviewer-hi,2026-11-29T16:02:00Z\n"
        "partial-mr,mr,सुंदर अवस्था,Beautiful State,source,pending,,\n"
        "rejected-hi,hi,दीक्षा,Deeksha,source,approved,reviewer-hi,2026-11-29T16:03:00Z\n"
        "rejected-mr,mr,दीक्षा,Deeksha,source,rejected,reviewer-mr,2026-11-29T16:04:00Z\n"
        "conflict-hi,hi,साक्षी भाव,Witness Awareness,source,approved,reviewer-hi,2026-11-29T16:05:00Z\n"
        "conflict-mr,mr,साक्षी भाव,Beautiful State,source,approved,reviewer-mr,2026-11-29T16:06:00Z\n",
        encoding="utf-8",
    )

    assert load_approved_multilingual_aliases(packet) == {"एकम": "Ekam"}
