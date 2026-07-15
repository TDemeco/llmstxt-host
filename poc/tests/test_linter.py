import pytest

from llmstxt_core.linter import validate_generated_output, validate_spec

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
SPEC_INVALID = [
    "No heading at all\n",
    "## Starts with an H2\n",
    "# One\n\n# Two\n",
    "# X\n\n## Docs\n\n- missing link entry\n",
]
STRICT_INVALID_BUT_SPEC_VALID = [H1_ONLY, FREE_PROSE, OPTIONAL_NOT_LAST, DUP_SECTIONS]


@pytest.mark.parametrize("text", SPEC_VALID)
def test_spec_accepts_valid(text):
    assert validate_spec(text) == []


@pytest.mark.parametrize("text", SPEC_INVALID)
def test_spec_rejects_invalid(text):
    assert validate_spec(text) != []


def test_strict_accepts_canonical():
    assert validate_generated_output(CANONICAL) == []


@pytest.mark.parametrize("text", STRICT_INVALID_BUT_SPEC_VALID)
def test_strict_is_stricter_than_spec(text):
    assert validate_spec(text) == []
    assert validate_generated_output(text) != []


MARKER_ONLY = [
    "# \n\n> Summary.\n\n## Docs\n\n- [A](https://example.com/a)\n",
    "# X\n\n> \n\n## Docs\n\n- [A](https://example.com/a)\n",
    "# X\n\n> Summary.\n\n## \n\n- [A](https://example.com/a)\n",
]


@pytest.mark.parametrize("text", MARKER_ONLY)
def test_strict_rejects_marker_only_fields(text):
    assert validate_generated_output(text) != []


PROSE_IN_SECTION = (
    "# X\n\n> Summary.\n\n## Docs\n\n"
    "Some prose inside the section.\n\n"
    "- [A](https://example.com/a)\n"
)


def test_strict_rejects_prose_inside_section():
    # The permissive layer tolerates prose in a section while the strict layer, which
    # gates our own renders, does not
    assert validate_spec(PROSE_IN_SECTION) == []
    assert validate_generated_output(PROSE_IN_SECTION) != []


UPPER_SCHEME = "# X\n\n> S.\n\n## Docs\n\n- [A](HTTPS://example.com/a)\n"


def test_uppercase_scheme_accepted_both_layers():
    assert validate_spec(UPPER_SCHEME) == []
    assert validate_generated_output(UPPER_SCHEME) == []


RELATIVE_LINK = "# X\n\n> S.\n\n## Docs\n\n- [A](/docs/a)\n"


def test_relative_destination_permissive_only():
    assert validate_spec(RELATIVE_LINK) == []
    assert validate_generated_output(RELATIVE_LINK) != []
