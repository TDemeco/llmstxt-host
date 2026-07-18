import pathlib

import pytest

from llmstxt_core.linter import validate_generated_output, validate_spec

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

H1_ONLY = "# Example\n"
CANONICAL = (
    "# Example\n\n"
    "> A short summary of the site.\n\n"
    "## Docs\n\n"
    "- [Getting started](https://example.com/docs/start): install and run\n"
    "- [API](https://example.com/docs/api)\n\n"
    "## Optional\n\n"
    "- [Changelog](https://example.com/changelog)\n"
)
FREE_PROSE = (
    "# Example\n\n"
    "> Summary.\n\n"
    "Some free explanatory markdown, allowed by the spec.\n\n"
    "## Docs\n\n"
    "- [A](https://example.com/a)\n"
)
OPTIONAL_NOT_LAST = (
    "# Example\n\n"
    "> Summary.\n\n"
    "## Optional\n\n"
    "- [A](https://example.com/a)\n\n"
    "## Docs\n\n"
    "- [B](https://example.com/b)\n"
)

BOM_FILE = "\ufeff# Example\n"
DUP_SECTIONS = (
    "# Example\n\n"
    "> Summary.\n\n"
    "## Docs\n\n"
    "- [A](https://example.com/a)\n\n"
    "## Docs\n\n"
    "- [B](https://example.com/b)\n"
)

SPEC_VALID = [H1_ONLY, CANONICAL, FREE_PROSE, OPTIONAL_NOT_LAST, BOM_FILE, DUP_SECTIONS]
# Permissive errors are structural only. That means a missing or misplaced H1,
# more than one H1, or an empty file. List-shape problems are warnings, covered below.
SPEC_INVALID = [
    "",
    "No heading at all\n",
    "## Starts with an H2\n",
    "# One\n\n# Two\n",
]
STRICT_INVALID_BUT_SPEC_VALID = [H1_ONLY, FREE_PROSE, OPTIONAL_NOT_LAST, DUP_SECTIONS]


@pytest.mark.parametrize("text", SPEC_VALID)
def test_spec_accepts_valid(text):
    report = validate_spec(text)
    assert report.errors == []
    assert report.warnings == []


@pytest.mark.parametrize("text", SPEC_INVALID)
def test_spec_rejects_invalid(text):
    assert validate_spec(text).errors != []


def test_strict_accepts_canonical():
    report = validate_generated_output(CANONICAL)
    assert report.errors == []
    assert report.warnings == []


@pytest.mark.parametrize("text", STRICT_INVALID_BUT_SPEC_VALID)
def test_strict_is_stricter_than_spec(text):
    assert validate_spec(text).errors == []
    assert validate_generated_output(text).errors != []


# Files in the wild show two documented idioms. One is a " - " dash separator
# carrying a note after the link, the other a plain descriptive bullet with no
# hyperlink. The permissive layer stays faithful to the published grammar and flags both as
# warnings rather than errors.
DASH_NOTE = "# X\n\n> S.\n\n## Docs\n\n- [A](https://example.com/a) - short note\n"
DASH_NOTE_SPACED = "# X\n\n> S.\n\n## Docs\n\n- [A](https://example.com/a)   -   spaced note\n"
PLAIN_BULLET = "# X\n\n> S.\n\n## Docs\n\n- a descriptive bullet without a link\n"

IDIOM_WARNINGS = [DASH_NOTE, DASH_NOTE_SPACED, PLAIN_BULLET]


@pytest.mark.parametrize("text", IDIOM_WARNINGS)
def test_idioms_are_spec_warnings_not_errors(text):
    report = validate_spec(text)
    assert report.errors == []
    assert len(report.warnings) == 1


@pytest.mark.parametrize("text", IDIOM_WARNINGS)
def test_idioms_fail_the_strict_gate(text):
    assert validate_generated_output(text).errors != []


# These list items are neither the dash-note idiom nor a hyphen-free bullet. One
# has trailing junk and the other is a prose bullet carrying an embedded link.
# Neither is a structural violation, so the permissive layer warns on them too.
TRAILING_JUNK = "# X\n\n## Docs\n\n- [broken](https://x.com/a) trailing junk\n"
EMBEDDED_LINK = "# X\n\n## Docs\n\n- see [docs](https://x.com/a) for details\n"

NON_ENTRY_WARNINGS = [TRAILING_JUNK, EMBEDDED_LINK]


@pytest.mark.parametrize("text", NON_ENTRY_WARNINGS)
def test_non_entry_items_are_spec_warnings_not_errors(text):
    report = validate_spec(text)
    assert report.errors == []
    assert len(report.warnings) == 1


@pytest.mark.parametrize("text", NON_ENTRY_WARNINGS)
def test_non_entry_items_fail_the_strict_gate(text):
    assert validate_generated_output(text).errors != []


# A handful of lines shaped like a prominent real file, with dash notes under an
# H3 and plain descriptive bullets under an H2. Conformant with the published
# grammar, but carrying the documented deviations as warnings.
FIELD_SHAPE = (
    "# Example Developer Docs\n\n"
    "This file gives an overview of the developer resources.\n\n"
    "## Available Languages\n\n"
    "- English (en) - 1893 pages - /docs - included below\n"
    "- German (de) - 137 pages - /docs/de - visit site\n\n"
    "## Guides\n\n"
    "- [Overview](https://example.com/docs/overview.md) - platform overview\n"
    "- [Quickstart](https://example.com/docs/quickstart.md)\n"
)


def test_field_shape_is_conformant_with_warnings():
    report = validate_spec(FIELD_SHAPE)
    assert report.errors == []
    assert len(report.warnings) == 3


def test_real_world_file_is_spec_conformant():
    # Snapshot of https://docs.anthropic.com/llms.txt, fetched 2026-07-15. One of
    # the most prominent llms.txt files in the wild, and it deviates from the
    # published grammar in exactly the ways the warning tier exists to report,
    # with 54 dash-note links and 12 plain bullets without a hyperlink.
    text = (FIXTURES / "real_world_llms.txt").read_text()
    report = validate_spec(text)
    assert report.errors == []
    assert len(report.warnings) == 66


MARKER_ONLY = [
    "# \n\n> Summary.\n\n## Docs\n\n- [A](https://example.com/a)\n",
    "# X\n\n> \n\n## Docs\n\n- [A](https://example.com/a)\n",
    "# X\n\n> Summary.\n\n## \n\n- [A](https://example.com/a)\n",
]


@pytest.mark.parametrize("text", MARKER_ONLY)
def test_strict_rejects_marker_only_fields(text):
    assert validate_generated_output(text).errors != []


SECTION_NO_ENTRIES = "# X\n\n> Summary.\n\n## Docs\n"


def test_strict_rejects_section_with_no_entries():
    # A header with no link under it can only come from a broken render, so the
    # strict layer rejects it while the permissive layer stays silent.
    assert validate_spec(SECTION_NO_ENTRIES).errors == []
    errors = validate_generated_output(SECTION_NO_ENTRIES).errors
    assert any("Section has no entries" in e for e in errors)


def test_strict_accepts_sections_that_all_carry_entries():
    # Every H2 in the canonical file has an entry under it, so the empty section
    # rule never fires on a well-formed render.
    report = validate_generated_output(CANONICAL)
    assert report.errors == []


PROSE_IN_SECTION = (
    "# X\n\n> Summary.\n\n## Docs\n\n"
    "Some prose inside the section.\n\n"
    "- [A](https://example.com/a)\n"
)


def test_strict_rejects_prose_inside_section():
    # The permissive layer tolerates prose in a section while the strict layer, which
    # gates our own renders, does not
    assert validate_spec(PROSE_IN_SECTION).errors == []
    assert validate_generated_output(PROSE_IN_SECTION).errors != []


UPPER_SCHEME = "# X\n\n> S.\n\n## Docs\n\n- [A](HTTPS://example.com/a)\n"


def test_uppercase_scheme_accepted_both_layers():
    assert validate_spec(UPPER_SCHEME).errors == []
    assert validate_generated_output(UPPER_SCHEME).errors == []


RELATIVE_LINK = "# X\n\n> S.\n\n## Docs\n\n- [A](/docs/a)\n"


def test_relative_destination_permissive_only():
    assert validate_spec(RELATIVE_LINK).errors == []
    assert validate_generated_output(RELATIVE_LINK).errors != []


# Snapshot of https://llmstxt.org/llms.txt, fetched 2026-07-16. It's the
# proposal's own reference file, clean on both layers including the strict
# one, so it pins the exact shape we render toward.
def test_calibration_llmstxt_org_is_clean_on_both_layers():
    text = (FIXTURES / "llmstxt_org_llms.txt").read_text()
    spec = validate_spec(text)
    assert (spec.errors, spec.warnings) == ([], [])
    strict = validate_generated_output(text)
    assert (strict.errors, strict.warnings) == ([], [])


# Snapshot of https://fastht.ml/docs/llms.txt, fetched 2026-07-16. Its plain
# bullets live in a free prose block before any H2 section, which the
# published grammar allows, so the permissive layer stays silent. The strict
# layer rejects that block: one free prose error plus five bullets it cannot
# read as link entries.
def test_calibration_fasthtml_spec_clean_strict_rejected():
    text = (FIXTURES / "fasthtml_llms.txt").read_text()
    spec = validate_spec(text)
    assert (spec.errors, spec.warnings) == ([], [])
    strict = validate_generated_output(text)
    assert strict.warnings == []
    assert len(strict.errors) == 6
    assert strict.errors[0].startswith("Free prose before first section")
    assert all(e.startswith("Malformed link entry") for e in strict.errors[1:])


def test_control_and_bidi_characters_are_errors():
    for bad in ("\x1b[31m", "\u202e"):
        text = f"# Example\n\n> Summary.\n\n## Docs\n\n- [A{bad}](https://example.com/a)\n"
        report = validate_generated_output(text)
        assert any("Control or bidi" in e for e in report.errors)
