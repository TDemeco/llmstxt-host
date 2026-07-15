import httpx
import respx

from conftest import FIXTURES
from poc.crawl import discover_and_fetch

HTML = "<html><head><title>T</title></head><body><p>hello world content here</p></body></html>"


def _page(url: str):
    respx.get(url).mock(
        return_value=httpx.Response(200, text=HTML, headers={"content-type": "text/html"})
    )


@respx.mock
async def test_sitemap_first():
    _page("https://site.test/")
    respx.get("https://site.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://site.test/sitemap.xml").mock(
        return_value=httpx.Response(200, text=(FIXTURES / "sitemap.xml").read_text())
    )
    _page("https://site.test/a")
    _page("https://site.test/b")
    result = await discover_and_fetch("https://site.test/", cap=20)
    assert result.discovery == "sitemap"
    assert len(result.pages) == 2
    assert result.discovered == 2


@respx.mock
async def test_redirect_collapse_by_final_url():
    # Two sitemap entries, "/page" and "/page/", both land on "/page/" after a
    # redirect. Deduping on the requested URL misses this and stores the page
    # twice, which later collides on the pages and description_cache keys.
    _page("https://site.test/")
    respx.get("https://site.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://site.test/sitemap.xml").mock(return_value=httpx.Response(200, text=(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://site.test/page</loc></url>"
        "<url><loc>https://site.test/page/</loc></url>"
        "</urlset>"
    )))
    respx.get("https://site.test/page").mock(return_value=httpx.Response(
        301, headers={"location": "https://site.test/page/"}))
    _page("https://site.test/page/")
    result = await discover_and_fetch("https://site.test/", cap=20)
    assert [p.url for p in result.pages] == ["https://site.test/page/"]


@respx.mock
async def test_robots_denied_before_any_page_fetch():
    respx.get("https://site.test/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /")
    )
    root = respx.get("https://site.test/")
    result = await discover_and_fetch("https://site.test/", cap=20)
    assert result.robots_denied
    assert not root.called  # the point: no page fetch happens on a denied site


def _sitemap(*locs: str) -> str:
    body = "".join(f"<url><loc>{u}</loc></url>" for u in locs)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{body}</urlset>"
    )


@respx.mock
async def test_disallowed_sitemap_url_never_fetched():
    # robots blocks /private but not /a. The URL sits in the sitemap, so this
    # exercises the per-URL robots gate inside the crawl loop, not the root gate.
    respx.get("https://site.test/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private")
    )
    respx.get("https://site.test/sitemap.xml").mock(return_value=httpx.Response(
        200, text=_sitemap("https://site.test/a", "https://site.test/private")))
    _page("https://site.test/")
    _page("https://site.test/a")
    private = respx.get("https://site.test/private")
    result = await discover_and_fetch("https://site.test/", cap=20)
    assert [p.url for p in result.pages] == ["https://site.test/a"]
    assert not private.called


BFS_HTML = (
    "<html><head><title>T</title></head><body>"
    '<a href="/a">a</a><a href="/b">b</a><a href="/c">c</a>'
    '<a href="/d">d</a><a href="/e">e</a>'
    "<p>hello world content here</p></body></html>"
)


@respx.mock
async def test_bfs_stops_at_cap():
    respx.get("https://site.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://site.test/sitemap.xml").mock(return_value=httpx.Response(404))
    for path in ("", "a", "b", "c", "d", "e"):
        respx.get(f"https://site.test/{path}").mock(return_value=httpx.Response(
            200, text=BFS_HTML, headers={"content-type": "text/html"}))
    result = await discover_and_fetch("https://site.test/", cap=3)
    assert result.discovery == "bfs"
    assert len(result.pages) == 3


@respx.mock
async def test_fetch_error_counted_without_killing_crawl():
    respx.get("https://site.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://site.test/sitemap.xml").mock(return_value=httpx.Response(
        200, text=_sitemap("https://site.test/a", "https://site.test/bad")))
    _page("https://site.test/")
    _page("https://site.test/a")
    respx.get("https://site.test/bad").mock(side_effect=httpx.ConnectError("boom"))
    result = await discover_and_fetch("https://site.test/", cap=20)
    assert [p.url for p in result.pages] == ["https://site.test/a"]
    assert result.fetched == 1  # the failed GET never reaches the counter
    assert any("bad" in e for e in result.errors)
    assert not result.root_error  # a per-URL error is not a dead root


@respx.mock
async def test_unreachable_root_flagged():
    respx.get("https://site.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://site.test/").mock(side_effect=httpx.ConnectError("down"))
    result = await discover_and_fetch("https://site.test/", cap=20)
    assert result.root_error
    assert not result.pages
