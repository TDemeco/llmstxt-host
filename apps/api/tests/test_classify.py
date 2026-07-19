from llmstxt_core.classify import (
    _DENSITY_REF,
    _KEEP_THRESHOLD,
    _OPTIONAL_THRESHOLD,
    _disposition,
    _value_score,
    classify,
    frontier_prior,
    hard_drop_reason,
    url_locale,
)
from llmstxt_core.discover import CrawledPage, CrawlResult
from llmstxt_core.extract import PageExtract, TaggedLink


def page(url, title="Title", meta="A clear and sufficiently detailed description of this page here.",
         text="word " * 60, headings=("H",), links=(), density=0.4):
    extract = PageExtract(
        url=url, title=title, meta_description=meta, headings=list(headings),
        truncated_text=text, canonical=None, content_hash="c", generation_input_hash="g",
        extraction_density=density,
    )
    return CrawledPage(
        extract=extract, content_type="text/html", etag=None, last_modified=None,
        redirect_chain=[], links=[TaggedLink(url=u, region=r) for u, r in links],
    )


def result_of(*pages, root_url="https://s.test/"):
    return CrawlResult(
        pages=list(pages), root_url=root_url, discovery="bfs", discovered=len(pages),
        attempted=len(pages), fetched=len(pages), kept=len(pages), non_html=[], errors=[],
        diagnostics=[], root_error=False, robots_denied=False, limit_hit=None,
        root_locale=url_locale(root_url),
    )


def filler():
    # A handful of healthy surviving pages, so a test can watch drop mechanics
    # on their own without the site reading as empty.
    return [page(f"https://s.test/docs/filler-{i}") for i in range(10)]


def test_docs_segment_boundary_not_substring():
    r = classify(result_of(
        page("https://s.test/docs/authentication"),  # docs, NOT an auth page
        page("https://s.test/account/login"),        # auth hard drop
        *filler(),
    ))
    docs = r.decisions["https://s.test/docs/authentication"]
    assert docs.bucket == "docs"
    assert docs.disposition != "drop"  # a docs page under a path that sounds like auth still ships
    assert r.decisions["https://s.test/account/login"].disposition == "drop"


def test_hard_drops_get_reasons_and_no_score():
    r = classify(result_of(
        page("https://s.test/blog?page=3"),
        page("https://s.test/tag/python"),
        page("https://s.test/search?q=x"),
        page("https://s.test/cart"),
        *filler(),
    ))
    for url in ("https://s.test/blog?page=3", "https://s.test/tag/python",
                "https://s.test/search?q=x", "https://s.test/cart"):
        d = r.decisions[url]
        assert d.disposition == "drop" and d.score is None and d.drop_reason


def test_hard_drop_reason_reads_path_and_query_not_the_raw_url():
    # A noise word riding in a query value is not the page, so it never drops.
    # The same word as the opening segment does, even with a query trailing.
    assert hard_drop_reason("https://s.test/docs?next=https://other.test/cart") is None
    assert hard_drop_reason("https://s.test/login?next=%2Fdocs") == "auth or account"
    assert hard_drop_reason("https://s.test/checkout?step=1") == "cart or checkout"
    assert hard_drop_reason("https://s.test/feed?type=rss") == "feed or print"
    assert hard_drop_reason("https://s.test/search?query=x") == "search results"


def test_hard_drop_reason_first_segment_versus_full_segment():
    # Noise words drop only as the opening segment, so a docs or api page about
    # them survives. Listing words drop at any depth, structural either way.
    assert hard_drop_reason("https://s.test/docs/checkout") is None
    assert hard_drop_reason("https://s.test/api/authentication") is None
    assert hard_drop_reason("https://s.test/tag") == "tag archive"
    assert hard_drop_reason("https://s.test/blog/category/python") == "category archive"


def test_hard_drop_reason_is_case_insensitive():
    assert hard_drop_reason("https://s.test/Login") == "auth or account"
    assert hard_drop_reason("https://s.test/Cart") == "cart or checkout"


def test_hard_drop_reason_pagination_segment_or_query():
    assert hard_drop_reason("https://s.test/blog/page/2") == "pagination segment"
    assert hard_drop_reason("https://s.test/blog?page=3") == "pagination query"


def test_hard_drop_reason_wordpress_paged_query():
    # WordPress numbers its archive pages with paged=<n>, so it drops the same
    # as page=<n>. The optional d must not reach past those two: pages= is a
    # different key and paged= with no number is not pagination.
    assert hard_drop_reason("https://s.test/blog?paged=2") == "pagination query"
    assert hard_drop_reason("https://s.test/blog?page=2") == "pagination query"
    assert hard_drop_reason("https://s.test/blog?pages=2") is None
    assert hard_drop_reason("https://s.test/blog?paged=abc") is None


def test_locale_variants_drop_when_root_has_no_locale():
    # The kubernetes.io shape: the root lives at /, so /vi/docs and /zh-cn/docs
    # are translated copies while /docs is the original.
    assert hard_drop_reason("https://s.test/vi/docs") == "locale variant"
    assert hard_drop_reason("https://s.test/zh-cn/docs") == "locale variant"
    assert hard_drop_reason("https://s.test/docs") is None


def test_locale_matching_the_root_survives():
    # A site living under /en/ keeps its own language and drops the others.
    assert url_locale("https://s.test/en/") == "en"
    assert url_locale("https://s.test/docs/intro") is None
    assert hard_drop_reason("https://s.test/en/guide", "en") is None
    assert hard_drop_reason("https://s.test/es/guia", "en") == "locale variant"


def test_locale_collision_words_stay_crawlable():
    # /it/ can be IT services and /id/ identifiers, so the bare codes that read
    # as English words never drop, only at the price of missing a rare locale.
    assert hard_drop_reason("https://s.test/it/consulting") is None
    assert hard_drop_reason("https://s.test/id/tokens") is None


def test_language_region_pairs_drop_even_for_collision_codes():
    # The region suffix removes the ambiguity, so pt-br drops although bare pt
    # would too, and it-it drops although bare it would not.
    assert hard_drop_reason("https://s.test/pt-br/docs") == "locale variant"
    assert hard_drop_reason("https://s.test/it-it/docs") == "locale variant"
    assert hard_drop_reason("https://s.test/en_us/docs") == "locale variant"
    assert hard_drop_reason("https://s.test/wp-js/docs") is None  # wp is no language


def test_bare_hr_is_human_resources_content_not_a_locale():
    # /hr/ is far more often a Human Resources section than Croatian, so bare hr
    # reads as content. The region suffix still settles it: /hr-hr/ is Croatian.
    assert url_locale("https://corp.test/hr/") is None
    assert url_locale("https://corp.test/hr-hr/") == "hr-hr"
    assert hard_drop_reason("https://corp.test/hr/openings") is None


def test_classify_drops_locale_variants_with_reason_and_stays_deterministic():
    crawl = result_of(
        page("https://s.test/en/guide"),
        page("https://s.test/es/guia"),
        *filler(),
        root_url="https://s.test/en/",
    )
    r = classify(crawl)
    assert r.decisions["https://s.test/en/guide"].disposition != "drop"
    dropped = r.decisions["https://s.test/es/guia"]
    assert dropped.disposition == "drop" and dropped.score is None
    assert dropped.drop_reason == "locale variant"
    again = classify(crawl)
    assert again.decisions == r.decisions  # identical on a second call


def test_noise_words_only_drop_at_root_not_in_content_paths():
    # A docs or api page written about auth, search, or checkout is real content
    # and survives, while the same word alone at the root is a noise page.
    r = classify(result_of(
        page("https://s.test/docs/checkout"),
        page("https://s.test/docs/search"),
        page("https://s.test/api/authentication"),
    ))
    checkout = r.decisions["https://s.test/docs/checkout"]
    assert checkout.bucket == "docs" and checkout.disposition != "drop"
    docs_search = r.decisions["https://s.test/docs/search"]
    assert docs_search.bucket == "docs" and docs_search.disposition != "drop"
    api_auth = r.decisions["https://s.test/api/authentication"]
    assert api_auth.bucket == "api" and api_auth.disposition != "drop"


def test_root_noise_pages_still_hard_drop_with_reasons():
    expected = {
        "https://s.test/cart": "cart or checkout",
        "https://s.test/search?q=x": "search results",
        "https://s.test/login": "auth or account",
    }
    r = classify(result_of(*[page(url) for url in expected], *filler()))
    for url, reason in expected.items():
        d = r.decisions[url]
        assert d.disposition == "drop" and d.score is None and d.drop_reason == reason


def test_keyword_bucket_matches_whole_words_not_substrings():
    # No bucket segment in either path, so the title breaks the tie. "Rapid"
    # must not read as api, but a standalone "API" must.
    r = classify(result_of(
        page("https://s.test/x", title="Rapid prototyping"),
        page("https://s.test/y", title="API Overview"),
    ))
    assert r.decisions["https://s.test/x"].bucket == "misc"
    assert r.decisions["https://s.test/y"].bucket == "api"


def test_three_dispositions_by_threshold():
    # The disposition function straddles both thresholds exactly.
    eps = 1e-9
    assert _disposition(_KEEP_THRESHOLD + eps) == "keep"
    assert _disposition(_KEEP_THRESHOLD) == "keep"
    assert _disposition(_KEEP_THRESHOLD - eps) == "optional"
    assert _disposition(_OPTIONAL_THRESHOLD + eps) == "optional"
    assert _disposition(_OPTIONAL_THRESHOLD) == "optional"
    assert _disposition(_OPTIONAL_THRESHOLD - eps) == "drop"


def test_signals_composing_to_keep_threshold_land_keep():
    # A real page whose five signals sum to exactly 0.55: docs bucket, depth 3,
    # density 0.02, one content link of two outbound, title but no description.
    # Naive addition lands this a hair below 0.55 and demotes it to optional, so
    # this test pins the path where fsum keeps the total exact.
    keep = page("https://s.test/docs/a/b", title="Docs Guide", meta="short", density=0.02,
                links=[("https://s.test/x", "content"), ("https://s.test/y", "nav")])
    d = classify(result_of(keep)).decisions["https://s.test/docs/a/b"]
    assert d.score == _KEEP_THRESHOLD
    assert d.disposition == "keep"


def test_signals_composing_to_optional_threshold_land_optional():
    # Signals summing to exactly 0.35: api bucket, depth 4, density 0.024, no
    # content links, no title or description. The boundary belongs to optional.
    opt = page("https://s.test/api/a/b/c", title="", meta="", density=0.024, links=())
    d = classify(result_of(opt)).decisions["https://s.test/api/a/b/c"]
    assert d.score == _OPTIONAL_THRESHOLD
    assert d.disposition == "optional"


def test_density_signal_saturates_at_reference():
    # A page at the reference density contributes the full density weight, so a
    # page a quarter as dense scores strictly lower on that term alone. Piling on
    # more density past the reference adds nothing: the term is already maxed, so
    # a much denser page scores exactly the same as the one right at reference.
    dense = page("https://x.com/docs/a", density=_DENSITY_REF)
    denser = page("https://x.com/docs/a", density=_DENSITY_REF * 3)
    thin_real = page("https://x.com/docs/a", density=_DENSITY_REF / 4)
    assert _value_score(dense, "docs", True) == _value_score(denser, "docs", True)
    assert _value_score(dense, "docs", True) > _value_score(thin_real, "docs", True)


def test_density_contribution_is_isolated():
    # Two pages identical except density, sharing the same links so content_share
    # cancels. The score delta is exactly the density weight (0.20) times the
    # signal delta, proving only the density term moved and 0.08 is the divisor.
    shared = [(f"https://x.com/l{i}", "content") for i in range(20)]
    lo = page("https://x.com/docs/a", density=0.01, links=shared)  # signal 0.125
    hi = page("https://x.com/docs/a", density=0.04, links=shared)  # signal 0.5
    delta = _value_score(hi, "docs", True) - _value_score(lo, "docs", True)
    assert abs(delta - 0.20 * (0.5 - 0.125)) < 1e-9


def test_real_density_lifts_above_raw_ratio():
    # 0.02 raw density used to contribute about 0.004. Rescaled it contributes
    # about 0.05, which is enough to clear keep for a shallow docs page.
    p = page("https://x.com/docs/a", density=0.02)
    assert _value_score(p, "docs", True) > 0.55


def test_depth_strips_root_locale():
    # With en-US as the root locale the content depth of /en-US/docs/Web is 2
    # (docs, Web), not 3, so the depth signal rises when the locale is stripped.
    p = page("https://x.com/en-US/docs/Web", density=0.02)
    with_locale = _value_score(p, "docs", True, root_locale="en-us")
    without = _value_score(p, "docs", True, root_locale=None)
    assert with_locale > without


def test_depth_keeps_non_locale_first_segment():
    # docs is not a locale, so the first segment is never stripped and the score
    # is identical whether or not a root locale is in play.
    p = page("https://x.com/docs/Web", density=0.02)
    assert _value_score(p, "docs", True, root_locale="en-us") == _value_score(p, "docs", True, root_locale=None)


def test_frontier_prior_ranks_docs_ahead_of_misc():
    docs_rank, _ = frontier_prior("https://s.test/docs/guide", frozenset())
    misc_rank, _ = frontier_prior("https://s.test/misc-thing", frozenset())
    assert docs_rank < misc_rank


def test_description_gate_length_floor():
    r = classify(result_of(page("https://s.test/a", meta="too short")))
    assert r.decisions["https://s.test/a"].description_ok is False


def test_description_gate_uniqueness_repeat_three_is_boilerplate():
    boiler = "This is the exact same description on every single page of the site."
    two = classify(result_of(
        page("https://s.test/a", meta=boiler), page("https://s.test/b", meta=boiler),
    ))
    assert two.decisions["https://s.test/a"].description_ok is True  # 2 repeats is fine
    three = classify(result_of(
        page("https://s.test/a", meta=boiler), page("https://s.test/b", meta=boiler),
        page("https://s.test/c", meta=boiler),
    ))
    assert three.decisions["https://s.test/a"].description_ok is False  # 3 is boilerplate
    assert boiler in three.boilerplate_descriptions


def test_description_gate_whitespace_collapsed_and_empty_excluded():
    boiler = "This is the exact same description on every single page of the site."
    spaced = "This is  the exact same   description on every single page of the site."
    assert boiler.split() == spaced.split()  # same tokens, only spacing differs
    three = classify(result_of(
        page("https://s.test/a", meta=boiler),
        page("https://s.test/b", meta=spaced),
        page("https://s.test/c", meta=boiler),
    ))
    assert three.decisions["https://s.test/a"].description_ok is False  # spacing does not save it
    empties = classify(result_of(
        page("https://s.test/a", meta=""), page("https://s.test/b", meta=""),
        page("https://s.test/c", meta=""),
    ))
    assert "" not in empties.boilerplate_descriptions  # empty never participates


def test_boilerplate_meta_across_docs_pages_is_flagged():
    # A docs site that stamps one meta on every page. Synthetic stand-in for the
    # recorded field data, kept here as a deliberate replacement.
    shared = "Documentation for the Acme platform. Learn how to build with Acme."
    r = classify(result_of(*[
        page(f"https://s.test/docs/{n}", meta=shared) for n in ("intro", "setup", "api", "cli")
    ]))
    assert shared in r.boilerplate_descriptions
    assert all(not d.description_ok for d in r.decisions.values())


def test_thin_page_separated_from_link_dense_index():
    # The index fails only on the outbound link prong: its density and text are
    # both thin, so nothing but the 30 links keeps it out of the thin set. A
    # check that only looked at density would wrongly clear it, which is the
    # point being pinned.
    r = classify(result_of(
        page("https://s.test/spa", title="", meta="", text="", headings=(), density=0.01),
        page("https://s.test/index", title="Index", meta="", text="", headings=(), density=0.01,
             links=[(f"https://s.test/{i}", "content") for i in range(30)]),
    ))
    assert "https://s.test/spa" in r.thin_pages
    assert "https://s.test/index" not in r.thin_pages


def test_thin_density_share_counts_link_rich_sparse_pages():
    # Every page reads sparse on density but ships a full nav, so the thin
    # conjunction never fires and thin_pages stays empty. The density share is
    # what catches an all sparse crawl the SPA case would otherwise hide.
    pages = [
        page(f"https://s.test/p{i}", density=0.01,
             links=[(f"https://s.test/nav{j}", "content") for j in range(30)])
        for i in range(5)
    ]
    r = classify(result_of(*pages))
    assert r.thin_pages == []
    assert r.thin_density_share == 1.0


def test_thin_density_share_low_for_healthy_pages():
    r = classify(result_of(*[page(f"https://s.test/docs/p{i}", density=0.4) for i in range(5)]))
    assert r.thin_density_share == 0.0


def test_thin_density_share_empty_crawl_is_zero():
    assert classify(result_of()).thin_density_share == 0.0


def test_thin_non_root_page_drops():
    # A thin page (near zero density, no links, tiny text) is dropped, not shipped.
    root = page("https://x.com/")
    thin = page("https://x.com/app/shell", title="", meta="", text="", headings=(), density=0.01)
    decisions = classify(result_of(root, thin, root_url="https://x.com/")).decisions
    child = decisions["https://x.com/app/shell"]
    assert child.disposition == "drop"
    assert child.drop_reason == "thin" and child.score is None


def test_low_density_page_with_real_text_survives_the_thin_gate():
    # Thin needs all three prongs at once: sparse density AND few links AND tiny
    # text. A page below the density line but carrying a full article is no empty
    # shell, so it scores on merit instead of dropping as thin.
    r = classify(result_of(page(
        "https://s.test/docs/overview",
        density=0.049,  # just under the thin density line
        text="word " * 80,  # 400 chars, well past the 200 char thin floor
    )))
    d = r.decisions["https://s.test/docs/overview"]
    assert d.disposition != "drop"
    assert d.drop_reason != "thin"


def test_thin_root_is_retained():
    # A thin homepage is still the front door, so root promotion keeps it.
    root = page("https://x.com/", title="", meta="", text="", headings=(), density=0.01)
    decisions = classify(result_of(root, root_url="https://x.com/")).decisions
    assert decisions["https://x.com/"].disposition in ("keep", "optional")


def test_no_floor_padding():
    # Three real pages survive on merit while several weak drops sit alongside.
    # With the floor gone nothing pads the file back up, so only the three ship.
    strong = [
        page("https://x.com/docs/guide", density=0.4),
        page("https://x.com/docs/intro", density=0.4),
        page("https://x.com/blog/post", density=0.4),
    ]
    weak = [page(f"https://x.com/misc/{c}", title="", meta="", density=0.0) for c in "abcdef"]
    decisions = classify(result_of(*strong, *weak, root_url="https://x.com/docs/guide")).decisions
    surviving = sum(d.disposition in ("keep", "optional") for d in decisions.values())
    assert surviving == 3


def test_legal_routed_to_optional():
    # A legal page strong enough to score into the keep band: high density plus
    # a content link and a real description. The legal override is what pulls it
    # down to optional, so the score proves it would otherwise keep.
    r = classify(result_of(page(
        "https://s.test/privacy", title="Privacy Policy", density=0.9,
        links=[("https://s.test/contact", "content")],
    )))
    d = r.decisions["https://s.test/privacy"]
    assert d.bucket == "legal"
    assert d.score is not None and d.score >= _KEEP_THRESHOLD  # would keep on score alone
    assert d.disposition == "optional"  # but legal never claims a keep slot


def test_soft_dropped_root_ships_optional():
    # A root that scores below the drop line still ships, promoted to optional,
    # and its score and clean drop_reason survive the promotion.
    root = page("https://s.test/", title="", meta="", density=0.0)
    r = classify(result_of(root, *filler()))
    d = r.decisions["https://s.test/"]
    assert d.disposition == "optional"
    assert d.score is not None and d.drop_reason is None


def test_hard_dropped_root_ships_optional():
    # A root that hard drops (a tag archive here) also ships as optional, with
    # the hard drop reason kept on the record.
    root = page("https://s.test/tag")
    r = classify(result_of(root, *filler(), root_url="https://s.test/tag"))
    d = r.decisions["https://s.test/tag"]
    assert d.disposition == "optional"
    assert d.score is None and d.drop_reason == "tag archive"
