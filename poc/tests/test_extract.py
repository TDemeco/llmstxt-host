from llmstxt_core.extract import extract_page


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


def test_canonical_matches_rel_token_set():
    html = (
        "<html><head><title>T</title>"
        '<link rel="alternate canonical" href="https://x.com/canonical"/>'
        "</head><body><p>Body.</p></body></html>"
    )
    page = extract_page("https://x.com/p", html)
    assert page.canonical == "https://x.com/canonical"
