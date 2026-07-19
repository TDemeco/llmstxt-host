from llmstxt_core.classify import (
    _CURATION_MIN_PAGES,
    _KEEP_THRESHOLD,
    _OPTIONAL_THRESHOLD,
    _disposition,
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
    # Enough surviving pages that the curation floor stays quiet, so a test
    # can watch drop mechanics on their own.
    return [page(f"https://s.test/docs/filler-{i}") for i in range(_CURATION_MIN_PAGES)]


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
    # density 0.25, one content link of two outbound, title but no description.
    # Naive addition lands this a hair below 0.55 and demotes it to optional, so
    # this test pins the path where fsum keeps the total exact.
    keep = page("https://s.test/docs/a/b", title="Docs Guide", meta="short", density=0.25,
                links=[("https://s.test/x", "content"), ("https://s.test/y", "nav")])
    d = classify(result_of(keep)).decisions["https://s.test/docs/a/b"]
    assert d.score == _KEEP_THRESHOLD
    assert d.disposition == "keep"


def test_signals_composing_to_optional_threshold_land_optional():
    # Signals summing to exactly 0.35: api bucket, depth 4, density 0.3, no
    # content links, no title or description. The boundary belongs to optional.
    opt = page("https://s.test/api/a/b/c", title="", meta="", density=0.3, links=())
    d = classify(result_of(opt)).decisions["https://s.test/api/a/b/c"]
    assert d.score == _OPTIONAL_THRESHOLD
    assert d.disposition == "optional"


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


def test_curation_floor_tops_up_zero_survivors_to_the_minimum():
    # Everything drops, so the floor builds the whole file: the root plus the
    # hard drops with the lowest URLs, cut exactly at the minimum.
    weak_root = page("https://s.test/", title="", meta="", text="", headings=(), density=0.01)
    tags = [page(f"https://s.test/tag/{c}") for c in "abcdefghijkl"]  # all hard drops
    r = classify(result_of(weak_root, *tags))
    kept = [u for u, d in r.decisions.items() if d.disposition in ("keep", "optional")]
    assert len(kept) == _CURATION_MIN_PAGES
    assert all(r.decisions[u].disposition == "optional" for u in kept)  # floor ships as optional
    assert set(kept) == {"https://s.test/"} | {f"https://s.test/tag/{c}" for c in "abcdefghi"}
    promoted_tag = r.decisions["https://s.test/tag/a"]
    assert promoted_tag.score is None and promoted_tag.drop_reason == "tag archive"


def test_curation_floor_ranks_scored_drops_then_hard_drops_with_root():
    # A crawl where everything scores out. The floor must rank scored drops by
    # score, fall back to hard drops by URL, always carry the root even though
    # it was itself a hard drop, and cut at the minimum. The higher score sits
    # at the later URL, so URL ordering alone would get it wrong.
    high = page("https://s.test/zzz", title="", meta="", text="", headings=(), density=1.0)  # score 0.30
    low = page("https://s.test/aaa", title="", meta="", text="", headings=(), density=0.0)   # score 0.10
    root = page("https://s.test/tag", title="", meta="", text="", headings=(), density=0.0)  # hard drop
    extra = [page(f"https://s.test/tag/{c}") for c in "abcdefghij"]  # hard drops
    crawl = result_of(high, low, root, *extra, root_url="https://s.test/tag")
    r = classify(crawl)
    kept = [u for u, d in r.decisions.items() if d.disposition in ("keep", "optional")]
    assert len(kept) == _CURATION_MIN_PAGES
    assert set(kept) == {
        "https://s.test/tag",   # root rides along despite being a hard drop
        "https://s.test/zzz",   # higher scored drop
        "https://s.test/aaa",   # lower scored drop
    } | {f"https://s.test/tag/{c}" for c in "abcdefg"}  # hard drops with the lowest URLs
    assert all(r.decisions[u].disposition == "optional" for u in kept)
    again = classify(crawl)
    assert again.decisions == r.decisions  # identical on a second call


def test_top_up_promotes_best_scored_drops_until_minimum():
    # Three pages survive on their own, so the top up owes seven more. It must
    # pull the seven best scored drops, judged by score and never by URL, and
    # a hard drop never jumps ahead of a scored one.
    root = page("https://s.test/")
    optionals = [page(f"https://s.test/docs/{n}", title="", meta="", density=0.3)
                 for n in ("guide", "intro")]
    # Scores rise with the letter, 0.10 for a up to 0.26 for i, all below the
    # optional threshold. Promotion by URL order would pick a through g, so
    # the expected set of c through i proves the ranking runs on score.
    drops = [page(f"https://s.test/{c}", title="", meta="", density=i / 10)
             for i, c in enumerate("abcdefghi")]
    hard = page("https://s.test/tag/x")
    crawl = result_of(root, *optionals, *drops, hard)
    r = classify(crawl)
    kept = {u for u, d in r.decisions.items() if d.disposition in ("keep", "optional")}
    assert len(kept) == _CURATION_MIN_PAGES
    assert kept == {
        "https://s.test/", "https://s.test/docs/guide", "https://s.test/docs/intro",
    } | {f"https://s.test/{c}" for c in "cdefghi"}
    promoted = r.decisions["https://s.test/c"]
    assert promoted.disposition == "optional"
    assert promoted.score is not None and promoted.drop_reason is None
    for url in ("https://s.test/a", "https://s.test/b", "https://s.test/tag/x"):
        assert r.decisions[url].disposition == "drop"
    again = classify(crawl)
    assert again.decisions == r.decisions  # identical on a second call


def test_top_up_ships_the_root_even_when_it_scores_worst():
    # The root scores below every other page, yet it takes the first promotion
    # and the three weakest pages give way to it.
    root = page("https://s.test/", title="", meta="", text="", headings=(), density=0.0)
    others = [page(f"https://s.test/p{i:02d}", title="", meta="", density=0.6 + i / 50)
              for i in range(12)]
    r = classify(result_of(root, *others))
    kept = {u for u, d in r.decisions.items() if d.disposition in ("keep", "optional")}
    assert "https://s.test/" in kept
    assert len(kept) == _CURATION_MIN_PAGES
    dropped = {u for u, d in r.decisions.items() if d.disposition == "drop"}
    assert dropped == {f"https://s.test/p{i:02d}" for i in range(3)}


def test_soft_dropped_root_ships_optional_with_enough_survivors():
    # Ten pages already survive, so the floor never fires, yet the root still
    # ships. Its promotion does not depend on the survivor count.
    root = page("https://s.test/", title="", meta="", text="", headings=(), density=0.0)
    r = classify(result_of(root, *filler()))
    d = r.decisions["https://s.test/"]
    assert d.disposition == "optional"
    assert d.score is not None and d.drop_reason is None  # the soft drop record stays
    kept = [u for u, dec in r.decisions.items() if dec.disposition in ("keep", "optional")]
    assert len(kept) == _CURATION_MIN_PAGES + 1


def test_hard_dropped_root_ships_optional_with_enough_survivors():
    root = page("https://s.test/tag")
    r = classify(result_of(root, *filler(), root_url="https://s.test/tag"))
    d = r.decisions["https://s.test/tag"]
    assert d.disposition == "optional"
    assert d.score is None and d.drop_reason == "tag archive"  # the hard drop record stays
    kept = [u for u, dec in r.decisions.items() if dec.disposition in ("keep", "optional")]
    assert len(kept) == _CURATION_MIN_PAGES + 1
