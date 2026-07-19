import pytest

from llmstxt_core.assemble import render, sanitize_inline
from llmstxt_core.classify import classify
from llmstxt_core.linter import validate_generated_output
from llmstxt_core.models import ManifestEntry, RenderManifest, Section
from llmstxt_core.pipeline import build_manifest
from test_classify import page, result_of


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
    assert "\x1b" not in sanitize_inline("a\x1bb")
    assert "\u202e" not in sanitize_inline("a\u202eb")
    assert "\x85" not in sanitize_inline("a\x85b")


def test_parenthesized_url_survives():
    m = make_manifest()
    m.sections[0].entries[0].url = "https://en.wikipedia.org/wiki/Test_(unit)"
    out = render(m)
    assert _lints_clean(out)
    assert "Test_%28unit%29" in out


# --- manifest builder ---

def _classified_pages(*pages, root_url):
    crawl_result = result_of(*pages, root_url=root_url)
    return crawl_result, classify(crawl_result)


def _classified(rows):
    # Each row is (url, title) or (url, title, meta, text), padded with empty
    # strings. The first row is the root, so the builder's home lookup resolves.
    padded = [tuple(row) + ("", "") for row in rows]
    pages = [page(url, title=title, meta=meta, text=text) for url, title, meta, text, *_ in padded]
    return _classified_pages(*pages, root_url=padded[0][0])


def _classified_with_legal():
    return _classified_pages(
        page("https://s.test/", title="Home"),
        page("https://s.test/docs/a", density=1.0, links=(("https://s.test/x", "content"),)),
        page("https://s.test/privacy", title="Privacy Policy"),
        root_url="https://s.test/",
    )


def _classified_all_optional():
    # Empty meta and a misc bucket keep every score in the optional band, above
    # the drop line but below keep, so every page routes to Optional.
    return _classified([
        ("https://s.test/", "Home"),
        ("https://s.test/a", "Alpha"),
        ("https://s.test/b", "Beta"),
    ])


def test_affix_detection_suffix_precedence_min_length():
    manifest = build_manifest(*_classified([
        ("https://s.test/", "Home | Acme Docs"),
        ("https://s.test/a", "Guide | Acme Docs"),
        ("https://s.test/b", "API | Acme Docs"),
    ]))
    assert manifest.site_name == "Acme Docs"


def test_affix_suffix_wins_over_shared_prefix():
    manifest = build_manifest(*_classified([
        ("https://s.test/", "Acme: One | Hub"),
        ("https://s.test/a", "Acme: Two | Hub"),
        ("https://s.test/b", "Acme: Three | Hub"),
    ]))
    assert manifest.site_name == "Hub"


def test_affix_shorter_than_three_chars_never_wins():
    manifest = build_manifest(*_classified([
        ("https://s.test/", "A | One"),
        ("https://s.test/a", "A | Two"),
        ("https://s.test/b", "A | Three"),
    ]))
    # The shared "A" is too short and the suffixes never repeat, so the site
    # name falls back to the home title.
    assert manifest.site_name == "A | One"


def test_site_name_falls_back_to_host_when_home_title_empty():
    manifest = build_manifest(*_classified([("https://s.test/", "")]))
    assert manifest.site_name == "s.test"


def test_summary_prefers_home_meta():
    crawl_result, classify_result = _classified_pages(
        page("https://s.test/", meta="What this site is about, in one honest sentence of detail."),
        root_url="https://s.test/",
    )
    manifest = build_manifest(crawl_result, classify_result)
    assert manifest.summary == "What this site is about, in one honest sentence of detail."


def test_summary_skips_boilerplate_meta_and_uses_first_sentence():
    shared = "The same tagline stamped on every single page of the site."
    crawl_result, classify_result = _classified_pages(
        page("https://s.test/", meta=shared, text="Real prose about the site. More follows."),
        page("https://s.test/a", meta=shared),
        page("https://s.test/b", meta=shared),
        root_url="https://s.test/",
    )
    manifest = build_manifest(crawl_result, classify_result)
    assert manifest.summary == "Real prose about the site."


def test_summary_first_sentence_gets_a_clean_cut_at_the_cap():
    long_text = "word " * 100
    manifest = build_manifest(*_classified([("https://s.test/", "T", "", long_text)]))
    assert len(manifest.summary) <= 200
    assert manifest.summary.endswith("word")


def test_pathological_meta_without_a_sentence_drops_the_note():
    # A meta that never completes a sentence under the cap ships no note at all,
    # rather than a multi kilobyte line or a hard cut mid word. The summary is
    # still capped from the same meta.
    huge = "meta word " * 400
    manifest = build_manifest(*_classified([("https://s.test/", "T", huge, "")]))
    assert len(manifest.summary) <= 200
    root_entry = manifest.sections[-1].entries[0]
    assert root_entry.note is None


def test_oversized_meta_with_a_sentence_cuts_the_note_whole():
    # An oversized meta whose first sentence fits keeps that sentence and drops
    # the overflow, so the note ends cleanly rather than mid word.
    huge = "A short lead sentence. " + "Meta word " * 400
    manifest = build_manifest(*_classified([("https://s.test/", "T", huge, "")]))
    root_entry = manifest.sections[-1].entries[0]
    assert root_entry.note == "A short lead sentence."


def test_summary_falls_back_to_constant_for_pathological_home():
    manifest = build_manifest(*_classified([("https://s.test/", "T", "", "")]))
    assert manifest.summary == "Pages from s.test."


def test_sections_use_fixed_names_in_fixed_order():
    strong = dict(density=1.0, links=(("https://s.test/x", "content"),))
    manifest = build_manifest(*_classified_pages(
        page("https://s.test/", title="Home"),
        page("https://s.test/pricing/plans", **strong),
        page("https://s.test/product/widget", **strong),
        page("https://s.test/blog/post", **strong),
        page("https://s.test/api/ref", **strong),
        page("https://s.test/docs/intro", **strong),
        root_url="https://s.test/",
    ))
    assert [s.name for s in manifest.sections] == [
        "Documentation", "API Reference", "Blog", "Product", "Pricing", "Optional",
    ]


def test_entries_sort_score_descending_then_url():
    strong = dict(density=1.0, links=(("https://s.test/x", "content"),))
    manifest = build_manifest(*_classified_pages(
        page("https://s.test/", title="Home"),
        page("https://s.test/docs/z", **strong),
        page("https://s.test/docs/a", **strong),
        page("https://s.test/docs/deep/page", **strong),
        root_url="https://s.test/",
    ))
    docs = next(s for s in manifest.sections if s.name == "Documentation")
    # z and a score identically so the URL breaks the tie, and the deeper page
    # scores lower so it sorts last.
    assert [e.url for e in docs.entries] == [
        "https://s.test/docs/a", "https://s.test/docs/z", "https://s.test/docs/deep/page",
    ]


def test_promoted_root_sorts_after_scored_optionals():
    # The only unscored entry the Optional section can hold now is a promoted
    # root. It sorts after the scored optionals even though its URL would sort
    # first, and the scored ones keep their own URL order among themselves.
    crawl, classified = _classified_pages(
        page("https://s.test/archives", title="Home", meta="", text=""),  # hard drop, promoted root
        page("https://s.test/weak-a", title="Weak A", meta="", text=""),
        page("https://s.test/weak-b", title="Weak B", meta="", text=""),
        root_url="https://s.test/archives",
    )
    manifest = build_manifest(crawl, classified)
    optional = manifest.sections[-1]
    assert optional.name == "Optional"
    assert [e.url for e in optional.entries] == [
        "https://s.test/weak-a", "https://s.test/weak-b", "https://s.test/archives",
    ]
    assert all(e.optional for e in optional.entries)
    assert classified.decisions["https://s.test/archives"].score is None  # promoted, unscored


def test_optional_section_is_last():
    manifest = build_manifest(*_classified_with_legal())
    assert manifest.sections[-1].name == "Optional"
    assert "https://s.test/privacy" in [e.url for e in manifest.sections[-1].entries]


def test_optional_only_file_passes_strict_linter():
    # No full keeps, only optional dispositions (every page scores in the
    # optional band): the file still renders and clears the strict layer.
    manifest = build_manifest(*_classified_all_optional())
    report = validate_generated_output(render(manifest))
    assert report.errors == [] and report.warnings == []
    assert manifest.sections[-1].name == "Optional"


def test_empty_section_omitted_and_populated_sections_pass_strict():
    # A section with an empty entries list never reaches the output as a bare
    # header, while the sections that do carry entries render and clear the
    # strict layer with no errors. This is the render side of the linter's
    # empty section rule.
    m = make_manifest()
    m.sections.insert(1, Section("Blog", []))
    out = render(m)
    report = validate_generated_output(out)
    assert report.errors == [] and report.warnings == []
    assert "## Blog" not in out
    assert "## Docs" in out and "## Optional" in out


def test_builder_is_deterministic():
    assert build_manifest(*_classified_with_legal()) == build_manifest(*_classified_with_legal())


def test_one_page_site_renders_clean():
    manifest = build_manifest(*_classified([("https://s.test/", "Only Page")]))
    out = render(manifest)
    assert _lints_clean(out)
    assert sum(1 for ln in out.splitlines() if ln.startswith("- [")) == 1


def test_all_empty_titles_fall_back_to_url_entry_names():
    out = render(build_manifest(*_classified([
        ("https://s.test/", ""),
        ("https://s.test/docs/a", ""),
    ])))
    assert _lints_clean(out)
    assert "[https://s.test/docs/a]" in out


HOSTILE = [
    "Title [with] (brackets) and\nnewlines",
    "](javascript:alert(1))",
    "> not a blockquote",
    "",
    "   ",
    "#" * 200,
    "Ünïcödé \u2014 dashes",  # the em dash stays an escape so none ships raw
    "red \x1b[31malert",  # terminal escape sequence
    "\u202egnihsihp",  # bidi override, reorders rendered text
]


@pytest.mark.parametrize("evil", HOSTILE)
def test_builder_output_always_passes_strict_linter(evil):
    # The load bearing assembly guarantee: whatever the pages contain, the
    # builder's manifest renders to a file the strict layer accepts.
    manifest = build_manifest(*_classified([
        ("https://s.test/", evil, evil, evil),
        ("https://s.test/a", evil, evil, evil),
    ]))
    report = validate_generated_output(render(manifest))
    assert report.errors == [] and report.warnings == []
