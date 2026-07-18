from llmstxt_core.extract import extract_links, extract_page


# blog_post.html saved from https://go.dev/blog/slices-intro on 2026-07-15
def test_blog_extraction(fixture_html):
    page = extract_page("https://example.com/post", fixture_html("blog_post.html"))
    assert page.title
    assert page.headings
    assert len(page.truncated_text) <= 5000
    assert page.extraction_density > 0.05


def test_truncation_cuts_at_boundary(fixture_html):
    page = extract_page(
        "https://example.com/post", fixture_html("blog_post.html"), truncate_chars=300
    )
    assert len(page.truncated_text) <= 300
    assert not page.truncated_text.endswith(" ")
    # A naive text[:limit].rstrip() would land mid-sentence. The boundary cut
    # backs up to the last sentence end, so the result closes on a period
    assert page.truncated_text.endswith(".")
    assert len(page.truncated_text) < 300


def test_two_hashes_diverge_on_body_change(fixture_html):
    # Small explicit truncation window so the appended tail lands entirely
    # beyond it regardless of fixture length
    html = fixture_html("blog_post.html")
    a = extract_page("https://example.com/p", html, truncate_chars=500)
    tail = "".join(
        f"<p>tail sentence number {i} about a distinct topic.</p>" for i in range(120)
    )
    b = extract_page(
        "https://example.com/p", html.replace("</body>", tail + "</body>"),
        truncate_chars=500,
    )
    assert a.content_hash != b.content_hash
    assert a.generation_input_hash == b.generation_input_hash


def test_untrusted_fields_are_capped():
    # A hostile page could carry a megabyte title or thousands of headings.
    # Extraction bounds each field so nothing unbounded reaches the manifest
    # or the stored rows.
    huge = "word " * 4000
    body_headings = "".join(f"<h2>{huge}</h2>" for _ in range(150))
    html = (
        f"<html><head><title>{huge}</title>"
        f'<meta name="description" content="{huge}">'
        f"</head><body><main>{body_headings}"
        "<p>Enough real prose here so the extractor keeps the page body.</p>"
        "</main></body></html>"
    )
    page = extract_page("https://x.test/", html)
    assert len(page.title) <= 500
    assert len(page.meta_description) <= 500
    assert len(page.headings) <= 100
    assert all(len(h) <= 300 for h in page.headings)


def test_title_change_flips_generation_hash(fixture_html):
    html = fixture_html("blog_post.html")
    a = extract_page("https://example.com/p", html)
    b = extract_page("https://example.com/p", html.replace("<title>", "<title>NEW ", 1))
    assert a.generation_input_hash != b.generation_input_hash


# thin_spa.html saved from https://excalidraw.com/ on 2026-07-15
def test_thin_spa_has_low_density(fixture_html):
    page = extract_page("https://app.example.com/", fixture_html("thin_spa.html"))
    assert page.extraction_density < 0.05


def test_heading_list_structure_disambiguated():
    # ["A|B"] and ["A", "B"] must not hash the same. nav headings survive
    # selectolax extraction but trafilatura strips the nav, so the article text
    # is identical across both and only the heading structure differs.
    base = (
        "<html><head><title>T</title></head><body>"
        "<nav>{h}</nav>"
        "<article><p>Shared article body sentence one. Sentence two here.</p>"
        "</article></body></html>"
    )
    a = extract_page("https://x.com/p", base.format(h="<h2>A|B</h2>"))
    b = extract_page("https://x.com/p", base.format(h="<h2>A</h2><h2>B</h2>"))
    assert a.headings == ["A|B"]
    assert b.headings == ["A", "B"]
    assert a.generation_input_hash != b.generation_input_hash


def test_adjacent_blocks_join_with_a_space():
    # Table of contents markup in the WHATWG HTML spec shape: sibling list
    # items whose boundaries carry no whitespace. trafilatura's own plain
    # text output glues these into "propertiesbody element", so the flatten
    # in extract_page must put a space at every element boundary instead.
    html = (
        "<html><head><title>T</title></head><body><main>"
        '<li><a href="#x"><span>3.2.7</span> The <code>innerText</code> and'
        " <code>outerText</code> properties</a></li>"
        '<li><a href="#y"><span>3.2.8</span> The <code>body</code> element</a></li>'
        "<p>Enough surrounding prose so the extractor keeps the whole body of this page.</p>"
        "</main></body></html>"
    )
    page = extract_page("https://x.test/", html)
    assert "properties body element" in page.truncated_text
    assert "propertiesbody" not in page.truncated_text


def test_inline_code_keeps_its_sentence_spacing():
    # trafilatura keeps code as a node of its own even in the middle of a
    # sentence, so a space at every node boundary would print a stray space
    # before the period. Inside a block the text joins raw instead.
    html = (
        "<html><head><title>T</title></head><body><article>"
        "<p>The tool accepts several flags on its command line."
        " Pass <code>--json</code>. The output then switches to a machine"
        " readable form.</p>"
        "<p>Another paragraph with enough surrounding prose so the extractor"
        " keeps the whole body of this page intact for the test.</p>"
        "</article></body></html>"
    )
    page = extract_page("https://x.test/", html)
    assert "Pass --json. The output" in page.truncated_text
    assert "--json ." not in page.truncated_text


def test_canonical_matches_rel_token_set():
    html = (
        "<html><head><title>T</title>"
        '<link rel="alternate canonical" href="https://x.com/canonical"/>'
        "</head><body><p>Body.</p></body></html>"
    )
    page = extract_page("https://x.com/p", html)
    assert page.canonical == "https://x.com/canonical"


def test_extract_links_tags_region_and_resolves_relative():
    html = (
        "<html><body>"
        '<nav><a href="/docs">Docs</a></nav>'
        '<header><a href="https://site.test/api">API</a></header>'
        '<main><a href="/guide">Guide</a><a href="mailto:x@y.z">mail</a></main>'
        '<footer><a href="/legal">Legal</a></footer>'
        "</body></html>"
    )
    links = extract_links("https://site.test/", html)
    by_url = {link.url: link.region for link in links}
    assert by_url["https://site.test/docs"] == "nav"
    assert by_url["https://site.test/api"] == "nav"
    assert by_url["https://site.test/guide"] == "content"
    assert by_url["https://site.test/legal"] == "nav"
    assert not any(link.url.startswith("mailto:") for link in links)


def test_extract_links_drops_fragments_and_dedupes():
    html = '<a href="/a#one">1</a><a href="/a#two">2</a><a href="/a">3</a>'
    links = extract_links("https://site.test/", html)
    assert [link.url for link in links] == ["https://site.test/a"]
