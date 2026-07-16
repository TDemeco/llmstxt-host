from llmstxt_core.assemble import render, sanitize_inline
from llmstxt_core.linter import validate_generated_output
from llmstxt_core.models import ManifestEntry, RenderManifest, Section


def _lints_clean(text: str) -> bool:
    report = validate_generated_output(text)
    return not report.errors and not report.warnings


def make_manifest() -> RenderManifest:
    return RenderManifest(
        site_name="Example",
        summary="What the site is about.",
        sections=[
            Section("Docs", [ManifestEntry("https://example.com/a", "A page", "a note")]),
            Section("Optional", [ManifestEntry("https://example.com/b", "B page", None, optional=True)]),
        ],
    )


def test_render_passes_strict_linter():
    assert _lints_clean(render(make_manifest()))


def test_render_is_deterministic():
    assert render(make_manifest()) == render(make_manifest())


def test_hostile_strings_cannot_break_structure():
    m = make_manifest()
    m.sections[0].entries[0].name = "evil](https://attacker.example)\n\n## Injected"
    m.sections[0].entries[0].note = "line1\nline2 [x](y)"
    # A trailing backslash would escape the closing bracket, an angle-bracket pair
    # would parse as a nested autolink
    m.sections[1].entries[0].name = "trailing backslash\\"
    m.sections[1].entries[0].note = "autolink <https://attacker.example>"
    out = render(m)
    assert _lints_clean(out)
    assert "attacker.example" not in out.split("\n")[0]
    # Structural safety: the hostile string must not become a real heading line
    assert not any(line.startswith("## Injected") for line in out.splitlines())
    assert "\\" not in out
    assert "<" not in out


def test_url_whitespace_is_percent_encoded():
    m = make_manifest()
    m.sections[0].entries[0].url = "https://x.com/a\nb"
    out = render(m)
    assert _lints_clean(out)
    assert "%0A" in out
    # The entry stays a single line rather than splitting on the raw newline
    assert sum(1 for ln in out.splitlines() if ln.startswith("- [")) == 2


def test_empty_note_omits_suffix():
    m = make_manifest()
    m.sections[0].entries[0].note = "\n\r\n"
    out = render(m)
    assert _lints_clean(out)
    assert not any(line.rstrip().endswith(":") for line in out.splitlines())


def test_empty_name_falls_back_to_url():
    m = make_manifest()
    m.sections[0].entries[0].name = "\n\r\n"
    out = render(m)
    assert _lints_clean(out)
    assert "[https://example.com/a]" in out


def test_sanitize_inline():
    assert "\n" not in sanitize_inline("a\nb")
    assert "[" not in sanitize_inline("a[b]c")


def test_parenthesized_url_survives():
    m = make_manifest()
    m.sections[0].entries[0].url = "https://en.wikipedia.org/wiki/Test_(unit)"
    out = render(m)
    assert _lints_clean(out)
    assert "Test_%28unit%29" in out
