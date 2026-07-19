import gzip
import socket
import time
from urllib.parse import urlsplit

import httpx
import pytest

from llmstxt_core.classify import classify
from llmstxt_core.discover import (
    CrawlResult,
    PermanentLoss,
    _normalize,
    _parse_lastmod,
    _recency_rank,
    crawl,
    same_registrable_domain,
    sibling_host,
)
from llmstxt_core.fetch import CrawlLimits, Fetcher
from llmstxt_core.pipeline import outcome_of
from llmstxt_core.progress import ProgressSnapshot

HTML = "<html><head><title>{t}</title></head><body><p>hello world content here</p>{links}</body></html>"

_Route = httpx.Response | list[httpx.Response] | Exception


def _html(title: str = "T", links: str = "") -> httpx.Response:
    return httpx.Response(200, text=HTML.format(t=title, links=links), headers={"content-type": "text/html"})


def sitemap(*locs: str) -> str:
    body = "".join(f"<url><loc>{u}</loc></url>" for u in locs)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{body}</urlset>"
    )


def sitemap_lastmod(entries: list[tuple[str, str]]) -> str:
    body = "".join(f"<url><loc>{u}</loc><lastmod>{m}</lastmod></url>" for u, m in entries)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{body}</urlset>"
    )


def _streamed(response: httpx.Response) -> httpx.Response:
    # The real fetcher reads the body with aiter_raw over a live stream. A
    # MockTransport response built from text= or content= arrives with its body
    # already materialized, which aiter_raw refuses, so hand back a fresh
    # single chunk stream carrying the same bytes and headers each call.
    body = response.content

    async def chunks():
        yield body

    return httpx.Response(response.status_code, headers=response.headers, content=chunks())


def routed_fetcher(routes: dict[str, _Route], limits: CrawlLimits) -> Fetcher:
    # Route on the Host header plus path: the pinning path swaps the URL host
    # to an IP, so the original host only lives in the Host header. Every
    # requested "host+path" key lands on fetcher.calls so a test can assert a
    # URL was never fetched or fetched exactly N times. An Exception route
    # value is raised to stand in for a transport error.
    counters: dict[str, int] = {}
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["host"].split(":")[0] + request.url.path
        calls.append(key)
        entry = routes.get(key)
        if entry is None:
            return _streamed(httpx.Response(404))
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, list):
            i = min(counters.get(key, 0), len(entry) - 1)
            counters[key] = i + 1
            return _streamed(entry[i])
        return _streamed(entry)

    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    fetcher = Fetcher(limits, resolver=resolver, address_policy=lambda ip: True, transport=httpx.MockTransport(handler))
    fetcher.calls = calls  # test seam: requested host+path keys, in order
    return fetcher


async def run(routes, root="https://site.test/", limits=None):
    limits = limits or CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    try:
        return await crawl(root, limits, fetcher=fetcher)
    finally:
        await fetcher.aclose()


# --- permanent loss taxonomy ---

ROOT = "https://site.test/"
DEAD = "https://site.test/dead"
GONE = "https://site.test/gone"
MOVED = "https://site.test/moved"
TARGET = "https://site.test/target"
FORBIDDEN = "https://site.test/forbidden"
BROKEN = "https://site.test/broken"
NEW = "https://site.test/new"
OLD = "https://site.test/old"
ELSEWHERE_IN_SCOPE = "https://site.test/elsewhere"


def html_page(links=None, canonical=None):
    head = f'<link rel="canonical" href="{canonical}"/>' if canonical else ""
    anchors = "".join(f'<a href="{url}">x</a>' for url in (links or []))
    body = f"<html><head>{head}<title>T</title></head><body><p>hello world content here</p>{anchors}</body></html>"
    return httpx.Response(200, text=body, headers={"content-type": "text/html"})


def stub_page(canonical=None):
    # A 200 shell with nothing to render: no title, no body text, no links.
    # Only the canonical link sits in the head, so the page is dropped as
    # unusable while still declaring where it went.
    head = f'<link rel="canonical" href="{canonical}"/>' if canonical else ""
    body = f"<html><head>{head}</head><body></body></html>"
    return httpx.Response(200, text=body, headers={"content-type": "text/html"})


def status_response(status):
    return httpx.Response(status)


def redirect_to(target):
    return httpx.Response(301, headers={"location": target})


def _host_path(url: str) -> str:
    # The fake transport keys on host plus path, so a full URL in a loss test's
    # routes maps down to the same key the handler builds from the request.
    parts = urlsplit(url)
    return (parts.hostname or "") + (parts.path or "/")


async def crawl_with(routes, root=ROOT, limits=None):
    keyed = {_host_path(url): response for url, response in routes.items()}
    return await run(keyed, root=root, limits=limits)


async def crawl_with_sibling_probe_404():
    # Submit the apex, whose sitemap lists a www sibling page that 404s. The www
    # URL is fetched as a sibling probe, not a primary page.
    routes = {
        "site.test/": html_page(),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://www.site.test/dead")),
        "www.site.test/dead": httpx.Response(404),
    }
    return await run(routes)


async def test_page_404_is_permanent_loss_not_error():
    result = await crawl_with(routes={
        ROOT: html_page(links=[DEAD]),
        DEAD: status_response(404),
    })
    assert result.errors == []
    assert result.permanent_losses == [PermanentLoss(url=DEAD, kind="http_404")]


async def test_page_410_records_gone():
    result = await crawl_with(routes={
        ROOT: html_page(links=[GONE]),
        GONE: status_response(410),
    })
    assert result.permanent_losses == [PermanentLoss(url=GONE, kind="http_410")]


async def test_loss_carries_both_url_forms_across_a_redirect():
    # Published manifests store a page under its final form, while a recheck
    # asks for whatever URL a link carries. Recording both forms lets the
    # publication side match either.
    result = await crawl_with(routes={
        ROOT: html_page(links=[MOVED]),
        MOVED: redirect_to(TARGET),
        TARGET: status_response(404),
    })
    assert result.permanent_losses == [
        PermanentLoss(url=MOVED, kind="http_404", final_url=TARGET)
    ]


async def test_direct_loss_leaves_final_url_empty():
    result = await crawl_with(routes={
        ROOT: html_page(links=[DEAD]),
        DEAD: status_response(404),
    })
    assert result.permanent_losses[0].final_url is None


async def test_other_4xx_and_5xx_stay_errors():
    result = await crawl_with(routes={
        ROOT: html_page(links=[FORBIDDEN, BROKEN]),
        FORBIDDEN: status_response(403),
        BROKEN: status_response(500),
    })
    assert result.permanent_losses == []
    assert {url for url, _ in result.errors} == {FORBIDDEN, BROKEN}


async def test_root_404_stays_unreachable_with_no_loss_record():
    result = await crawl_with(routes={ROOT: status_response(404)})
    assert result.root_error is True
    assert result.permanent_losses == []


async def test_sibling_probe_404_records_no_loss():
    # An unconfirmed sibling's pages are never published, so a dead sibling
    # URL is not evidence about the tracked site.
    result = await crawl_with_sibling_probe_404()
    assert result.permanent_losses == []


async def test_canonical_replacement_when_the_fold_drops_the_old_page():
    # OLD declares NEW as canonical, NEW is fetched and kept, the fold drops
    # OLD. The replacement is confirmed: the target is live and OLD is gone
    # from the kept set.
    result = await crawl_with(routes={
        ROOT: html_page(links=[NEW, OLD]),
        NEW: html_page(canonical=NEW),
        OLD: html_page(canonical=NEW),
    })
    assert result.permanent_losses == [
        PermanentLoss(url=OLD, kind="canonical_replacement", replacement=NEW)
    ]


async def test_replaced_page_that_wins_the_fold_emits_no_loss():
    # The replaced page won the fold: the frontier orders equal depth links by
    # normalized URL, so the page declaring the canonical (/aaa-old) is fetched
    # before its target (/zzz-new). It claims the shared identity first and
    # stays kept, so nothing was replaced in this crawl's output and no loss is
    # emitted. The recheck holds instead, bounded by the deadline.
    declarer = "https://site.test/aaa-old"
    target = "https://site.test/zzz-new"
    result = await crawl_with(routes={
        ROOT: html_page(links=[declarer, target]),
        declarer: html_page(canonical=target),
        target: html_page(canonical=target),
    })
    kept = {page.extract.url for page in result.pages}
    assert declarer in kept  # the declarer was fetched first and held the identity
    assert result.permanent_losses == []


async def test_stub_dropped_as_unusable_still_records_its_replacement():
    # OLD is a contentless shell that names NEW as canonical. It is dropped as
    # unusable, but the declaration is captured before that drop, so the live
    # target NEW is still recorded as its replacement.
    result = await crawl_with(routes={
        ROOT: html_page(links=[NEW, OLD]),
        NEW: html_page(canonical=NEW),
        OLD: stub_page(canonical=NEW),
    })
    assert OLD not in {page.extract.url for page in result.pages}
    assert result.permanent_losses == [
        PermanentLoss(url=OLD, kind="canonical_replacement", replacement=NEW)
    ]


async def test_unfetched_canonical_target_records_nothing():
    # OLD points at a canonical the crawl never fetched. The target is not
    # confirmed live, so no replacement is recorded, whether or not OLD stays
    # in the kept set.
    result = await crawl_with(routes={
        ROOT: html_page(links=[OLD]),
        OLD: html_page(canonical=ELSEWHERE_IN_SCOPE),
    })
    assert result.permanent_losses == []


async def test_two_unchanged_crawls_emit_identical_losses():
    # The property the publication side needs: rerunning the same site state
    # yields the same records.
    routes = {
        ROOT: html_page(links=[NEW, OLD, DEAD]),
        NEW: html_page(canonical=NEW),
        OLD: html_page(canonical=NEW),
        DEAD: status_response(404),
    }
    first = await crawl_with(routes=routes)
    second = await crawl_with(routes=routes)
    assert first.permanent_losses == second.permanent_losses


# --- normalization (the frontier and the nav set share this exact function) ---

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://Example.COM/Path", "http://example.com/Path"),          # host lowercased, path case kept
        ("https://example.com:443/a", "https://example.com/a"),          # default https port dropped
        ("http://example.com:80/a", "http://example.com/a"),             # default http port dropped
        ("https://example.com:8443/a", "https://example.com:8443/a"),    # non-default port kept
        ("https://example.com/a#frag", "https://example.com/a"),         # fragment dropped
        ("https://example.com/a?utm_source=x&id=7", "https://example.com/a?id=7"),  # tracking param dropped
        ("https://example.com", "https://example.com/"),                 # empty path becomes /
        ("http://93.184.216.34/a", "http://93.184.216.34/a"),            # IPv4 literal untouched
        (
            "http://[2606:2800:220:1:248:1893:25c8:1946]/a",
            "http://[2606:2800:220:1:248:1893:25c8:1946]/a",
        ),  # IPv6 literal re-bracketed after hostname strips brackets
        (
            "http://[2606:2800:220:1:248:1893:25c8:1946]:8080/a",
            "http://[2606:2800:220:1:248:1893:25c8:1946]:8080/a",
        ),
    ],
)
def test_normalize_canonicalizes_url(raw, expected):
    assert _normalize(raw) == expected


# --- crawl discovery scenarios ---

async def test_sitemap_first():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a", "https://site.test/b")),
        "site.test/a": _html(),
        "site.test/b": _html(),
    }
    result = await run(routes)
    assert result.discovery == "sitemap"
    assert {p.url for p in result.pages} == {"https://site.test/", "https://site.test/a", "https://site.test/b"}


async def test_robots_denied_root_never_requested():
    routes = {
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /"),
        "site.test/": _html(),
    }
    limits = CrawlLimits(politeness_delay=0)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.robots_denied
    assert "site.test/" not in fetcher.calls  # root never fetched under a full disallow


async def test_truncate_chars_governs_the_stored_extract():
    # A nondefault truncate_chars must reach extract_page rather than fall back
    # to its 5000 default. A page whose text runs far past a small limit proves
    # the crawl limit is what bounds the stored extract, guarding the wiring
    # that would otherwise make the crawl's own truncate_chars a placebo.
    body = (
        "<html><head><title>T</title></head><body><main><p>"
        + ("word " * 400)
        + "</p></main></body></html>"
    )
    routes = {"site.test/": httpx.Response(200, text=body, headers={"content-type": "text/html"})}
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=1, truncate_chars=40))
    assert result.pages
    assert len(result.pages[0].extract.truncated_text) <= 40


async def test_redirect_collapse_by_final_url():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap("https://site.test/page", "https://site.test/page/")
        ),
        "site.test/page": httpx.Response(301, headers={"location": "https://site.test/page/"}),
        "site.test/page/": _html(),
    }
    result = await run(routes)
    assert [p.url for p in result.pages].count("https://site.test/page/") == 1


async def test_per_url_robots_gate_never_fetches_disallowed():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /private"),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap("https://site.test/a", "https://site.test/private")
        ),
        "site.test/a": _html(),
        "site.test/private": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    kept = {p.url for p in result.pages}
    assert "https://site.test/private" not in kept
    assert "https://site.test/a" in kept
    assert "site.test/private" not in fetcher.calls  # gated before any fetch


async def test_root_500_is_a_root_error():
    # A 4xx/5xx status on the root is a root error (nothing to crawl). The same
    # status on a discovered page is only that page's error.
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/": httpx.Response(500),
    }
    result = await run(routes)
    assert result.root_error
    assert not result.pages


async def test_connect_error_root_is_a_root_error():
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/": httpx.ConnectError("connection refused"),
    }
    result = await run(routes)
    assert result.root_error
    assert not result.pages


async def test_nonexistent_domain_is_unreachable_not_robots_disallowed():
    # A name that does not resolve fails both the robots and the root fetch with
    # nxdomain. The robots branch only disallows a resolvable host that will not
    # answer, so a nonexistent domain falls through to the permissive robots and
    # then to a root error, and the run reports unreachable (exit 4), never
    # robots_disallowed (exit 3).
    async def resolver(host: str, port: int) -> list[str]:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    limits = CrawlLimits(politeness_delay=0)
    fetcher = Fetcher(limits, resolver=resolver)
    result = await crawl("https://does-not-exist.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.root_error
    assert not result.robots_denied
    assert outcome_of(result, None) == ("unreachable", None)


async def test_empty_dns_answer_is_unreachable():
    # An empty resolver answer is the same permanent fact as a name that does
    # not exist, so it too lands on unreachable rather than a robots disallow.
    async def resolver(host: str, port: int) -> list[str]:
        return []

    limits = CrawlLimits(politeness_delay=0)
    fetcher = Fetcher(limits, resolver=resolver)
    result = await crawl("https://no-records.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.root_error
    assert not result.robots_denied
    assert outcome_of(result, None) == ("unreachable", None)


async def test_transient_dns_failure_still_disallows_the_whole_crawl():
    # EAI_AGAIN is a transient resolver fault that stays transport, so a robots
    # fetch that hits it disallows the whole site as unreachable, exactly the
    # RFC 9309 stance a resolvable but silent host earns. The nxdomain split
    # deliberately preserves this.
    async def resolver(host: str, port: int) -> list[str]:
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    limits = CrawlLimits(politeness_delay=0)
    fetcher = Fetcher(limits, resolver=resolver)
    result = await crawl("https://flaky-dns.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.robots_denied
    assert result.robots_denied_reason == "robots_unreachable"


async def test_page_error_does_not_kill_crawl():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a", "https://site.test/bad")),
        "site.test/a": _html(),
        "site.test/bad": httpx.Response(503),
    }
    result = await run(routes)
    assert "https://site.test/a" in {p.url for p in result.pages}
    assert any("bad" in url for url, _ in result.errors)
    assert not result.root_error


async def test_connect_error_on_page_is_recorded_not_fatal():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a", "https://site.test/bad")),
        "site.test/a": _html(),
        "site.test/bad": httpx.ConnectError("boom"),
    }
    result = await run(routes)
    assert "https://site.test/a" in {p.url for p in result.pages}
    assert any("bad" in url for url, _ in result.errors)
    assert not result.root_error


# --- frontier: hard drops, determinism, nav priority, prefix cap ---

async def test_frontier_hard_drops_never_fetch_pagination_or_tags():
    # Pagination and archive URLs are refused at the frontier, before any
    # fetch, so they cost no cap slot, and a real docs page still gets fetched.
    links = '<a href="/blog?page=2">p</a><a href="/tag/x">t</a><a href="/docs/ok">d</a>'
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/docs/ok": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "https://site.test/docs/ok" in {p.url for p in result.pages}
    assert "site.test/blog" not in fetcher.calls  # ?page= hard-dropped before the fetch
    assert "site.test/tag/x" not in fetcher.calls


async def test_frontier_keeps_url_with_noise_word_only_in_query():
    # A /cart living inside a query value is not a cart page, so the frontier
    # must still fetch it. The hard-drop check reads the path, never the raw URL.
    links = '<a href="/docs?next=https://other.test/cart">d</a>'
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/docs": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "https://site.test/docs?next=https://other.test/cart" in {p.url for p in result.pages}


async def test_frontier_refuses_locale_variants_of_an_unrooted_site():
    # A root at / has no locale of its own, so every translated copy is a
    # variant and never fetched, while the original and the collision words
    # (/it/ can be IT services) still get their fetch.
    links = (
        '<a href="/vi/docs">v</a><a href="/zh-cn/docs">z</a>'
        '<a href="/it/consulting">i</a><a href="/docs/ok">d</a>'
    )
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/docs/ok": _html(),
        "site.test/it/consulting": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    kept = {p.url for p in result.pages}
    assert "https://site.test/docs/ok" in kept
    assert "https://site.test/it/consulting" in kept
    assert "site.test/vi/docs" not in fetcher.calls
    assert "site.test/zh-cn/docs" not in fetcher.calls
    # Two locale links out of four is no majority, so no locale is adopted.
    assert result.root_locale is None


async def test_unrooted_site_adopts_the_locale_its_links_live_under():
    # The starvation shape: the root sits at the bare domain but the content
    # lives under /en/. Refusing /en/ would leave a one page crawl, so the
    # dominant locale of the root's links becomes the root locale and only
    # the other languages drop.
    links = (
        '<a href="/en/guide">g</a><a href="/en/api">a</a>'
        '<a href="/en/about">b</a><a href="/fr/guide">f</a>'
    )
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/en/guide": _html(),
        "site.test/en/api": _html(),
        "site.test/en/about": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.root_locale == "en"
    kept = {p.url for p in result.pages}
    assert "https://site.test/en/guide" in kept
    assert "https://site.test/en/api" in kept
    assert "site.test/fr/guide" not in fetcher.calls
    # classify must judge the frontier's survivors the same way, so no kept
    # page may come back hard dropped as a locale variant.
    decided = classify(result).decisions
    assert all(decided[url].drop_reason != "locale variant" for url in kept)


async def test_language_chooser_root_adopts_deterministically():
    # A root that is only a language chooser carries equal locale links, so
    # the tie falls to the alphabetically first code every run.
    links = '<a href="/en/">e</a><a href="/fr/">f</a><a href="/de/">d</a>'
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/de/": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.root_locale == "de"
    assert "site.test/de/" in fetcher.calls
    assert "site.test/en/" not in fetcher.calls
    assert "site.test/fr/" not in fetcher.calls


async def test_site_without_locale_links_keeps_no_root_locale():
    links = '<a href="/docs/a">a</a><a href="/docs/b">b</a>'
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/docs/a": _html(),
        "site.test/docs/b": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.root_locale is None
    assert len(result.pages) == 3


async def test_frontier_keeps_the_roots_own_locale_and_refuses_the_rest():
    # A site living under /en/ keeps /en/ pages and refuses the other
    # languages before any fetch.
    links = '<a href="/en/guide">g</a><a href="/es/guia">e</a>'
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/en/": _html(links=links),
        "site.test/en/guide": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/en/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "https://site.test/en/guide" in {p.url for p in result.pages}
    assert "site.test/es/guia" not in fetcher.calls


async def test_frontier_determinism_pins_url_tiebreak():
    # Equal priority candidates enter in forward order in one run and reversed
    # order in the other, and both must produce the exact same kept list, which
    # pins the normalized URL tie-break (FIFO order alone would pass either).
    def routes_with(order: list[int]) -> dict[str, httpx.Response]:
        links = "".join(f'<a href="/p{i}">p{i}</a>' for i in order)
        routes = {
            "site.test/robots.txt": httpx.Response(404),
            "site.test/sitemap.xml": httpx.Response(404),
            "site.test/": _html(links=links),
        }
        for i in range(10):
            routes[f"site.test/p{i}"] = _html(title=f"p{i}")
        return routes

    limits = CrawlLimits(politeness_delay=0, page_cap=5)
    first = await run(routes_with(list(range(10))), limits=limits)
    second = await run(routes_with(list(reversed(range(10)))), limits=limits)
    expected = ["https://site.test/"] + [f"https://site.test/p{i}" for i in range(4)]
    assert [p.url for p in first.pages] == expected
    assert [p.url for p in second.pages] == expected
    assert first.discovery == "bfs"


async def test_nav_link_outranks_content_at_equal_bucket_and_depth():
    # A link tagged as nav and a content link at the same depth and bucket: the
    # nav one takes the single remaining slot, even though its URL sorts later.
    links = '<main><a href="/content-one">c</a></main><nav><a href="/nav-two">n</a></nav>'
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/content-one": _html(),
        "site.test/nav-two": _html(),
    }
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=2))
    kept = {p.url for p in result.pages}
    assert "https://site.test/nav-two" in kept
    assert "https://site.test/content-one" not in kept


async def test_frontier_bucket_rank_beats_depth_docs_over_misc():
    # The frontier now reads real bucket ranks. A docs page one level deeper
    # than a misc page still wins the single remaining slot on rank alone.
    links = '<a href="/misc-thing">m</a><a href="/docs/guide">d</a>'
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/sitemap.xml": httpx.Response(404)}
    routes["site.test/"] = _html(links=links)
    routes["site.test/misc-thing"] = _html()
    routes["site.test/docs/guide"] = _html()
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=2))
    # cap 2 is root plus one more, and the deeper docs page still takes it
    assert "https://site.test/docs/guide" in {p.url for p in result.pages}


async def test_single_prefix_site_fills_the_page_budget():
    # Everything lives under /docs/, more children than one round of the prefix
    # allowance. The old hard per prefix cap stranded such a site at about 21
    # pages. The soft allowance lifts that, so a budget of 30 must now fill all
    # 30 rather than starving under one prefix.
    docs = "".join(f'<a href="/docs/{i}">d{i}</a>' for i in range(60))
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/sitemap.xml": httpx.Response(404),
              "site.test/": _html(links=docs)}
    for i in range(60):
        routes[f"site.test/docs/{i}"] = _html()
    limits = CrawlLimits(politeness_delay=0, page_cap=30)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert len(result.pages) == 30  # the whole budget, not the old ~21 hard cap
    assert result.limit_hit == "page_cap"


async def test_prefix_allowance_keeps_a_flood_from_starving_a_small_prefix():
    # /aaa/ floods 200 children and sorts ahead of /zzz/ (equal misc bucket and
    # depth, so the URL tie-break puts aaa first). Without the prefix allowance
    # for each round, the flood would eat the whole page budget before /zzz/ got a
    # single slot. The allowance holds aaa to 20 in the first round, so all three
    # /zzz/ pages survive, and later rounds still fill the rest of the budget.
    flood = "".join(f'<a href="/aaa/{i:03d}">a{i}</a>' for i in range(200))
    small = "".join(f'<a href="/zzz/{i}">z{i}</a>' for i in range(3))
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/sitemap.xml": httpx.Response(404),
              "site.test/": _html(links=flood + small)}
    for i in range(200):
        routes[f"site.test/aaa/{i:03d}"] = _html()
    for i in range(3):
        routes[f"site.test/zzz/{i}"] = _html()
    limits = CrawlLimits(politeness_delay=0, page_cap=50)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    kept = {p.url for p in result.pages}
    assert all(f"https://site.test/zzz/{i}" in kept for i in range(3))  # not starved by the flood
    assert len(result.pages) == 50  # budget still filled
    assert result.limit_hit == "page_cap"


# --- sitemap index sweep ---

async def test_bounded_index_sweep_caps_children_and_prefers_recent():
    # 25 child sitemaps but only 20 are swept. The children carry no lastmod of
    # their own, so they rank by loc, and the zero padded names make that order
    # match the source order: sm-00..sm-19 win and sm-20..sm-24, past the cap,
    # drop. The 20 swept children carry 40 pages at the same depth: p00-p19 old,
    # p20-p39 recent. Preselection keeps the 20 most recent, so the frontier
    # (which orders by depth then URL, never lastmod) picks from those. A page low
    # in URL order but old loses its slot.
    children = "".join(f"<sitemap><loc>https://site.test/sm-{i:02d}.xml</loc></sitemap>" for i in range(25))
    index = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{children}</sitemapindex>"
    )
    routes: dict[str, _Route] = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=index),
    }
    for i in range(20):
        entries = []
        for j in (2 * i, 2 * i + 1):
            loc = f"https://site.test/s/p{j:02d}"
            entries.append((loc, "2020-01-01" if j < 20 else "2026-06-01"))
            routes[f"site.test/s/p{j:02d}"] = _html()
        routes[f"site.test/sm-{i:02d}.xml"] = httpx.Response(200, text=sitemap_lastmod(entries))
    for i in range(20, 25):
        routes[f"site.test/sm-{i:02d}.xml"] = httpx.Response(200, text=sitemap(f"https://site.test/over-{i}"))
        routes[f"site.test/over-{i}"] = _html()
    # attempt_cap pinned high so the sweep of twenty children is not cut off by the
    # default 3x page_cap budget (page_cap here is deliberately tiny).
    limits = CrawlLimits(politeness_delay=0, page_cap=4, attempt_cap=100)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert sum(1 for c in fetcher.calls if c.startswith("site.test/sm-")) == 20  # child cap
    assert not any(c.startswith("site.test/over-") for c in fetcher.calls)  # past the cap, never swept
    assert any("25 children" in detail for _, detail in result.diagnostics)  # omission recorded
    kept = {p.url for p in result.pages}
    assert "https://site.test/s/p20" in kept   # recent, survives preselection
    assert "https://site.test/s/p00" not in kept  # lowest URL but old, dropped in preselection


# --- provisional sibling admission ---

async def test_provisional_sibling_admission_www_sitemap_on_apex():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://www.site.test/a")),
        "www.site.test/robots.txt": httpx.Response(404),
        "www.site.test/a": httpx.Response(301, headers={"location": "https://site.test/a"}),
        "site.test/a": _html(),
    }
    result = await run(routes)
    # The www URL redirects into the apex, confirming equivalence, so /a is kept.
    assert "https://site.test/a" in {p.url for p in result.pages}


async def test_provisional_sibling_admission_apex_sitemap_on_www():
    # The other direction: submit www, sitemap lists apex URLs, and an apex page
    # that redirects into www confirms the pair.
    routes = {
        "www.site.test/": _html(),
        "www.site.test/robots.txt": httpx.Response(404),
        "www.site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a")),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/a": httpx.Response(301, headers={"location": "https://www.site.test/a"}),
        "www.site.test/a": _html(),
    }
    result = await run(routes, root="https://www.site.test/")
    assert "https://www.site.test/a" in {p.url for p in result.pages}


async def test_sibling_confirmed_by_cross_host_canonical():
    canonical = '<link rel="canonical" href="https://site.test/a"/>'
    body = f'<html><head>{canonical}<title>T</title></head><body><p>hello world content ok</p></body></html>'
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://www.site.test/a")),
        "www.site.test/robots.txt": httpx.Response(404),
        "www.site.test/a": httpx.Response(200, text=body, headers={"content-type": "text/html"}),
    }
    result = await run(routes)
    # A cross-host canonical to the apex confirms the pair, so no sibling drop.
    assert not any("sibling" in detail.lower() for _, detail in result.diagnostics)
    assert any(p.url.endswith("/a") for p in result.pages)


async def test_unconfirmed_sibling_dropped_and_recorded():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap(*[f"https://www.site.test/{i}" for i in range(5)])
        ),
        "www.site.test/robots.txt": httpx.Response(404),
    }
    for i in range(5):
        routes[f"www.site.test/{i}"] = _html()  # 200, never redirects or canonicals to apex
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert all(not p.url.startswith("https://www.site.test/") for p in result.pages)
    assert any("sibling" in detail.lower() for _, detail in result.diagnostics)
    probes = [c for c in fetcher.calls if c.startswith("www.site.test/") and not c.endswith("robots.txt")]
    assert len(probes) == 3  # the probe budget, so probes 4 and 5 are never fetched
    assert "www.site.test/3" not in fetcher.calls and "www.site.test/4" not in fetcher.calls


async def test_sibling_eviction_refunds_slots_for_primary_pages():
    # Submit www, and the apex siblings sort ahead of the www primaries and get
    # probed first. None confirm, so they are evicted and the provisional slots
    # they held never block the primaries that follow.
    apex = [f"https://site.test/{i}" for i in range(3)]          # siblings, sort first
    primary = [f"https://www.site.test/p{i}" for i in range(5)]
    routes: dict[str, _Route] = {
        "www.site.test/": _html(),
        "www.site.test/robots.txt": httpx.Response(404),
        "www.site.test/sitemap.xml": httpx.Response(200, text=sitemap(*apex, *primary)),
        "site.test/robots.txt": httpx.Response(404),
    }
    for i in range(3):
        routes[f"site.test/{i}"] = _html()  # 200, never confirms equivalence
    for i in range(5):
        routes[f"www.site.test/p{i}"] = _html()
    # attempt_cap pinned high so sibling probes plus primaries are not cut off
    # by the default 3x page_cap budget (page_cap here is deliberately tiny).
    result = await run(routes, root="https://www.site.test/",
                       limits=CrawlLimits(politeness_delay=0, page_cap=4, attempt_cap=100))
    kept = {p.url for p in result.pages}
    assert all(not u.startswith("https://site.test/") for u in kept)
    assert sum(u.startswith("https://www.site.test/p") for u in kept) == 3  # root + 3 fills cap 4


async def test_canonical_collapse_refunds_cap_slot():
    # Bind the cap at 3 (root plus two pages). /x and /y both canonicalize to
    # /x, so /y collapses and its slot must go to /z, a distinct later page that
    # can only be kept if the collapse refunded the slot rather than spending it.
    canonical = '<link rel="canonical" href="https://site.test/x"/>'
    dup = f"<html><head>{canonical}<title>T</title></head><body><p>hi there ok</p></body></html>"
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/": _html(),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap("https://site.test/x", "https://site.test/y", "https://site.test/z")
        ),
        "site.test/x": httpx.Response(200, text=dup, headers={"content-type": "text/html"}),
        "site.test/y": httpx.Response(200, text=dup, headers={"content-type": "text/html"}),
        "site.test/z": _html(),
    }
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=3))
    urls = [p.url for p in result.pages]
    assert urls.count("https://site.test/x") == 1
    assert "https://site.test/y" not in urls
    assert "https://site.test/z" in urls  # /y collapsing refunded the slot /z fills
    assert len(urls) == 3


async def test_canonical_collapse_to_unfetched_target():
    # /a and /b both canonicalize to /z, which is never fetched (not in the
    # sitemap). They are the same content under two URLs, so only the first
    # survives even though the canonical target was never seen on its own.
    canonical = '<link rel="canonical" href="https://site.test/z"/>'
    dup = f"<html><head>{canonical}<title>T</title></head><body><p>hi there ok</p></body></html>"
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/": _html(),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a", "https://site.test/b")),
        "site.test/a": httpx.Response(200, text=dup, headers={"content-type": "text/html"}),
        "site.test/b": httpx.Response(200, text=dup, headers={"content-type": "text/html"}),
    }
    result = await run(routes)
    urls = [p.url for p in result.pages]
    assert (urls.count("https://site.test/a") + urls.count("https://site.test/b")) == 1


# --- caps and terminations ---

async def test_bfs_page_cap_fills_exactly():
    # A BFS site with more pages than the cap fills exactly page_cap and
    # reports page_cap as the limit hit (routine success, not degradation).
    links = "".join(f'<a href="/p{i}">p{i}</a>' for i in range(30))
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/sitemap.xml": httpx.Response(404),
              "site.test/": _html(links=links)}
    for i in range(30):
        routes[f"site.test/p{i}"] = _html()
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=10))
    assert len(result.pages) == 10
    assert result.limit_hit == "page_cap"


async def test_attempt_cap_truncates_with_partial_flag():
    links = "".join(f'<a href="/p{i}">p{i}</a>' for i in range(30))
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/sitemap.xml": httpx.Response(404)}
    routes["site.test/"] = _html(links=links)
    for i in range(30):
        routes[f"site.test/p{i}"] = _html()
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=100, attempt_cap=5))
    assert result.limit_hit == "attempt_cap"
    # Degraded but partial: the root plus the pages fetched before the cap fired,
    # not a clean full crawl and not an empty failure.
    assert 1 < len(result.pages) < 30
    assert not result.root_error
    assert result.kept == len(result.pages)


async def test_kept_page_over_body_cap_lands_in_truncated_pages():
    # A body cut at the fetch cap still yields a kept page, and the crawl
    # names it so the caller can say the entry came from incomplete content.
    big = _html(links="<p>" + "filler words here " * 40 + "</p>")
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/big">big</a>'),
        "site.test/big": big,
    }
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=20, body_cap=200))
    assert result.truncated_pages == ["https://site.test/big"]


async def test_attempt_cap_during_sitemap_is_not_a_clean_success():
    # The attempt budget runs out on the sitemap fetch itself. That terminal
    # outcome must surface as limit_hit, not be swallowed into a root only crawl
    # that looks like a clean success.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a")),
        "site.test/a": _html(),
    }
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=10, attempt_cap=2))
    assert result.limit_hit == "attempt_cap"
    assert {p.url for p in result.pages} == {"https://site.test/"}
    assert not result.root_error


async def test_deadline_killing_root_is_not_a_root_error():
    # A deadline that fires on the root fetch is a budget outcome, not an
    # unreachable root error: root_error stays false, limit_hit is "deadline",
    # zero pages kept. The offline layer maps that to timeout_budget.
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/sitemap.xml": httpx.Response(404), "site.test/": _html()}
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, crawl_deadline=0))
    assert result.limit_hit == "deadline"
    assert not result.root_error
    assert not result.pages


async def test_non_html_root_recorded_not_parsed():
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": httpx.Response(200, text="{}", headers={"content-type": "application/json"}),
    }
    result = await run(routes)
    assert not result.pages
    assert ("https://site.test/", "application/json") in result.non_html


async def test_root_page_present_in_sitemap_mode():
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a")),
        "site.test/a": _html(),
    }
    result = await run(routes)
    assert "https://site.test/" in {p.url for p in result.pages}
    assert result.root_url == "https://site.test/"
    assert result.pages[0].url == "https://site.test/"  # the served root leads the inventory


# --- sitemaps are the primary URL source, so they must survive intact ---

async def test_large_sitemap_is_not_truncated_by_the_page_body_cap():
    # The page body cap is tiny here, but a sitemap listing more URLs than fit
    # in that cap must still parse whole, because each sitemap fetch passes a
    # larger cap for its own request set to the sitemap protocol's bound. If the page
    # cap governed sitemap fetches, the XML would truncate mid-element and every
    # URL past the cut would silently vanish.
    locs = [f"https://site.test/p{i:03d}" for i in range(60)]
    routes: dict[str, _Route] = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap(*locs)),
    }
    for loc in locs:
        routes[loc.replace("https://", "")] = _html()
    limits = CrawlLimits(politeness_delay=0, page_cap=100, body_cap=2000)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.discovery == "sitemap"
    kept = {p.url for p in result.pages}
    for loc in locs:
        assert loc in kept  # nothing dropped past the page body cap


async def test_gzipped_sitemap_is_gunzipped_before_parse():
    # A sitemap.xml.gz declared in robots arrives as raw gzip bytes under an
    # identity content-encoding, so discovery inflates it itself before parsing.
    body = sitemap("https://site.test/a", "https://site.test/b").encode()
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nSitemap: https://site.test/sitemap.xml.gz"
        ),
        "site.test/sitemap.xml.gz": httpx.Response(
            200, content=gzip.compress(body), headers={"content-type": "application/gzip"}
        ),
        "site.test/a": _html(),
        "site.test/b": _html(),
    }
    result = await run(routes)
    assert result.discovery == "sitemap"
    kept = {p.url for p in result.pages}
    assert "https://site.test/a" in kept
    assert "https://site.test/b" in kept


async def test_gzipped_sitemap_over_cap_is_skipped_not_inflated(monkeypatch):
    # A .gz whose DECODED size blows the sitemap cap must be dropped whole,
    # never expanded into memory. The payload is a valid sitemap listing pages
    # with real routes, so an unbounded decode would parse it and keep those
    # pages. Bounding the decode returns nothing, falls back to BFS, and none of
    # those URLs over the cap appear. The wire body stays under the cap, so only
    # bounding the decoded size catches it.
    monkeypatch.setattr("llmstxt_core.discover._SITEMAP_BODY_CAP", 2000)
    locs = [f"https://site.test/p{i:03d}" for i in range(100)]
    xml = sitemap(*locs)
    assert len(xml) > 2000  # decoded XML blows the shrunk cap
    bomb = gzip.compress(xml.encode())
    assert len(bomb) < 2000  # the wire body slips under the cap
    routes: dict[str, _Route] = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nSitemap: https://site.test/sitemap.xml.gz"
        ),
        "site.test/sitemap.xml.gz": httpx.Response(
            200, content=bomb, headers={"content-type": "application/gzip"}
        ),
        "site.test/sitemap.xml": httpx.Response(404),
    }
    for loc in locs:
        routes[loc.replace("https://", "")] = _html()
    result = await run(routes)
    kept = {p.url for p in result.pages}
    assert result.discovery == "bfs"
    assert kept == {"https://site.test/"}
    assert "https://site.test/p000" not in kept  # an unbounded decode would keep it


async def test_declared_sitemap_cap_limits_candidates_and_records():
    # A robots.txt listing far more Sitemap lines than the cap must try only the
    # first few, so a flood cannot drain the attempt budget before BFS runs.
    declared = "".join(f"Sitemap: https://site.test/sm-{i}.xml\n" for i in range(15))
    routes: dict[str, _Route] = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\n" + declared),
        "site.test/sitemap.xml": httpx.Response(404),
    }
    for i in range(15):
        routes[f"site.test/sm-{i}.xml"] = httpx.Response(404)
    limits = CrawlLimits(politeness_delay=0, page_cap=20, attempt_cap=100)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    tried = [c for c in fetcher.calls if c.startswith("site.test/sm-")]
    assert len(tried) == 10  # only the first ten declared sitemaps are tried
    assert any("15 sitemaps" in detail for _, detail in result.diagnostics)
    assert not result.errors  # the omission is a policy note, never a fetch error


async def test_robots_origin_key_ignores_default_port():
    # A redirect Location that spells out :443 names the same origin as the bare
    # host, so it must reuse the cached robots rather than fetch it a second time.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a")),
        "site.test/a": httpx.Response(301, headers={"location": "https://site.test:443/b"}),
        "site.test/b": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert fetcher.calls.count("site.test/robots.txt") == 1  # the :443 hop reuses the cache
    assert "https://site.test/b" in {p.url for p in result.pages}


# --- robots reachability policy (RFC 9309 2.3.1.4) and redirect depth ---

async def test_robots_5xx_disallows_the_whole_crawl():
    # An unreachable robots (HTTP 5xx) is a full disallow, so the root is never
    # fetched and the run reports a robots denial rather than crawling blind.
    routes = {
        "site.test/robots.txt": httpx.Response(503),
        "site.test/": _html(),
    }
    limits = CrawlLimits(politeness_delay=0)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.robots_denied
    assert result.robots_denied_reason == "robots_server_error"  # our policy, not a real Disallow
    assert "site.test/" not in fetcher.calls  # root never fetched under the disallow


async def test_robots_network_failure_disallows_the_whole_crawl():
    # A robots.txt that cannot be reached at all (transport error) is treated
    # the same as a 5xx: a full disallow.
    routes = {
        "site.test/robots.txt": httpx.ConnectError("boom"),
        "site.test/": _html(),
    }
    limits = CrawlLimits(politeness_delay=0)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.robots_denied
    assert result.robots_denied_reason == "robots_unreachable"  # transport, not a real Disallow
    assert "site.test/" not in fetcher.calls


async def test_real_disallow_leaves_no_policy_reason():
    # A site that truly forbids everything reports the denial with no policy
    # reason, so diagnostics can tell it apart from an unreachable robots.
    routes = {
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /"),
        "site.test/": _html(),
    }
    limits = CrawlLimits(politeness_delay=0)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.robots_denied
    assert result.robots_denied_reason is None
    assert "site.test/" not in fetcher.calls


async def test_robots_4xx_leaves_the_crawl_unrestricted():
    # A 4xx robots is "unavailable" and imposes no restrictions, so the crawl
    # proceeds and a nominally private path is still fetched.
    routes = {
        "site.test/robots.txt": httpx.Response(403),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/private">p</a>'),
        "site.test/private": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert not result.robots_denied
    assert "https://site.test/private" in {p.url for p in result.pages}


async def test_robots_204_leaves_the_crawl_unrestricted():
    # A 204 with no body is still a successful download (RFC 9309 2.3.1.1), so
    # it parses to no rules and a nominally private path is fetched.
    routes = {
        "site.test/robots.txt": httpx.Response(204),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/private">p</a>'),
        "site.test/private": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert not result.robots_denied
    assert "https://site.test/private" in {p.url for p in result.pages}


async def test_robots_unsupported_encoding_leaves_the_crawl_unrestricted():
    # A robots served with an encoding we refuse is a responding but awkward
    # server, not an unreachable one, so it imposes no rules rather than a
    # whole site disallow.
    routes = {
        "site.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nDisallow: /", headers={"content-encoding": "compress"}
        ),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/private">p</a>'),
        "site.test/private": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert not result.robots_denied
    assert result.robots_denied_reason is None
    assert "https://site.test/private" in {p.url for p in result.pages}


async def test_robots_deadline_is_not_a_disallow():
    # A crawl deadline that fires on the robots fetch is a budget outcome, not
    # the site refusing us, so it surfaces as a limit, never a robots denial.
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/": _html()}
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, crawl_deadline=0))
    assert not result.robots_denied
    assert result.limit_hit == "deadline"


async def test_robots_attempt_cap_is_not_a_disallow():
    # Exhausting the attempt budget on the robots fetch is a budget outcome too,
    # so it surfaces as a limit and never a robots denial. The cap of 1 is spent
    # on the robots fetch, so the root fetch trips the same cap.
    routes = {"site.test/robots.txt": httpx.Response(404), "site.test/": _html()}
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, attempt_cap=1))
    assert not result.robots_denied
    assert result.limit_hit == "attempt_cap"


async def test_robots_follows_redirects_to_the_five_hop_limit():
    # RFC 9309 says a crawler should follow at least five redirects for
    # robots.txt, across authorities. The rules take effect only if the final
    # body is reached, so a /private disallow five hops deep must still gate.
    routes = {
        "site.test/robots.txt": httpx.Response(301, headers={"location": "https://a.test/robots.txt"}),
        "a.test/robots.txt": httpx.Response(301, headers={"location": "https://b.test/robots.txt"}),
        "b.test/robots.txt": httpx.Response(301, headers={"location": "https://c.test/robots.txt"}),
        "c.test/robots.txt": httpx.Response(301, headers={"location": "https://d.test/robots.txt"}),
        "d.test/robots.txt": httpx.Response(301, headers={"location": "https://e.test/robots.txt"}),
        "e.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /private"),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/a">a</a><a href="/private">p</a>'),
        "site.test/a": _html(),
        "site.test/private": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    kept = {p.url for p in result.pages}
    assert not result.robots_denied
    assert "https://site.test/a" in kept
    assert "https://site.test/private" not in kept  # the body five hops deep was parsed
    assert "site.test/private" not in fetcher.calls
    assert "e.test/robots.txt" in fetcher.calls  # the fifth hop was actually followed


async def test_robots_redirect_exhaustion_leaves_the_crawl_unrestricted():
    # A sixth redirect blows the five hop budget, and an exhausted robots is
    # "unavailable" (RFC 9309 2.3.1.2), not unreachable, so it imposes no rules
    # and a nominally private path is still fetched.
    routes = {
        "site.test/robots.txt": httpx.Response(301, headers={"location": "https://a.test/robots.txt"}),
        "a.test/robots.txt": httpx.Response(301, headers={"location": "https://b.test/robots.txt"}),
        "b.test/robots.txt": httpx.Response(301, headers={"location": "https://c.test/robots.txt"}),
        "c.test/robots.txt": httpx.Response(301, headers={"location": "https://d.test/robots.txt"}),
        "d.test/robots.txt": httpx.Response(301, headers={"location": "https://e.test/robots.txt"}),
        "e.test/robots.txt": httpx.Response(301, headers={"location": "https://f.test/robots.txt"}),
        "f.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /private"),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/private">p</a>'),
        "site.test/private": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert not result.robots_denied
    assert result.robots_denied_reason is None
    assert "https://site.test/private" in {p.url for p in result.pages}
    assert "f.test/robots.txt" not in fetcher.calls  # the sixth hop was never followed


async def test_robots_crawl_delay_is_threaded_to_the_fetcher(monkeypatch):
    # A robots Crawl-delay must reach the fetcher so later hits to that host wait
    # it. Patch the sleep so the test never blocks, then assert the host picked up
    # the declared delay and the fetcher tried to wait it.
    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("llmstxt_core.fetch.asyncio.sleep", fake_sleep)
    routes = {
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\nCrawl-delay: 3"),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/a">a</a>'),
        "site.test/a": _html(),
    }
    limits = CrawlLimits(politeness_delay=0)  # floor 0, so only the crawl delay spaces hits
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert fetcher._host_delay["site.test"] == 3.0
    assert any(abs(s - 3.0) < 0.5 for s in slept)  # a hit to the host waited the delay
    assert "https://site.test/a" in {p.url for p in result.pages}


async def test_truncate_chars_limit_is_threaded_into_extraction():
    # The configured truncate_chars must reach extraction, so a small value
    # visibly shortens the stored page text against a generous one.
    body = "<html><head><title>T</title></head><body><p>" + "word " * 200 + "</p></body></html>"
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": httpx.Response(200, text=body, headers={"content-type": "text/html"}),
    }

    async def root_text(truncate: int) -> str:
        limits = CrawlLimits(politeness_delay=0, truncate_chars=truncate)
        fetcher = routed_fetcher(routes, limits)
        result = await crawl("https://site.test/", limits, fetcher=fetcher)
        await fetcher.aclose()
        return result.pages[0].extract.truncated_text

    short = await root_text(50)
    full = await root_text(5000)
    assert len(short) <= 50
    assert len(full) > len(short)  # the larger limit keeps more of the body


# --- scope, robustness, and ordering guards ---

def test_sibling_host_pairs_apex_and_www_across_suffixes():
    # The apex and its www twin pair up through the Public Suffix List, so a
    # suffix spanning several labels like site.co.uk pairs too. A deeper
    # subdomain and an IP literal get no sibling.
    assert sibling_host("site.test") == "www.site.test"
    assert sibling_host("www.site.test") == "site.test"
    assert sibling_host("docs.site.test") is None
    assert sibling_host("www.docs.site.test") is None
    assert sibling_host("93.184.216.34") is None
    assert sibling_host("site.co.uk") == "www.site.co.uk"
    assert sibling_host("www.site.co.uk") == "site.co.uk"
    assert sibling_host("blog.example.co.uk") is None


def test_same_registrable_domain_pairs_by_public_suffix_apex():
    # A subdomain shares its owner's registrable domain, so a move onto
    # app.example.com stays trusted while a different domain does not. A
    # multi-tenant suffix keeps tenants apart: github.io users draw separate
    # registrable domains. A host with no registrable domain (an IP literal or a
    # single label like localhost) matches only itself.
    assert same_registrable_domain("app.example.com", "example.com")
    assert same_registrable_domain("example.com", "example.com")
    assert same_registrable_domain("site.test", "app.site.test")
    assert not same_registrable_domain("evil.test", "site.test")
    assert not same_registrable_domain("user1.github.io", "user2.github.io")
    assert same_registrable_domain("93.184.216.34", "93.184.216.34")
    assert not same_registrable_domain("93.184.216.34", "example.com")
    assert same_registrable_domain("localhost", "localhost")
    assert not same_registrable_domain("localhost", "example.com")


def test_lastmod_ordering_is_timezone_independent(monkeypatch):
    # Two naive lastmod stamps must order the same under any machine timezone.
    # A naive .timestamp() would read local time and flip the order across zones.
    older, newer = "2020-01-01T00:00:00", "2026-01-01T00:00:00"
    ranks = []
    for tz in ("UTC", "Asia/Kolkata", "America/Los_Angeles"):
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        ranks.append((_recency_rank(_parse_lastmod(older)), _recency_rank(_parse_lastmod(newer))))
    monkeypatch.delenv("TZ", raising=False)
    time.tzset()
    assert all(pair == ranks[0] for pair in ranks)  # identical in every zone
    assert ranks[0][1] < ranks[0][0]  # newer sorts first


async def test_page_cap_not_exceeded_by_sibling_confirmation():
    # cap=2 holds one provisional sibling, then a confirming sibling promotes it.
    # The confirming page cannot push the kept count to 3.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap("https://www.site.test/a", "https://www.site.test/b")
        ),
        "www.site.test/robots.txt": httpx.Response(404),
        "www.site.test/a": _html(),  # 200, never confirms: held as provisional
        "www.site.test/b": httpx.Response(301, headers={"location": "https://site.test/b"}),
        "site.test/b": _html(),  # the redirect target confirms the pair
    }
    # attempt_cap pinned high so the probes plus the confirming redirect are not
    # cut off by the default 3x page_cap budget (page_cap here is deliberately tiny).
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=2, attempt_cap=100))
    assert len(result.pages) == 2  # exactly the cap, never cap + 1


async def test_off_scope_redirect_is_dropped_and_links_not_expanded():
    # A same-host page that redirects to a foreign host must not be kept, and its
    # links must never be expanded into the frontier.
    other_links = '<a href="https://jobs.other.example/deep">d</a>'
    routes = {
        "site.test/": _html(links='<a href="/careers">c</a>'),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/careers": httpx.Response(301, headers={"location": "https://jobs.other.example/x"}),
        "jobs.other.example/x": _html(links=other_links),
        "jobs.other.example/deep": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    kept = {p.url for p in result.pages}
    assert kept == {"https://site.test/"}
    assert "jobs.other.example/x" not in fetcher.calls  # the out of scope hop is refused
    assert "jobs.other.example/deep" not in fetcher.calls  # its links never expand
    assert any("out of scope" in detail for _, detail in result.errors)


async def test_off_host_declared_sitemap_is_not_fetched():
    # A robots.txt on the submitted host can point Sitemap at any host. Fetching
    # that URL on another host leaks our address and reaches past scope, so discovery
    # drops it, records the skip, and falls back to BFS over the root's links.
    routes = {
        "site.test/": _html(links='<a href="/a">a</a>'),
        "site.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nSitemap: https://evil.test/sitemap.xml"
        ),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/a": _html(),
        "evil.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/leak")),
        "site.test/leak": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "evil.test/sitemap.xml" not in fetcher.calls  # sitemap on another host never fetched
    assert result.discovery == "bfs"  # falls back over the root's links
    assert "https://site.test/a" in {p.url for p in result.pages}
    assert any("out of scope sitemap skipped" in detail for _, detail in result.diagnostics)


async def test_in_scope_declared_sitemap_still_fetched():
    # The www sibling stays in scope, so a Sitemap declared on it is fetched
    # normally: the scope gate blocks foreign hosts, not the apex/www twin.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nSitemap: https://www.site.test/sitemap.xml"
        ),
        "www.site.test/robots.txt": httpx.Response(404),
        "www.site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a")),
        "site.test/a": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.discovery == "sitemap"
    assert "https://site.test/a" in {p.url for p in result.pages}


async def test_sitemap_redirect_to_another_host_is_refused_and_falls_back_to_bfs():
    # An in-scope /sitemap.xml that 301s to another host must not be followed.
    # The scope gate refuses the redirect hop, so the foreign sitemap is never
    # fetched, its address never leaks, and discovery falls back to BFS.
    routes = {
        "site.test/": _html(links='<a href="/a">a</a>'),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(301, headers={"location": "https://evil.test/sm.xml"}),
        "site.test/a": _html(),
        "evil.test/sm.xml": httpx.Response(200, text=sitemap("https://site.test/leak")),
        "site.test/leak": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "evil.test/sm.xml" not in fetcher.calls  # the redirect hop is refused
    kept = {p.url for p in result.pages}
    assert result.discovery == "bfs"  # falls back over the root's links
    assert "https://site.test/a" in kept
    assert "https://site.test/leak" not in kept  # the foreign sitemap seeds nothing


async def test_sitemap_index_child_on_another_host_is_refused():
    # A sitemap index on the submitted host can list child locs on any host.
    # Each child fetch is scope gated the same as a page, so a child on another
    # host is never fetched and discovery falls back to BFS.
    index = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<sitemap><loc>https://evil.test/child.xml</loc></sitemap>"
        "</sitemapindex>"
    )
    routes = {
        "site.test/": _html(links='<a href="/a">a</a>'),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=index),
        "site.test/a": _html(),
        "evil.test/child.xml": httpx.Response(200, text=sitemap("https://site.test/leak")),
        "site.test/leak": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "evil.test/child.xml" not in fetcher.calls  # the index child is refused
    kept = {p.url for p in result.pages}
    assert result.discovery == "bfs"
    assert "https://site.test/a" in kept
    assert "https://site.test/leak" not in kept


async def test_frontier_cap_bounds_links_admitted_from_one_page():
    # With page_cap=1 the frontier cap is max(2000, 50) = 2000, and one slot is
    # the root, so a page linking far more than that admits at most 1999. The
    # cap for each prefix only bounds dequeues, so without the frontier cap the whole
    # link list would land on the heap. Two runs with the links in opposite DOM
    # order admit the same count, so the bound is deterministic.
    count = 2500

    async def discovered_for(order: range | list[int]) -> int:
        links = "".join(f'<a href="/p{i:04d}">p{i}</a>' for i in order)
        routes = {
            "site.test/robots.txt": httpx.Response(404),
            "site.test/sitemap.xml": httpx.Response(404),
            "site.test/": _html(links=links),
        }
        limits = CrawlLimits(politeness_delay=0, page_cap=1)
        fetcher = routed_fetcher(routes, limits)
        result = await crawl("https://site.test/", limits, fetcher=fetcher)
        await fetcher.aclose()
        assert result.discovered == 1999  # 2000 cap minus the root's own slot
        assert result.discovered < count
        assert [p.url for p in result.pages] == ["https://site.test/"]
        # The overflow is a plain counter, not an error: like reaching page_cap,
        # it only means the site outgrew the budget.
        assert result.frontier_dropped == count - 1999
        assert not result.errors
        return result.discovered

    forward = await discovered_for(range(count))
    reverse = await discovered_for(list(reversed(range(count))))
    assert forward == reverse  # the bound does not depend on link order


async def test_malformed_candidate_url_does_not_crash_crawl():
    # A sitemap listing a URL with a bad port must not end the crawl. The
    # malformed entry is skipped and the valid pages still come through.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap("https://site.test/a", "https://site.test:bad/x")
        ),
        "site.test/a": _html(),
    }
    result = await run(routes)
    kept = {p.url for p in result.pages}
    assert "https://site.test/a" in kept
    assert "https://site.test/" in kept


async def test_duplicate_sitemap_entry_keeps_the_newer_lastmod():
    # /aaa appears first with an old stamp, then again with a recent one. The
    # recent stamp must win so /aaa survives the 5x recency cut, where the old
    # stamp would drop it behind the middling filler entries.
    entries = [("https://site.test/aaa", "2000-01-01")]
    entries += [(f"https://site.test/o{i:02d}", "2015-01-01") for i in range(11)]
    entries += [("https://site.test/aaa", "2030-01-01")]
    routes: dict[str, _Route] = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap_lastmod(entries)),
        "site.test/aaa": _html(),
    }
    for i in range(11):
        routes[f"site.test/o{i:02d}"] = _html()
    # cap=2 makes the 5x cut ten entries, fewer than the twelve distinct URLs,
    # so recency decides whether /aaa is even a candidate.
    result = await run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=2))
    assert "https://site.test/aaa" in {p.url for p in result.pages}


async def test_fetched_counts_only_2xx_responses():
    # /a returns 200 and counts, /b returns 304 and must not. fetched stays at
    # the root plus /a, never the 304.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a", "https://site.test/b")),
        "site.test/a": _html(),
        "site.test/b": httpx.Response(304),
    }
    result = await run(routes)
    assert result.fetched == 2  # root and /a only, the 304 is not counted


async def test_gzip_detected_by_magic_not_suffix():
    # A .gz URL served with Content-Encoding: gzip is already inflated by the
    # fetcher, so the bytes discovery sees are plain XML. Detection by magic
    # bytes leaves that XML alone. Keying off the .gz suffix instead would try
    # to inflate plain XML, raise, and lose the whole sitemap.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nSitemap: https://site.test/sitemap.xml.gz"
        ),
        "site.test/sitemap.xml.gz": httpx.Response(
            200, text=sitemap("https://site.test/a", "https://site.test/b"),
            headers={"content-type": "application/xml"},
        ),
        "site.test/a": _html(),
        "site.test/b": _html(),
    }
    result = await run(routes)
    assert result.discovery == "sitemap"
    kept = {p.url for p in result.pages}
    assert "https://site.test/a" in kept and "https://site.test/b" in kept


async def test_sitemap_with_only_root_falls_back_to_bfs():
    # A sitemap that lists just the root offers no new URLs, so discovery must
    # fall back to BFS over the root's links rather than report a one page
    # sitemap crawl.
    routes = {
        "site.test/": _html(links='<a href="/a">a</a>'),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/")),
        "site.test/a": _html(),
    }
    result = await run(routes)
    assert result.discovery == "bfs"
    assert "https://site.test/a" in {p.url for p in result.pages}


# --- robustness fixes: diagnostics vs errors, bad roots, empty pages ---

async def test_over_cap_declared_sitemaps_note_is_a_diagnostic_not_an_error():
    # Eleven declared sitemaps trip the cap, but the first already yields pages.
    # The omission note is a policy diagnostic, so errors stays empty and the run
    # is not partial: outcome_of with no report says the render is worth trying.
    declared = "".join(f"Sitemap: https://site.test/sm-{i}.xml\n" for i in range(11))
    routes: dict[str, _Route] = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(200, text="User-agent: *\n" + declared),
        "site.test/sm-0.xml": httpx.Response(200, text=sitemap("https://site.test/a", "https://site.test/b")),
        "site.test/a": _html(),
        "site.test/b": _html(),
    }
    for i in range(1, 11):
        routes[f"site.test/sm-{i}.xml"] = httpx.Response(404)
    result = await run(routes)
    assert result.errors == []  # the cap note is not a fetch failure
    assert any("11 sitemaps" in detail for _, detail in result.diagnostics)
    assert outcome_of(result, None) is None  # nothing blocks the render, so not partial
    assert "https://site.test/a" in {p.url for p in result.pages}


async def test_malformed_ipv6_root_is_a_root_error_not_a_crash():
    # A root URL with an unterminated IPv6 literal never parses. The crawl must
    # report it as a root error and derive no host from it, never raise.
    result = await run({}, root="https://[::1")
    assert result.root_error
    assert not result.pages


async def test_root_adopts_locale_at_exactly_two_thirds():
    # Two of three in scope links carry /en/, exactly two thirds, which now
    # clears the adoption bar. The root adopts "en", so its /en/ pages survive
    # rather than dropping as variants of an unrooted site.
    links = '<a href="/en/docs">d</a><a href="/en/api">a</a><a href="/contact">c</a>'
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links=links),
        "site.test/en/docs": _html(),
        "site.test/en/api": _html(),
        "site.test/contact": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert result.root_locale == "en"
    kept = {p.url for p in result.pages}
    assert "https://site.test/en/docs" in kept
    assert "https://site.test/en/api" in kept


async def test_titleless_page_with_body_text_is_kept():
    # A discovered page with real body text but no <title> still has something
    # to render, so it is kept, not dropped as an empty shell.
    notitle = httpx.Response(
        200,
        text="<html><body><p>real content words here to render</p></body></html>",
        headers={"content-type": "text/html"},
    )
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/notitle">n</a>'),
        "site.test/notitle": notitle,
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "https://site.test/notitle" in {p.url for p in result.pages}


async def test_empty_shell_root_still_crawls_its_sitemap():
    # An SPA style shell homepage extracts to nothing, but its sitemap still
    # lists real pages. The empty root must not abort discovery: the sitemap is
    # fetched, its pages are kept, and the shell root stays as the home anchor.
    shell = httpx.Response(
        200,
        text='<html><head></head><body><div id="app"></div></body></html>',
        headers={"content-type": "text/html"},
    )
    routes = {
        "site.test/": shell,
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap("https://site.test/a", "https://site.test/b", "https://site.test/c")
        ),
        "site.test/a": _html(),
        "site.test/b": _html(),
        "site.test/c": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    assert "site.test/sitemap.xml" in fetcher.calls  # the empty root did not abort discovery
    assert result.discovery == "sitemap"
    assert result.kept >= 3
    kept = {p.url for p in result.pages}
    assert {"https://site.test/a", "https://site.test/b", "https://site.test/c"} <= kept
    assert "https://site.test/" in kept  # the shell root stays as the home anchor
    assert outcome_of(result, None) is None  # real pages kept, so not no_html


async def test_empty_shell_root_alone_is_no_html():
    # The counterpart with no sitemap and no links: the shell root is the only
    # page, so it is dropped and the run reports no_html rather than shipping a
    # file that is only an empty home entry.
    shell = httpx.Response(
        200,
        text='<html><head></head><body><div id="app"></div></body></html>',
        headers={"content-type": "text/html"},
    )
    routes = {
        "site.test/": shell,
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
    }
    result = await run(routes)
    assert result.kept == 0
    assert outcome_of(result, None) == ("no_html", None)


async def test_sitemap_index_ranks_recent_child_ahead_of_the_cap():
    # 22 child sitemaps, only 20 fetched. A child with a recent lastmod sits last
    # in source order, past the cut, but recency ranking pulls it into the swept
    # set, so its pages appear and the omission is recorded.
    child_lines = [f"<sitemap><loc>https://site.test/sm-{i:02d}.xml</loc></sitemap>" for i in range(21)]
    # The recent child is last in source order but newest by lastmod.
    child_lines.append(
        "<sitemap><loc>https://site.test/sm-21.xml</loc><lastmod>2026-06-01</lastmod></sitemap>"
    )
    index = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{''.join(child_lines)}</sitemapindex>"
    )
    routes: dict[str, _Route] = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=index),
    }
    for i in range(21):
        routes[f"site.test/sm-{i:02d}.xml"] = httpx.Response(200, text=sitemap(f"https://site.test/p-{i:02d}"))
        routes[f"site.test/p-{i:02d}"] = _html()
    routes["site.test/sm-21.xml"] = httpx.Response(200, text=sitemap("https://site.test/p-recent"))
    routes["site.test/p-recent"] = _html()
    limits = CrawlLimits(politeness_delay=0, page_cap=30, attempt_cap=200)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    kept = {p.url for p in result.pages}
    assert "https://site.test/p-recent" in kept  # recent child swept despite source order
    assert "site.test/sm-21.xml" in fetcher.calls  # the recent child was fetched
    assert sum(1 for c in fetcher.calls if c.startswith("site.test/sm-")) == 20  # child cap
    assert any("22 children" in detail for _, detail in result.diagnostics)


async def test_thin_sitemap_recovers_by_expanding_links():
    # A sitemap of one section root keeps only a few pages and never follows
    # links. With budget left the crawl expands the links of what it kept, and it
    # has to keep following: /a links to /b, /b links to /c. Recovery only seeds
    # /b directly, so /c comes in only if /b's own links feed back the way BFS
    # would. That makes /c the pin for transitive expansion, not a single hop.
    routes = {
        "site.test/": _html(),
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/a")),
        "site.test/a": _html(links='<a href="/b">b</a>'),
        "site.test/b": _html(links='<a href="/c">c</a>'),
        "site.test/c": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20)
    fetcher = routed_fetcher(routes, limits)
    result = await crawl("https://site.test/", limits, fetcher=fetcher)
    await fetcher.aclose()
    kept = {p.url for p in result.pages}
    assert result.discovery == "sitemap"  # still sitemap seeded, truthfully
    assert "https://site.test/b" in kept
    assert "https://site.test/c" in kept  # only reached by following /b's own links
    assert any("expanded links to recover" in detail for _, detail in result.diagnostics)


# --- progress reporting seam ---

async def test_on_progress_emits_crawling_snapshots_per_page():
    # The callback fires once as the crawl opens and again on every fetched page,
    # so a reader can watch the count climb. Snapshots stay in the crawling phase
    # here, described stays zero, and the fetched count never goes backwards.
    seen: list[ProgressSnapshot] = []

    async def record(snapshot):
        seen.append(snapshot)

    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/a">a</a><a href="/b">b</a>'),
        "site.test/a": _html(),
        "site.test/b": _html(),
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=10)
    fetcher = routed_fetcher(routes, limits)
    await crawl("https://site.test/", limits, fetcher=fetcher, on_progress=record)
    await fetcher.aclose()

    assert seen
    assert all(s.phase == "crawling" for s in seen)
    assert all(s.described == 0 for s in seen)  # no describing phase emitted yet
    # The opening snapshot fires before any fetch, so both counts start at zero.
    assert seen[0].fetched == 0
    assert seen[0].discovered == 0
    # fetched is non decreasing and reaches the three pages kept.
    assert [s.fetched for s in seen] == sorted(s.fetched for s in seen)
    assert seen[-1].fetched == 3
    # discovered counts the links admitted to the frontier after the scope
    # filter, so the root's two in scope links land and the root itself does not.
    assert seen[-1].discovered == 2


async def test_crawl_without_on_progress_returns_a_normal_result():
    # The seam is optional. With no callback the crawl behaves exactly as before,
    # which is what the CLI and the offline path rely on.
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _html(links='<a href="/a">a</a>'),
        "site.test/a": _html(),
    }
    result = await run(routes)
    assert isinstance(result, CrawlResult)
    assert {p.url for p in result.pages} == {"https://site.test/", "https://site.test/a"}
