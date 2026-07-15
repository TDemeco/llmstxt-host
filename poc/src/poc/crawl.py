"""Minimal discovery and fetch. Robots is checked before any page fetch,
sitemap first (one level of sitemapindex), BFS as a fallback, with a hard cap.

Deliberately unhardened otherwise for this poc: no SSRF checks, naive politeness. The
production fetcher replaces this module.
"""
import asyncio
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

import httpx
from protego import Protego
from selectolax.parser import HTMLParser

from llmstxt_core.extract import PageExtract, extract_page

UA = "llmstxt-poc/0.1"
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


@dataclass
class CrawlResult:
    pages: list[PageExtract] = field(default_factory=list)
    discovery: str = "bfs"
    robots_denied: bool = False
    discovered: int = 0
    fetched: int = 0
    errors: list[str] = field(default_factory=list)
    root_error: bool = False


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _norm_host(u: str) -> str:
    """Normalize a host (lowercase, with the scheme's default port dropped so
    example.com and example.com:443 read as the same origin)."""
    p = urlparse(u)
    host = (p.hostname or "").lower()
    if p.port is not None and p.port != _DEFAULT_PORTS.get(p.scheme):
        return f"{host}:{p.port}"
    return host


def _same_host(root: str, url: str) -> bool:
    return _norm_host(url) == _norm_host(root)


def _origin(u: str) -> str:
    p = urlparse(u)
    return f"{p.scheme}://{p.netloc}"


async def _load_robots(http: httpx.AsyncClient, origin: str) -> Protego:
    try:
        r = await http.get(urljoin(origin, "/robots.txt"))
        return Protego.parse(r.text if r.status_code == 200 else "")
    except httpx.HTTPError:
        return Protego.parse("")


async def _sitemap_urls(http: httpx.AsyncClient, sm_url: str, cap: int,
                        depth: int = 0) -> list[str]:
    try:
        r = await http.get(sm_url)
        if r.status_code != 200:
            return []
        tree = ElementTree.fromstring(r.text)
    except (httpx.HTTPError, ElementTree.ParseError):
        return []
    if tree.tag == f"{NS}sitemapindex" and depth == 0:
        urls: list[str] = []
        children = [n.text.strip() for n in tree.iter(f"{NS}loc") if n.text]
        # Walk child sitemaps until we have cap URLs in hand, with a hard child
        # ceiling so a huge index cannot fan out without bound.
        for child in children[:20]:
            urls += await _sitemap_urls(http, child, cap, depth=1)
            if len(urls) >= cap:
                break
        return urls
    return [n.text.strip() for n in tree.iter(f"{NS}loc") if n.text]


async def discover_and_fetch(root_url: str, cap: int = 20) -> CrawlResult:
    result = CrawlResult()
    if "://" not in root_url:
        root_url = "https://" + root_url
    async with httpx.AsyncClient(
        headers={"User-Agent": UA}, follow_redirects=True, timeout=15
    ) as http:
        origin = _origin(root_url)
        robots = await _load_robots(http, origin)
        if not robots.can_fetch(root_url, UA):
            result.robots_denied = True
            return result
        try:
            r0 = await http.get(root_url)
        except httpx.HTTPError as exc:
            # The site root itself is unreachable, so there is nothing to crawl.
            result.errors.append(f"{root_url}: {exc}")
            result.root_error = True
            return result
        root = str(r0.url)
        if not _same_host(root, root_url):
            # The redirect crossed origins, so the new origin's rules govern.
            robots = await _load_robots(http, _origin(root))
            if not robots.can_fetch(root, UA):
                result.robots_denied = True
                return result

        candidates: list[str] = []
        # Resolve relative Sitemap directives against the root, then fall back to
        # /sitemap.xml whenever the declared directives yield no same-host URLs.
        fallback = urljoin(root, "/sitemap.xml")
        tried: set[str] = set()
        for sm_url in [urljoin(root, s) for s in robots.sitemaps] + [fallback]:
            if sm_url in tried:
                continue
            tried.add(sm_url)
            same = [u for u in await _sitemap_urls(http, sm_url, cap) if _same_host(root, u)]
            if same:
                candidates = same
                result.discovery = "sitemap"
                break

        seen: set[str] = set()
        final_seen: set[str] = set()
        frontier = candidates if candidates else [root]
        queued: set[str] = set(frontier)
        while frontier and len(result.pages) < cap:
            url = frontier.pop(0)
            if url in seen or not robots.can_fetch(url, UA):
                continue
            seen.add(url)
            try:
                r = await http.get(url)
                result.fetched += 1
                final = str(r.url)
                if not _same_host(root, final):
                    # Redirected off-host, so it stays out of the inventory.
                    # Per-hop robots enforcement is out of scope here, see the
                    # module note above.
                    continue
                if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
                    continue
                if final in final_seen:
                    # A different frontier URL already resolved here (trailing
                    # slash, http to https). Storing it twice would collide on
                    # the pages and description_cache keys downstream.
                    continue
                final_seen.add(final)
                page = extract_page(final, r.text)
                result.pages.append(page)
                if result.discovery == "bfs":
                    tree = HTMLParser(r.text)
                    for a in tree.css("a[href]"):
                        link = urljoin(final, a.attributes["href"] or "").split("#")[0]
                        if _same_host(root, link) and link not in queued:
                            queued.add(link)
                            frontier.append(link)
            except httpx.HTTPError as exc:
                result.errors.append(f"{url}: {exc}")
            await asyncio.sleep(0.3)
        result.discovered = len(candidates) if candidates else len(queued)
    return result
