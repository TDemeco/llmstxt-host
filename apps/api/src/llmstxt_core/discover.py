"""Crawl discovery: robots, sitemaps, a deterministic priority frontier,
and a BFS fallback. Owns the crawl loop that drives the fetcher.

The frontier order matters: under a binding page cap, two crawls of an
unchanged site must return the same pages, or monitoring mints phantom
versions from ordering noise alone. Every ordering key is deterministic and
ties break on the normalized URL.
"""
import asyncio
import heapq
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import SplitResult, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

import tldextract
from protego import Protego

from llmstxt_core.classify import frontier_prior, hard_drop_reason, url_locale
from llmstxt_core.extract import (
    PageExtract,
    TaggedLink,
    extract_links,
    extract_page,
)
from llmstxt_core.fetch import (
    USER_AGENT,
    CrawlLimits,
    FetchedResponse,
    FetchFailure,
    Fetcher,
    bounded_inflate,
)
from llmstxt_core.progress import OnProgress, ProgressSnapshot

# Why a robots fetch forced a whole site disallow, when it was our policy and
# not the site's own rules. Threaded out so diagnostics can tell an unreachable
# robots apart from a real Disallow: /.
RobotsDenyReason = Literal["robots_server_error", "robots_unreachable"]

_SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
_DEFAULT_PORTS = {"http": 80, "https": 443}
_GZIP_MAGIC = b"\x1f\x8b"
# How many candidates sharing a first path segment one round of the crawl loop
# dequeues before the rest defer to a later round. It bounds any single prefix
# per round so it cannot starve the others, not the total ever crawled from it.
PREFIX_DEQUEUE_CAP = 20
_SIBLING_PROBE_BUDGET = 3
_SITEMAP_CHILD_CAP = 20
_DECLARED_SITEMAP_CAP = 10
# A sitemap of section roots can seed only a handful of pages, since sitemap
# mode never follows links. Under this many kept pages the crawl expands links
# from what it already fetched, the way BFS would, so a thin sitemap still
# yields a usable file.
_SITEMAP_LINK_RECOVERY_FLOOR = 5

# The cap for each prefix bounds how many URLs get dequeued, not how many get
# enqueued, so one page linking tens of thousands of URLs could still pile its
# whole link list onto the heap. Bound the frontier at a generous multiple of
# the page cap: far more than a real crawl ever needs, small enough that no
# single page can grow the heap without limit.
_FRONTIER_MIN = 2000
_FRONTIER_PER_PAGE = 50

# Sitemaps are the primary URL source, and each fetch passes this cap in place
# of the page body cap so a large sitemap is never truncated mid-XML with every
# URL past the cut silently dropped. A maximally conformant sitemap holds the
# protocol's 50k URL limit in one file, roughly 6 MB of XML, so 10 MB keeps
# essentially every real sitemap whole. The bound also caps the parse memory:
# ElementTree builds a DOM a few times the input size, so the worst case across
# a crawl is this cap times the concurrency. A rarer sitemap past the cap gets
# truncated, and since truncated XML does not parse it is dropped and discovery
# falls back to BFS. This trades streaming the parse for a simpler read, revisit
# if very large sitemaps start mattering.
# The same bound also caps a gzipped sitemap's decoded size, so a hostile
# sitemap.xml.gz cannot inflate past it.
_SITEMAP_BODY_CAP = 10 * 1024 * 1024


def _netloc(parts: SplitResult) -> str:
    # Lowercase the host, restore the IPv6 brackets urlsplit strips (without them
    # the rebuilt netloc turns invalid and the colons read as a host and port
    # split), and append a non-default port. Shared by URL normalization and the
    # robots origin key so the two never drift on how they spell an authority.
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme):
        host = f"{host}:{port}"
    return host


def _normalize(url: str) -> str:
    parts = urlsplit(url)
    host = _netloc(parts)
    path = parts.path or "/"
    # Drop tracking params, keep the rest in stable order.
    query = "&".join(
        q for q in parts.query.split("&") if q and not q.split("=")[0].lower().startswith(("utm_", "fbclid", "gclid"))
    )
    return urlunsplit((parts.scheme, host, path, query, ""))


def _safe_normalize(url: str) -> str | None:
    # A candidate URL with a bad port (site.test:bad) makes urlsplit raise when
    # the port is read. Skip it rather than let one malformed entry end the crawl.
    try:
        return _normalize(url)
    except ValueError:
        return None


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _origin(url: str) -> str:
    # Key the robots cache by the logical origin, not the raw netloc. A redirect
    # Location that spells out the default port (site.test:443) names the same
    # origin as site.test, so dropping the default port keeps both from minting
    # separate robots fetches.
    parts = urlsplit(url)
    return f"{parts.scheme}://{_netloc(parts)}"


def _path_depth(url: str) -> int:
    return len([seg for seg in urlsplit(url).path.split("/") if seg])


def _first_segment(url: str) -> str:
    segments = [seg for seg in urlsplit(url).path.split("/") if seg]
    return segments[0] if segments else ""


# .test is an IANA reserved TLD that offline fixtures use, registered here as a
# suffix so sibling pairing works without a network fetch. Being reserved, it
# can never shadow a real public suffix.
_TLD = tldextract.TLDExtract(suffix_list_urls=(), extra_suffixes=("test",))


def sibling_host(host: str) -> str | None:
    # Scope stretches to one sibling: a registrable apex and its www form,
    # paired by adding or dropping a leading www. The Public Suffix List splits
    # the apex from its suffix, so a suffix spanning several labels like
    # site.co.uk still pairs with www.site.co.uk. A host carrying any other
    # subdomain such as docs.site.test, or no suffix at all (an IP literal or a
    # bare name), gets no sibling. The reserved .test TLD is registered as a
    # suffix so the offline suite keeps pairing its fixtures.
    ext = _TLD(host)
    if not ext.suffix:
        return None
    apex = f"{ext.domain}.{ext.suffix}"
    if host == apex:
        return "www." + apex
    if host == f"www.{apex}":
        return apex
    return None


# The drift check treats a multi-tenant suffix like github.io as the line
# between owners, so user1.github.io and user2.github.io read as separate
# registrable domains. That needs the Public Suffix List private section, which
# the sibling extractor above leaves out. Still offline like the other one, no
# network fetch of the suffix list.
_PSL_TLD = tldextract.TLDExtract(
    suffix_list_urls=(), extra_suffixes=("test",), include_psl_private_domains=True
)


def _registrable_domain(host: str) -> str | None:
    ext = _PSL_TLD(host)
    if not ext.suffix or not ext.domain:
        return None
    return f"{ext.domain}.{ext.suffix}"


def same_registrable_domain(a: str, b: str) -> bool:
    # Two hosts share an owner when they draw the same registrable domain, the
    # apex the Public Suffix List sets just under its suffix. A site that later
    # moves onto app.example.com still counts as example.com, while a jump to a
    # different domain does not. A host with no registrable domain, an IP literal
    # or a bare name like localhost, has no owner to share and must match the
    # other host exactly.
    a_domain = _registrable_domain(a)
    b_domain = _registrable_domain(b)
    if a_domain is None or b_domain is None:
        return a == b
    return a_domain == b_domain


def _looks_gzip(content: bytes) -> bool:
    # A sitemap.xml.gz served as application/gzip arrives as raw gzip bytes, so
    # discovery inflates it here. Detect it by the two-byte gzip signature, not
    # the URL suffix: a .gz served with Content-Encoding: gzip is already
    # inflated by the fetcher, and re-inflating that would lose the sitemap.
    return content[:2] == _GZIP_MAGIC


def _parse_lastmod(raw: str | None) -> datetime | None:
    # Sitemap lastmod is a W3C datetime: a date, or a date and time with an
    # optional zone. Attach UTC to a naive value and normalize an aware one to
    # UTC, so a later .timestamp() never drifts with the machine timezone.
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _recency_rank(parsed: datetime | None) -> float:
    # Recent first: a real stamp sorts by negative epoch so newer wins, and
    # anything missing or unparseable sorts last.
    if parsed is None:
        return float("inf")
    return -parsed.timestamp()


def _more_recent(candidate: datetime | None, current: datetime | None) -> bool:
    if candidate is None:
        return False
    if current is None:
        return True
    return candidate > current


def _bound_entries(entries: list[tuple[str, str | None]], limit: int) -> list[tuple[str, str | None]]:
    # A sitemap index can point at many child sitemaps, so trim the running
    # pile to the shallowest, most recent `limit` entries before it grows
    # without bound. Duplicate locs collapse to their most recent lastmod.
    best: dict[str, str | None] = {}
    for loc, lastmod in entries:
        if loc not in best or _more_recent(_parse_lastmod(lastmod), _parse_lastmod(best[loc])):
            best[loc] = lastmod
    ranked = sorted(
        best.items(), key=lambda item: (_path_depth(item[0]), _recency_rank(_parse_lastmod(item[1])), item[0])
    )
    return [(loc, lastmod) for loc, lastmod in ranked[:limit]]


@dataclass
class CrawledPage:
    extract: PageExtract
    content_type: str
    etag: str | None
    last_modified: str | None
    redirect_chain: list[str]
    links: list[TaggedLink]
    # The body was cut at the fetch cap, so the extract covers only the top
    # of the page.
    truncated: bool = False

    @property
    def url(self) -> str:
        return self.extract.url

    @property
    def nav_links(self) -> list[str]:
        return [link.url for link in self.links if link.region == "nav"]

    @property
    def content_link_count(self) -> int:
        return sum(1 for link in self.links if link.region == "content")

    @property
    def outbound_count(self) -> int:
        return len(self.links)


def _unusable_page(page: CrawledPage) -> bool:
    # A 200 text/html can still carry nothing to render: no title, no text, no
    # headings, no links. That shell is no better than a page with no HTML.
    extract = page.extract
    return not (extract.title or extract.truncated_text or extract.headings or page.links)


# A page can be gone in three final ways: the site returns 404, returns 410, or
# names a different URL as its canonical and that URL took its place.
LossKind = Literal["http_404", "http_410", "canonical_replacement"]


@dataclass(frozen=True)
class PermanentLoss:
    # A linked page the site says is gone for good.
    url: str
    kind: LossKind
    # The URL actually served, when a redirect moved the request. None when the
    # requested URL was already the final one. A recheck can then match a stored
    # page by either form.
    final_url: str | None = None
    # For a canonical replacement, the live URL that took over. None otherwise.
    replacement: str | None = None


@dataclass
class CrawlResult:
    pages: list[CrawledPage]
    root_url: str
    discovery: str
    discovered: int
    attempted: int
    fetched: int
    kept: int
    non_html: list[tuple[str, str]]
    # Fetch failures and truncation, the signals that pages may be missing.
    errors: list[tuple[str, str]]
    # Policy notes on things deliberately not crawled. The crawl is still
    # complete, so these never mark a run as partial.
    diagnostics: list[tuple[str, str]]
    root_error: bool
    robots_denied: bool
    limit_hit: str | None
    # The locale the frontier filtered against: the root URL's own first
    # segment, or the dominant locale of the root's links when the root
    # carries none. Classification reads this instead of recomputing it, so
    # the frontier and curation judge locale variants identically.
    root_locale: str | None = None
    # Set only when our policy, not the site's rules, forced the robots denial,
    # so diagnostics can name an unreachable robots versus a real Disallow: /.
    robots_denied_reason: RobotsDenyReason | None = None
    # Kept pages whose bodies were cut at the fetch cap. The file still
    # renders, but these entries were generated from incomplete content.
    truncated_pages: list[str] = field(default_factory=list)
    # Candidates dropped because the frontier hit its size cap. Like reaching
    # page_cap, this only means the site outgrew the budget, so it is a plain
    # counter and never marks the run degraded.
    frontier_dropped: int = 0
    # Linked pages the site reports permanently gone: 404, 410, or replaced by
    # a canonical.
    permanent_losses: list[PermanentLoss] = field(default_factory=list)


class _Crawl:
    """Holds the mutable state for one crawl and drives the fetcher over the
    frontier. One instance per call to `crawl`."""

    def __init__(
        self,
        root_url: str,
        limits: CrawlLimits,
        fetcher: Fetcher,
        on_progress: OnProgress | None = None,
    ) -> None:
        if "://" not in root_url:
            root_url = "https://" + root_url
        self.limits = limits
        self.fetcher = fetcher
        self._on_progress = on_progress
        normalized_root = _safe_normalize(root_url)
        self.root_invalid = normalized_root is None
        self.root_input = normalized_root if normalized_root is not None else root_url
        self.root_url = self.root_input
        if self.root_invalid:
            # A root that never parsed has no host to read. run() turns
            # root_invalid into a root error before any of these matter, so
            # leave them empty rather than parse a URL that raises.
            self.primary_host = ""
            self.sibling_host: str | None = None
            self.root_locale: str | None = None
        else:
            self.primary_host = _host(self.root_input)
            self.sibling_host = sibling_host(self.primary_host)
            self.root_locale = url_locale(self.root_input)
        self.nav_urls: frozenset[str] = frozenset()
        self.pages: list[CrawledPage] = []
        self.provisional_pages: list[CrawledPage] = []
        self.frontier: list[tuple[int, int, int, str]] = []
        self.enqueued: set[str] = set()
        self.frontier_cap = max(_FRONTIER_MIN, _FRONTIER_PER_PAGE * limits.page_cap)
        self.frontier_dropped = 0
        self.final_seen: set[str] = set()
        # Canonical identities already claimed by a kept page. A second URL that
        # names the same in-scope canonical folds into the first.
        self.identities: set[str] = set()
        self.prefix_counts: dict[str, int] = {}
        self.robots: dict[str, Protego] = {}
        self.errors: list[tuple[str, str]] = []
        self.permanent_losses: list[PermanentLoss] = []
        # For each fetched page whose in-scope canonical names a different URL:
        # (requested form, canonical target), keyed by the page's final URL.
        self.canonical_declarations: dict[str, tuple[str, str]] = {}
        self.diagnostics: list[tuple[str, str]] = []
        self.non_html: list[tuple[str, str]] = []
        self.discovered = 0
        self.fetched = 0
        self.discovery = "bfs"
        # Whether a crawled page's own links feed back into the frontier. BFS
        # sets it, and a thin sitemap flips it on to recover.
        self.expand_links = False
        self.robots_denied = False
        # Reason the last robots fetch forced a policy disallow, None otherwise.
        # Copied to robots_denied_reason when the root fetch is refused.
        self.robots_block_reason: RobotsDenyReason | None = None
        self.robots_denied_reason: RobotsDenyReason | None = None
        self.root_error = False
        self.limit_hit: str | None = None
        self.sibling_probes = 0
        self.sibling_confirmed = False
        self.sibling_dropped = False

    async def _emit(self) -> None:
        # Report the current crawl counters. Does nothing without a callback, so
        # the CLI and tests are unaffected. The callback contract requires it not
        # to raise, and the worker's writer guarantees that by swallowing its own
        # write failures, so this awaits it directly rather than guarding a case
        # the one real caller cannot hit.
        if self._on_progress is None:
            return
        await self._on_progress(
            ProgressSnapshot(
                phase="crawling",
                discovered=self.discovered,
                fetched=self.fetched,
                described=0,
            )
        )

    async def run(self) -> CrawlResult:
        if self.root_invalid:
            self.root_error = True
            self.errors.append((self.root_input, "invalid root URL"))
            return self._result()
        # Move the reader to crawling with zero counters before the opening
        # robots and root fetch, so a site with slow robots or a slow root does
        # not sit at queued for seconds.
        await self._emit()
        root_outcome = await self.fetcher.fetch(self.root_input, allow_url=self._allow_robots)
        if isinstance(root_outcome, FetchFailure):
            if root_outcome.kind == "disallowed":
                self.robots_denied = True
                # If our policy (a 5xx or an unreachable robots) forced this,
                # carry the why out. A real Disallow: / leaves it None.
                self.robots_denied_reason = self.robots_block_reason
            elif root_outcome.kind in ("deadline", "attempt_cap"):
                self.limit_hit = root_outcome.kind
            else:
                self.root_error = True
                self.errors.append((self.root_input, root_outcome.detail))
            return self._result()

        final = _normalize(root_outcome.url)
        self.root_url = final
        self.primary_host = _host(final)
        self.sibling_host = sibling_host(self.primary_host)
        # A redirect can land the root under a locale prefix, so read the
        # locale off the final URL, same as the host.
        self.root_locale = url_locale(final)
        if 200 <= root_outcome.status < 300:
            self.fetched += 1
            await self._emit()
        if root_outcome.status >= 400:
            self.root_error = True
            self.errors.append((final, f"HTTP {root_outcome.status}"))
            return self._result()
        if "html" not in root_outcome.content_type.lower():
            self.non_html.append((final, root_outcome.content_type))
            return self._result()

        root_page = await self._build_page(final, root_outcome)
        self.pages.append(root_page)
        self.final_seen.add(final)
        self.enqueued.add(final)
        # The root claims its own URL as an identity, so a later page that
        # canonicalizes to the root folds into it rather than duplicating it.
        self.identities.add(final)
        self.nav_urls = frozenset(
            n for n in (_safe_normalize(link.url) for link in root_page.links if link.region == "nav") if n is not None
        )
        if self.root_locale is None:
            # A site can keep its root at the bare domain while every page
            # lives under /en/. Refusing /en/ as a foreign locale would then
            # starve the crawl at one page, so a root with no locale of its
            # own adopts the one its links clearly point at.
            self.root_locale = self._dominant_locale(root_page.links)

        robots = await self._robots_for(_origin(final))
        candidates = await self._gather_sitemap(robots, final)
        if candidates:
            self.discovery = "sitemap"
            for url in candidates:
                self._enqueue(url)
        elif self.limit_hit is None:
            # No usable sitemap and budget left, so fall back to the root's links.
            self.expand_links = True
            for link in root_page.links:
                self._enqueue(link.url)

        await self._loop()
        if (
            self.discovery == "sitemap"
            and len(self.pages) < _SITEMAP_LINK_RECOVERY_FLOOR
            and self.limit_hit is None
        ):
            # Budget is still left but the seed set turned out too thin, so walk
            # the kept pages' own links the way BFS would.
            self.expand_links = True
            self.diagnostics.append((self.root_url, "sitemap yielded few pages, expanded links to recover"))
            for page in list(self.pages):
                for link in page.links:
                    self._enqueue(link.url)
            await self._loop()
        if _unusable_page(root_page) and len(self.pages) == 1:
            # The root extract was empty and discovery turned up nothing else, so
            # there is no real page to render. Drop the shell root so the run
            # reports no_html instead of shipping a file that is only an empty
            # home entry.
            self.pages = []
        return self._result()

    async def _allow_robots(self, url: str) -> bool:
        robots = await self._robots_for(_origin(url))
        can_fetch: bool = robots.can_fetch(url, USER_AGENT)
        return can_fetch

    async def _allow_scoped(self, url: str) -> bool:
        # Scope gate before robots: never fetch a foreign host's robots or
        # follow a redirect off the submitted site. The apex and its www sibling
        # stay in scope, everything else is refused here.
        if not self._in_scope(url):
            return False
        return await self._allow_robots(url)

    async def _robots_for(self, origin: str) -> Protego:
        cached = self.robots.get(origin)
        if cached is not None:
            return cached
        # No allow_url veto: a robots.txt redirect may cross authorities and
        # RFC 9309 sanctions following at least five of them. Every hop still
        # clears the SSRF address checks inside the fetcher.
        outcome = await self.fetcher.fetch(urljoin(origin, "/robots.txt"), politeness=False, max_hops=5)
        # None unless this robots forced a policy disallow. Read right after the
        # root fetch, where robots_denied is the only place it is set.
        reason: RobotsDenyReason | None = None
        if isinstance(outcome, FetchedResponse) and 200 <= outcome.status < 300:
            # Any 2xx is a successful download, so parse the body, per RFC 9309
            # 2.3.1.1. A 204 with no body just parses to no rules.
            parsed = Protego.parse(outcome.text)
            # Honor a Crawl-delay this host declares for us, so later fetches to
            # it wait the interval robots asked for.
            self.fetcher.note_crawl_delay(_host(origin), parsed.crawl_delay(USER_AGENT))
        elif isinstance(outcome, FetchedResponse) and 500 <= outcome.status < 600:
            # A 5xx is unreachable (RFC 9309 2.3.1.4): disallow the whole site
            # rather than crawl it blind.
            parsed = Protego.parse("User-agent: *\nDisallow: /")
            reason = "robots_server_error"
        elif isinstance(outcome, FetchedResponse):
            # Anything else with a response body, a 4xx unavailable (2.3.1.3) or
            # a 3xx that outlived redirect handling, imposes no restrictions.
            parsed = Protego.parse("")
        elif isinstance(outcome, FetchFailure) and outcome.kind == "transport":
            # DNS, connect, TLS or a read error: the server never answered, so
            # it is unreachable and the whole site is disallowed (2.3.1.4).
            parsed = Protego.parse("User-agent: *\nDisallow: /")
            reason = "robots_unreachable"
        else:
            # Everything else is permissive: our own budget endings (deadline,
            # attempt_cap), redirect exhaustion (2.3.1.2 unavailable), a robots
            # served with an encoding we refuse, an address our own checks
            # refuse to touch (page fetches to it get refused the same way),
            # and a compressed robots blowing the size cap. A responding but
            # awkward server is not unreachable, so it earns no restrictions.
            parsed = Protego.parse("")
        self.robots_block_reason = reason
        self.robots[origin] = parsed
        return parsed

    async def _gather_sitemap(self, robots: Protego, root_final: str) -> list[str]:
        declared = [urljoin(root_final, str(s)) for s in robots.sitemaps]
        if len(declared) > _DECLARED_SITEMAP_CAP:
            # A hostile robots.txt can list thousands of Sitemap lines and drain
            # the whole attempt budget before any BFS runs. Try only the first
            # few and note that the rest were left alone. This is a policy note,
            # not a fetch failure, so it never marks the run partial.
            self.diagnostics.append(
                (root_final, f"robots declared {len(declared)} sitemaps, only first {_DECLARED_SITEMAP_CAP} tried")
            )
            declared = declared[:_DECLARED_SITEMAP_CAP]
        candidates = declared + [urljoin(root_final, "/sitemap.xml")]
        tried: set[str] = set()
        for sitemap_url in candidates:
            if sitemap_url in tried:
                continue
            tried.add(sitemap_url)
            if not self._in_scope(sitemap_url):
                # A robots.txt on the submitted host can declare a Sitemap on
                # any host. Fetching one off the submitted site leaks our
                # address to an arbitrary host and reaches past the crawl's
                # scope. The sitemaps protocol only honors a cross-host sitemap
                # under cross-submission verification, which we do not do, so
                # drop it and record the skip.
                self.diagnostics.append((sitemap_url, "out of scope sitemap skipped"))
                continue
            entries = await self._read_sitemap(sitemap_url, depth=0)
            if self.limit_hit is not None:
                # A sitemap fetch drained the shared budget, so stop discovery.
                return []
            selected = self._select_candidates(entries)
            # A sitemap that yields only the root (or nothing) is no better than
            # no sitemap, so keep looking and let BFS take over if none help.
            if any(url != root_final for url in selected):
                return selected
        return []

    async def _read_sitemap(self, sitemap_url: str, depth: int) -> list[tuple[str, str | None]]:
        # Scope gate the sitemap fetch, same as a page. This stops a sitemap
        # redirect from following a 301 off the submitted site, and an index's
        # child loc from pulling a sitemap on another host into our request.
        outcome = await self.fetcher.fetch(sitemap_url, allow_url=self._allow_scoped, body_cap=_SITEMAP_BODY_CAP)
        if isinstance(outcome, FetchFailure):
            if outcome.kind in ("deadline", "attempt_cap"):
                # Sitemap work hit the shared deadline or attempt cap. Surface it
                # as the terminal limit so the crawl reports a partial run rather
                # than a clean success, and stop reading sitemaps.
                self.limit_hit = outcome.kind
                return []
            if depth > 0:
                # A child sitemap that fails records its error and the sweep
                # rolls on. A failed top-level sitemap is not an error on its
                # own, discovery just falls back to the next candidate.
                self.errors.append((sitemap_url, f"sitemap unavailable: {outcome.detail}"))
            return []
        if outcome.status != 200:
            if depth > 0:
                self.errors.append((sitemap_url, f"sitemap unavailable: HTTP {outcome.status}"))
            return []
        content = outcome.content
        if _looks_gzip(content):
            # Inflate through the same bounded decoder the fetcher uses. A
            # gzipped sitemap can inflate roughly a thousandfold, so decoding it
            # unbounded would let a small .gz balloon into tens of gigabytes.
            try:
                decoded = bounded_inflate(content, _SITEMAP_BODY_CAP)
            except zlib.error as exc:
                if depth > 0:
                    self.errors.append((sitemap_url, f"gzip error: {exc}"))
                return []
            if decoded is None:
                if depth > 0:
                    self.errors.append((sitemap_url, f"gzip over {_SITEMAP_BODY_CAP} bytes"))
                return []
            content = decoded
        try:
            tree = ElementTree.fromstring(content)
        except ElementTree.ParseError as exc:
            if depth > 0:
                self.errors.append((sitemap_url, f"sitemap parse error: {exc}"))
            return []
        if tree.tag == f"{_SITEMAP_NS}sitemapindex" and depth == 0:
            child_entries = _loc_lastmod_entries(tree, "sitemap")
            # Rank children by depth then recency before the cap, so a recently
            # changed child sitting past the source order cut is still swept.
            ranked = _bound_entries(child_entries, _SITEMAP_CHILD_CAP)
            distinct = len({loc for loc, _ in child_entries})
            if distinct > _SITEMAP_CHILD_CAP:
                self.diagnostics.append(
                    (sitemap_url, f"sitemap index listed {distinct} children, only {_SITEMAP_CHILD_CAP} fetched")
                )
            entries: list[tuple[str, str | None]] = []
            bound = 5 * self.limits.page_cap
            for child, _ in ranked:
                entries.extend(await self._read_sitemap(child, depth=1))
                if self.limit_hit is not None:
                    # A child drained the budget, so stop sweeping the rest.
                    break
                if len(entries) > bound:
                    # Keep the accumulation near the same 5x cut the selection
                    # applies, so an index of huge children cannot pile URLs in
                    # memory before the cut runs.
                    entries = _bound_entries(entries, bound)
            return entries
        return _loc_lastmod_entries(tree, "url")

    def _select_candidates(self, entries: list[tuple[str, str | None]]) -> list[str]:
        # Normalize, keep in-scope URLs that pass the hard-drop filter, collapse
        # duplicates to their most recent lastmod, and preselect by depth then
        # recency then URL up to 5x the page cap, so a giant sitemap cannot seed
        # an unbounded frontier. Lastmod steers only this bounded cut, never the
        # frontier order.
        best: dict[str, datetime | None] = {}
        for loc, lastmod in entries:
            normalized = _safe_normalize(loc)
            if normalized is None or not self._in_scope(normalized) or hard_drop_reason(normalized, self.root_locale) is not None:
                continue
            parsed = _parse_lastmod(lastmod)
            if normalized not in best or _more_recent(parsed, best[normalized]):
                best[normalized] = parsed
        scored = sorted((_path_depth(url), _recency_rank(dt), url) for url, dt in best.items())
        return [url for _, _, url in scored[: 5 * self.limits.page_cap]]

    def _in_scope(self, url: str) -> bool:
        host = _host(url)
        return host == self.primary_host or host == self.sibling_host

    def _dominant_locale(self, links: list[TaggedLink]) -> str | None:
        counts: dict[str, int] = {}
        total = 0
        for link in links:
            normalized = _safe_normalize(link.url)
            if normalized is None or not self._in_scope(normalized):
                continue
            total += 1
            locale = url_locale(normalized)
            if locale is not None:
                counts[locale] = counts.get(locale, 0) + 1
        # Adopt only when locale links are a strong majority, at least two
        # thirds of the root's in scope links. The trade-off: lower and a
        # handful of translated copies on a site whose real content sits
        # unprefixed would adopt a language the site does not live under, higher
        # and a language chooser root whose links are all locale variants would
        # still starve. A root with no in scope links has nothing to adopt.
        if total == 0 or 3 * sum(counts.values()) < 2 * total:
            return None
        # Highest count wins and a tie falls to the alphabetically first
        # code, so the choice never depends on link order.
        return min(counts, key=lambda code: (-counts[code], code))

    def _enqueue(self, url: str) -> None:
        normalized = _safe_normalize(url)
        if normalized is None or normalized in self.enqueued or not self._in_scope(normalized) or hard_drop_reason(normalized, self.root_locale) is not None:
            return
        if len(self.enqueued) >= self.frontier_cap:
            # The frontier is full. Drop this candidate and count it so one page
            # cannot inject links without bound. Priority order still governs
            # what gets processed, only the tail past the cap is lost.
            self.frontier_dropped += 1
            return
        self.enqueued.add(normalized)
        self.discovered += 1
        rank, is_nav = frontier_prior(normalized, self.nav_urls)
        heapq.heappush(self.frontier, (rank, 0 if is_nav else 1, _path_depth(normalized), normalized))

    async def _loop(self) -> None:
        # Each prefix may be dequeued up to `allowance` times per round. A
        # candidate over its prefix allowance defers to the overflow heap rather
        # than being dropped. When the main frontier drains with page budget
        # left, the allowance rises a round and the deferred candidates fold back
        # in, still in priority order. So a docs site living under one prefix
        # fills the whole page cap, while inside any one round no prefix can
        # starve the others.
        allowance = PREFIX_DEQUEUE_CAP
        overflow: list[tuple[int, int, int, str]] = []
        while len(self.pages) < self.limits.page_cap:
            if not self.frontier:
                if not overflow or self.limit_hit is not None:
                    break
                allowance += PREFIX_DEQUEUE_CAP
                self.frontier = overflow
                heapq.heapify(self.frontier)
                overflow = []
                continue
            entry = heapq.heappop(self.frontier)
            url = entry[3]
            if url in self.final_seen:
                continue
            is_sibling = _host(url) == self.sibling_host and not self.sibling_confirmed
            if is_sibling and self.sibling_dropped:
                continue
            prefix = _first_segment(url)
            if self.prefix_counts.get(prefix, 0) >= allowance:
                # This prefix spent its allowance for the round. Hold the
                # candidate for a later round rather than dropping it.
                heapq.heappush(overflow, entry)
                continue
            # Count the pop once the candidate is eligible. There is no refund
            # later, so a flooded prefix cannot buy extra slots through pages
            # that collapse or fail.
            self.prefix_counts[prefix] = self.prefix_counts.get(prefix, 0) + 1
            if is_sibling:
                await self._probe_sibling(url)
            else:
                await self._crawl_primary(url)

    async def _crawl_primary(self, url: str) -> None:
        outcome = await self._raw_fetch(url)
        if isinstance(outcome, str):
            if outcome in ("deadline", "attempt_cap"):
                self.limit_hit = outcome
                self.frontier.clear()
            return
        if outcome is None:
            return
        page = await self._keep(outcome, requested=url, record_losses=True)
        if page is None:
            return
        self.pages.append(page)
        if self.expand_links:
            # Every kept page feeds its own links back, so recovery follows links
            # transitively instead of stopping one hop from the seeds.
            for link in page.links:
                self._enqueue(link.url)

    async def _probe_sibling(self, url: str) -> None:
        outcome = await self._raw_fetch(url)
        if isinstance(outcome, str):
            if outcome in ("deadline", "attempt_cap"):
                self.limit_hit = outcome
                self.frontier.clear()
            # A probe denied by robots made no page request, so it costs no probe
            # budget: return before counting it.
            return
        self.sibling_probes += 1
        confirmed = False
        page: CrawledPage | None = None
        if outcome is not None:
            final = _normalize(outcome.url)
            # A redirect that lands back on the primary host proves the sibling
            # is the same site.
            confirmed = _host(final) == self.primary_host
            # A sibling probe never records losses: its URLs are never in a
            # published manifest, and a host that may be dropped a moment later
            # must not pollute the evidence.
            page = await self._keep(outcome, requested=url, record_losses=False)
            if not confirmed and page is not None:
                canonical = self._canonical_of(page, final)
                confirmed = canonical is not None and _host(canonical) == self.primary_host
        if confirmed:
            self.sibling_confirmed = True
            self._commit_confirmed(page)
        else:
            if page is not None:
                self.provisional_pages.append(page)
            if self.sibling_probes >= _SIBLING_PROBE_BUDGET:
                self._give_up_siblings()

    def _commit_confirmed(self, page: CrawledPage | None) -> None:
        # Fold the confirmed sibling in through one commit that respects the cap, in frontier
        # order: the provisionals held earlier first, then the page that
        # confirmed the pair. Never append past the cap, or a crawl could keep
        # page_cap + 1 pages.
        pending = list(self.provisional_pages)
        self.provisional_pages = []
        if page is not None:
            pending.append(page)
        for candidate in pending:
            if len(self.pages) >= self.limits.page_cap:
                break
            self.pages.append(candidate)

    def _give_up_siblings(self) -> None:
        # The probe budget ran out with no confirmation, so the sibling is a
        # different site. Drop everything held for it and record one line.
        self.sibling_dropped = True
        self.provisional_pages = []
        assert self.sibling_host is not None  # only reached after probing a sibling
        self.diagnostics.append((self.sibling_host, "sibling equivalence unconfirmed, dropped"))

    async def _raw_fetch(self, url: str) -> FetchedResponse | str | None:
        outcome = await self.fetcher.fetch(url, allow_url=self._allow_scoped)
        if isinstance(outcome, FetchFailure):
            if outcome.kind in ("deadline", "attempt_cap"):
                return outcome.kind
            if outcome.kind == "disallowed":
                if not self._in_scope(outcome.url):
                    # In scope at enqueue time but redirected to a foreign host,
                    # so the scope gate refused the hop. Record the drop.
                    self.errors.append((outcome.url, "redirected out of scope"))
                # Robots or scope gated this URL, which is expected, not a failure.
                return "disallowed"
            self.errors.append((url, outcome.detail))
            return None
        if 200 <= outcome.status < 300:
            self.fetched += 1
            await self._emit()
        return outcome

    async def _keep(self, response: FetchedResponse, requested: str, record_losses: bool) -> CrawledPage | None:
        final = _normalize(response.url)
        if response.status in (404, 410) and record_losses:
            # A page the site says is gone for good. A final fact, not a fetch
            # failure, so it never marks the crawl partial.
            kind: LossKind = "http_404" if response.status == 404 else "http_410"
            self.permanent_losses.append(PermanentLoss(
                url=requested,
                kind=kind,
                final_url=final if final != requested else None,
            ))
            return None
        if response.status >= 400:
            self.errors.append((final, f"HTTP {response.status}"))
            return None
        if "html" not in response.content_type.lower():
            self.non_html.append((final, response.content_type))
            return None
        if not self._in_scope(final):
            # Backstop for a redirect that slips the scope gate: never keep a
            # page off the submitted site, and never expand its links.
            self.errors.append((final, "redirected out of scope"))
            return None
        if final in self.final_seen:
            return None
        page = await self._build_page(final, response)
        canonical = self._canonical_of(page, final)
        in_scope_canonical = canonical if canonical is not None and self._in_scope(canonical) else None
        if record_losses and in_scope_canonical is not None and in_scope_canonical != final:
            # This page names another in-scope URL as its canonical. Whether that
            # becomes a replacement is decided at crawl end, when the kept set is
            # known. Recorded before any early return that drops this page, since
            # the pages dropped here are exactly the ones that matter.
            self.canonical_declarations.setdefault(final, (requested, in_scope_canonical))
        if _unusable_page(page):
            # Empty extract, nothing to render. Drop it and keep crawling.
            return None
        identity = in_scope_canonical or final
        if identity in self.identities:
            # Same content already kept under another URL, whether or not that
            # canonical target was itself fetched.
            return None
        self.final_seen.add(final)
        self.identities.add(identity)
        return page

    async def _build_page(self, url: str, response: FetchedResponse) -> CrawledPage:
        # Both extractors parse the whole page, pure CPU work that would block
        # the event loop. Under several crawls sharing one worker loop that
        # parse could stall the heartbeat long enough to trip the stalled job
        # sweep, so hand both parses to a thread and let the loop keep serving
        # the other crawls. truncate_chars is passed through so the crawl limit
        # governs the stored extract rather than the extractor's own default.
        extract = await asyncio.to_thread(
            extract_page, url, response.text, self.limits.truncate_chars
        )
        links = await asyncio.to_thread(extract_links, url, response.text)
        return CrawledPage(
            extract=extract,
            content_type=response.content_type,
            etag=response.etag,
            last_modified=response.last_modified,
            redirect_chain=response.redirect_chain,
            links=links,
            truncated=response.truncated,
        )

    def _canonical_of(self, page: CrawledPage, base: str) -> str | None:
        raw = page.extract.canonical
        if not raw:
            return None
        return _safe_normalize(urljoin(base, raw))

    def _result(self) -> CrawlResult:
        if self.limit_hit is None and len(self.pages) >= self.limits.page_cap:
            self.limit_hit = "page_cap"
        kept_urls = {page.extract.url for page in self.pages}
        for declared_final, (requested, target) in sorted(self.canonical_declarations.items()):
            # A confirmed replacement: the page that declared this canonical
            # dropped out of the kept set, and the target it named is live in it.
            # A page still served under its own URL was not replaced, and an
            # unfetched target is not confirmed live, so both conditions matter.
            if declared_final not in kept_urls and target in kept_urls:
                self.permanent_losses.append(PermanentLoss(
                    url=requested,
                    kind="canonical_replacement",
                    final_url=declared_final if declared_final != requested else None,
                    replacement=target,
                ))
        return CrawlResult(
            pages=self.pages,
            root_url=self.root_url,
            discovery=self.discovery,
            discovered=self.discovered,
            attempted=self.fetcher.attempts,
            fetched=self.fetched,
            kept=len(self.pages),
            non_html=self.non_html,
            errors=self.errors,
            diagnostics=self.diagnostics,
            root_error=self.root_error,
            robots_denied=self.robots_denied,
            robots_denied_reason=self.robots_denied_reason,
            limit_hit=self.limit_hit,
            root_locale=self.root_locale,
            # Read off the kept pages at the end, so a provisional sibling
            # page that got dropped never counts.
            truncated_pages=[page.url for page in self.pages if page.truncated],
            frontier_dropped=self.frontier_dropped,
            permanent_losses=self.permanent_losses,
        )


def _loc_lastmod_entries(tree: ElementTree.Element, parent_tag: str) -> list[tuple[str, str | None]]:
    # Pull (loc, lastmod) pairs from a sitemap tree. A urlset holds them under
    # <url> and a sitemap index under <sitemap>, so the caller names the tag.
    entries: list[tuple[str, str | None]] = []
    for parent in tree.findall(f"{_SITEMAP_NS}{parent_tag}"):
        loc_el = parent.find(f"{_SITEMAP_NS}loc")
        if loc_el is None or not loc_el.text:
            continue
        lastmod_el = parent.find(f"{_SITEMAP_NS}lastmod")
        lastmod = lastmod_el.text.strip() if lastmod_el is not None and lastmod_el.text else None
        entries.append((loc_el.text.strip(), lastmod))
    return entries


async def crawl(
    root_url: str,
    limits: CrawlLimits,
    *,
    fetcher: Fetcher | None = None,
    on_progress: OnProgress | None = None,
) -> CrawlResult:
    """Discover and fetch a site into a `CrawlResult`. Robots first, sitemap
    if it yields in-scope URLs, BFS otherwise, all over one deterministic
    frontier under the caps in `limits`.

    One fetcher drives the whole crawl. Sitemap fetches pass a larger body cap
    scoped to that one request, so a big sitemap is never truncated, while
    sharing the deadline, attempt budget, and politeness with every other fetch.

    `on_progress`, when given, is awaited with a `ProgressSnapshot` as the crawl
    opens and on every fetched page, so a caller can watch the count climb.
    """
    owns_fetcher = fetcher is None
    if fetcher is None:
        fetcher = Fetcher(limits)
    try:
        return await _Crawl(root_url, limits, fetcher, on_progress).run()
    finally:
        if owns_fetcher:
            await fetcher.aclose()
