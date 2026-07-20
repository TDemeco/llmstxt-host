from collections.abc import Sequence
from typing import Any

import pytest

from llmstxt_core.manifest_diff import diff_manifests


Entry = tuple[str, str, str | None, bool]
Section = tuple[str, Sequence[Entry]]


def _manifest(
    *sections: Section,
    site_name: str = "Example",
    summary: str = "Example pages.",
) -> dict[str, Any]:
    return {
        "site_name": site_name,
        "summary": summary,
        "sections": [
            {
                "name": section_name,
                "entries": [
                    {"url": url, "name": name, "note": note, "optional": optional}
                    for url, name, note, optional in entries
                ],
            }
            for section_name, entries in sections
        ],
    }


A: Entry = ("https://example.com/a", "A", None, False)
B: Entry = ("https://example.com/b", "B", None, False)
C: Entry = ("https://example.com/c", "C", None, False)
D: Entry = ("https://example.com/d", "D", None, False)
E: Entry = ("https://example.com/e", "E", None, False)


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (
            _manifest(("Docs", [A])),
            _manifest(("Docs", [A, B])),
            {"schema": 1, "entries_added": {"count": 1, "urls": [B[0]]}},
        ),
        (
            _manifest(("Docs", [A, B])),
            _manifest(("Docs", [A])),
            {"schema": 1, "entries_removed": {"count": 1, "urls": [B[0]]}},
        ),
        (
            _manifest(("Docs", [A])),
            _manifest(("Docs", [(A[0], "Renamed", None, False)])),
            {"schema": 1, "entries_renamed": {"count": 1, "urls": [A[0]]}},
        ),
        (
            _manifest(("Docs", [A])),
            _manifest(("Docs", [(A[0], A[1], "New note", False)])),
            {"schema": 1, "notes_changed": {"count": 1, "urls": [A[0]]}},
        ),
        (
            _manifest(("Docs", [B, A]), ("Guides", [C])),
            _manifest(("Docs", [B]), ("Guides", [C, A])),
            {"schema": 1, "entries_moved": {"count": 1, "urls": [A[0]]}},
        ),
        (
            _manifest(("Docs", [A])),
            _manifest(("Docs", [A]), ("Guides", [B])),
            {
                "schema": 1,
                "entries_added": {"count": 1, "urls": [B[0]]},
                "sections_added": ["Guides"],
            },
        ),
        (
            _manifest(("Docs", [A]), ("Guides", [B])),
            _manifest(("Docs", [A])),
            {
                "schema": 1,
                "entries_removed": {"count": 1, "urls": [B[0]]},
                "sections_removed": ["Guides"],
            },
        ),
        (
            _manifest(("Old", [A, B])),
            _manifest(("New", [A, B])),
            {"schema": 1, "sections_renamed": [["Old", "New"]]},
        ),
        (
            _manifest(("Docs", [A]), summary="Old summary"),
            _manifest(("Docs", [A]), summary="New summary"),
            {"schema": 1, "summary_reworded": True},
        ),
        (
            _manifest(("Docs", [A]), site_name="Old name"),
            _manifest(("Docs", [A]), site_name="New name"),
            {"schema": 1, "site_name_changed": True},
        ),
    ],
)
def test_reports_each_rendered_change_category(old, new, expected):
    assert diff_manifests(old, new) == expected


def test_optional_flip_is_also_a_move():
    old = _manifest(("Docs", [B, A]), ("Optional", [C]))
    new = _manifest(("Docs", [B]), ("Optional", [C, A]))

    assert diff_manifests(old, new) == {
        "schema": 1,
        "optional_flips": {"count": 1, "urls": [A[0]]},
        "entries_moved": {"count": 1, "urls": [A[0]]},
    }


def test_raw_optional_flag_does_not_affect_rendered_output():
    old = _manifest(("Docs", [A]))
    new = _manifest(("Docs", [(A[0], A[1], A[2], True)]))

    assert diff_manifests(old, new) == {"schema": 1}


def test_combined_categories_follow_schema_key_order():
    old = _manifest(
        ("Rename old", [A]),
        ("Legacy", [B]),
        ("Docs", [(C[0], "Old C", "Old note", False), D]),
        summary="Old summary",
        site_name="Old name",
    )
    new = _manifest(
        ("Rename new", [A]),
        ("Docs", [(C[0], "New C", "New note", False), E]),
        ("Optional", [D]),
        summary="New summary",
        site_name="New name",
    )

    result = diff_manifests(old, new)

    assert list(result) == [
        "schema",
        "entries_added",
        "entries_removed",
        "entries_renamed",
        "notes_changed",
        "optional_flips",
        "entries_moved",
        "sections_added",
        "sections_removed",
        "sections_renamed",
        "summary_reworded",
        "site_name_changed",
    ]


def test_one_entry_can_move_and_be_renamed():
    old = _manifest(("Docs", [B, A]), ("Guides", [C]))
    new = _manifest(("Docs", [B]), ("Guides", [C, (A[0], "New A", None, False)]))

    assert diff_manifests(old, new) == {
        "schema": 1,
        "entries_renamed": {"count": 1, "urls": [A[0]]},
        "entries_moved": {"count": 1, "urls": [A[0]]},
    }


@pytest.mark.parametrize(
    ("old", "new", "moved"),
    [
        (
            _manifest(("Docs", [A, B])),
            _manifest(("Docs", [B, A])),
            [A[0], B[0]],
        ),
        (
            _manifest(("Docs", [A]), ("Guides", [B])),
            _manifest(("Guides", [B]), ("Docs", [A])),
            [A[0], B[0]],
        ),
        (
            _manifest(("Docs", [A]), ("Guides", [B])),
            _manifest(("Docs", [B]), ("Guides", [A])),
            [A[0], B[0]],
        ),
    ],
)
def test_rendered_reordering_reports_affected_entries_as_moved(old, new, moved):
    assert diff_manifests(old, new) == {
        "schema": 1,
        "entries_moved": {"count": len(moved), "urls": moved},
    }


def test_equal_url_set_section_rename_uses_json_pairs_without_moves():
    old = _manifest(("Z old", [B, A]), ("A old", [C]))
    new = _manifest(("Y new", [B, A]), ("B new", [C]))

    assert diff_manifests(old, new) == {
        "schema": 1,
        "sections_renamed": [["A old", "B new"], ["Z old", "Y new"]],
    }


def test_ambiguous_section_renames_pair_by_normalized_name():
    raw_url = "https://example.com/Test_(unit)"
    encoded_url = "https://example.com/Test_%28unit%29"
    raw_entry = (raw_url, "Test", None, False)
    encoded_entry = (encoded_url, "Test", None, False)
    old = _manifest(("Z old", [raw_entry]), ("A old", [encoded_entry]))
    new = _manifest(("B new", [encoded_entry]), ("Y new", [raw_entry]))

    assert diff_manifests(old, new) == {
        "schema": 1,
        "entries_moved": {"count": 2, "urls": [encoded_url, encoded_url]},
        "sections_renamed": [["A old", "B new"], ["Z old", "Y new"]],
    }


def test_unequal_url_sets_are_added_and_removed_sections_with_shared_moves():
    old = _manifest(("Legacy", [A, B]))
    new = _manifest(("Modern", [A, C]))

    assert diff_manifests(old, new) == {
        "schema": 1,
        "entries_added": {"count": 1, "urls": [C[0]]},
        "entries_removed": {"count": 1, "urls": [B[0]]},
        "entries_moved": {"count": 1, "urls": [A[0]]},
        "sections_added": ["Modern"],
        "sections_removed": ["Legacy"],
    }


@pytest.mark.parametrize("added_count", [20, 21])
def test_url_samples_are_sorted_and_capped_at_twenty(added_count):
    added = [
        (f"https://example.com/{index:02d}", str(index), None, False)
        for index in reversed(range(added_count))
    ]
    old = _manifest(("Docs", [A]))
    new = _manifest(("Docs", [A, *added]))

    assert diff_manifests(old, new) == {
        "schema": 1,
        "entries_added": {
            "count": added_count,
            "urls": sorted(entry[0] for entry in added)[:20],
        },
    }


def test_section_becomes_removed_when_its_last_entry_is_removed():
    old = _manifest(("Docs", [A]), ("Guides", [B]))
    new = _manifest(("Docs", [A]), ("Guides", []))

    assert diff_manifests(old, new) == {
        "schema": 1,
        "entries_removed": {"count": 1, "urls": [B[0]]},
        "sections_removed": ["Guides"],
    }


def test_empty_sections_do_not_change_rendered_section_indexes():
    old = _manifest(("Empty", []), ("Docs", [A]), ("Guides", [B]))
    new = _manifest(("Docs", [A]), ("Another empty", []), ("Guides", [B]))

    assert diff_manifests(old, new) == {"schema": 1}


@pytest.mark.parametrize("sections", ["", {}, None])
def test_present_malformed_section_lists_raise(sections):
    with pytest.raises(TypeError):
        diff_manifests({"sections": sections}, {})


@pytest.mark.parametrize("entries", ["", {}, None])
def test_present_malformed_entry_lists_raise(entries):
    malformed = _manifest(("Docs", [A]))
    malformed["sections"][0]["entries"] = entries

    with pytest.raises(TypeError):
        diff_manifests(malformed, {})


def test_missing_section_and_entry_lists_default_to_empty():
    assert diff_manifests({}, {"sections": [{"name": "Docs"}]}) == {"schema": 1}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            _manifest(("Docs", [(A[0], "Guide[One]", None, False)])),
            _manifest(("Docs", [(A[0], "Guide(One)", None, False)])),
        ),
        (
            _manifest(("Docs", [(A[0], "A  B", None, False)])),
            _manifest(("Docs", [(A[0], " A\nB ", None, False)])),
        ),
        (
            _manifest(("Docs", [(A[0], "AB", None, False)])),
            _manifest(("Docs", [(A[0], "A\x1bB", None, False)])),
        ),
        (
            _manifest(("Docs", [("https://example.com/Test_(unit)", "Test", None, False)])),
            _manifest(("Docs", [("https://example.com/Test_%28unit%29", "Test", None, False)])),
        ),
        (
            _manifest(("Docs", [(A[0], "", None, False)])),
            _manifest(("Docs", [(A[0], A[0], None, False)])),
        ),
        (
            _manifest(("Docs", [(A[0], "A", None, False)])),
            _manifest(("Docs", [(A[0], "A", "", False)])),
        ),
    ],
)
def test_raw_differences_that_render_identically_are_ignored(old, new):
    assert diff_manifests(old, new) == {"schema": 1}


def test_empty_rendered_name_falls_back_to_sanitized_raw_url():
    raw_url = "https://example.com/Test_(unit)"
    old = _manifest(("Docs", [(raw_url, "\x1b", None, False)]))
    new = _manifest(("Docs", [(raw_url, raw_url, None, False)]))

    assert diff_manifests(old, new) == {"schema": 1}


def test_control_only_note_matches_null_empty_and_absent_notes():
    control_only = _manifest(("Docs", [(A[0], A[1], "\x1b", False)]))
    absent = _manifest(("Docs", [A]))
    del absent["sections"][0]["entries"][0]["note"]
    equivalents = [
        _manifest(("Docs", [A])),
        _manifest(("Docs", [(A[0], A[1], "", False)])),
        absent,
    ]

    for equivalent in equivalents:
        assert diff_manifests(control_only, equivalent) == {"schema": 1}


def test_optional_status_uses_the_rendered_section_name():
    old = _manifest(("\x1bOptional", [A]))
    new = _manifest(("Optional", [A]))

    assert diff_manifests(old, new) == {"schema": 1}


def test_site_and_section_text_use_rendered_normalization():
    old = _manifest(("D[ocs]", [A]), site_name="E  x", summary="A\x1bB")
    new = _manifest(("D(ocs)", [A]), site_name=" E\nx ", summary="AB")

    assert diff_manifests(old, new) == {"schema": 1}


def test_duplicate_encoded_urls_remain_ordered_occurrences():
    raw_url = "https://example.com/Test_(unit)"
    encoded_url = "https://example.com/Test_%28unit%29"
    raw_entry = (raw_url, "Test", None, False)
    encoded_entry = (encoded_url, "Test", None, False)

    old = _manifest(("Docs", [raw_entry, encoded_entry]))
    render_identical = _manifest(("Docs", [encoded_entry, raw_entry]))
    one_more = _manifest(("Docs", [raw_entry, encoded_entry, raw_entry]))

    assert diff_manifests(old, render_identical) == {"schema": 1}
    assert diff_manifests(old, one_more) == {
        "schema": 1,
        "entries_added": {"count": 1, "urls": [encoded_url]},
    }
    assert diff_manifests(one_more, _manifest(("Docs", [raw_entry]))) == {
        "schema": 1,
        "entries_removed": {"count": 2, "urls": [encoded_url, encoded_url]},
    }


def test_dictionary_key_insertion_order_does_not_affect_output():
    old = _manifest(("Docs", [A]))
    new = _manifest(("Docs", [(A[0], "Renamed", "Note", False), B]))
    reordered_old = {
        "sections": [
            {
                "entries": [
                    {"optional": False, "note": None, "name": A[1], "url": A[0]},
                ],
                "name": "Docs",
            }
        ],
        "summary": old["summary"],
        "site_name": old["site_name"],
    }
    reordered_new = {
        "summary": new["summary"],
        "sections": [
            {
                "entries": [
                    {"note": "Note", "url": A[0], "optional": False, "name": "Renamed"},
                    {"name": B[1], "url": B[0], "optional": False, "note": None},
                ],
                "name": "Docs",
            }
        ],
        "site_name": new["site_name"],
    }

    assert diff_manifests(old, new) == diff_manifests(reordered_old, reordered_new)
