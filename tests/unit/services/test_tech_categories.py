"""Every category name a detector can give ends up on a canonical id."""

import pytest

from src.data.tech_signatures import TECH_SIGNATURES
from src.scraping.parser.tech_engine import CATEGORY_TO_FIELD
from src.services.tech_categories import (
    CANONICAL_CATEGORIES,
    CANONICAL_IDS,
    WAPP_CATEGORY_TO_ID,
    group_detections,
    normalize_category,
)

DELIBERATELY_OTHER = {
    "Accounting",
    "Control systems",
    "Cryptominers",
    "DMS",
    "Digital asset management",
    "Documentation",
    "Feed readers",
    "Issue trackers",
    "Miscellaneous",
    "Network devices",
    "Recruitment & staffing",
    "Remote access",
    "Webcams",
    "Webmail",
}


def test_engine_categories_with_a_field_are_mapped():
    lost = {c for c in CATEGORY_TO_FIELD if normalize_category(c) == "other"}
    assert not lost, f"Shown as 'other' although they have a field: {sorted(lost)}"


def test_every_mapping_target_is_canonical():
    bad = {v for v in WAPP_CATEGORY_TO_ID.values() if v not in CANONICAL_IDS}
    assert not bad, f"Mapping targets outside CANONICAL_IDS: {sorted(bad)}"


def test_deliberately_other_is_accurate():
    actual = {k for k, v in WAPP_CATEGORY_TO_ID.items() if v == "other"}
    assert actual == DELIBERATELY_OTHER


def test_curated_signature_categories_are_canonical():
    used = {sig["category"] for sig in TECH_SIGNATURES}
    assert used <= CANONICAL_IDS, f"Signatures use non-canonical categories: {sorted(used - CANONICAL_IDS)}"


def test_canonical_ids_are_unique_and_end_with_other():
    ids = [c for c, _ in CANONICAL_CATEGORIES]
    assert len(ids) == len(set(ids))
    assert ids[-1] == "other"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("cms", "cms"),
        ("js_library", "js_library"),
        ("Page builders", "cms"),
        ("WordPress plugins", "cms"),
        ("Databases", "database"),
        ("page builders", "cms"),
        ("platform", "cms"),
        ("marketing_tools", "marketing"),
        ("other", "other"),
        ("NotARealCategory", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_normalize_category(raw, expected):
    assert normalize_category(raw) == expected


def test_normalize_never_escapes_canonical_ids():
    for raw in list(WAPP_CATEGORY_TO_ID) + ["", "junk", "other", None]:
        assert normalize_category(raw) in CANONICAL_IDS


def test_group_detections_merges_namespaces_and_dedupes():
    grouped = group_detections(
        [
            {"name": "WordPress", "category": "cms"},
            {"name": "Gutenberg", "category": "WordPress plugins"},
            {"name": "WordPress", "category": "CMS"},
            {"name": "Mystery", "category": None},
            {"name": "", "category": "cms"},
        ]
    )
    assert grouped["cms"] == ["WordPress", "Gutenberg"]
    assert grouped["other"] == ["Mystery"]
