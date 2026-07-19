"""Shared URL rules plus the deterministic value score that curation runs on.

One table, two readers: discovery's frontier reads the bucket rules before
fetching a page, and classification reads them again after, so the ordering a
crawl uses and the bucket a page lands in can never drift apart. On top of the
rules this module scores every crawled page, drops the junk, and always keeps
something to render. No randomness anywhere: the same crawl classifies the same
way every time, which is what lets change monitoring trust its own diffs.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from llmstxt_core.discover import CrawledPage, CrawlResult

# Two kinds of worthless URL feed the shared hard drop check below. Noise pages
# (auth, search, cart, feed, print) are junk only when they ARE the page, not
# when a docs or api page is written about them, so each matches the opening
# path segment alone: /checkout drops but /docs/checkout stays. Listing pages
# (tag, category, dated archive) are structural noise wherever they sit, so each
# matches any full path segment: /tag and /blog/category/python both drop.
# Refusing all of these before scoring keeps the page cap free of junk the
# frontier already knows is worthless.
_NOISE_FIRST_SEGMENT: tuple[tuple[str, frozenset[str]], ...] = (
    ("auth or account", frozenset({"login", "signin", "signup", "register", "account"})),
    ("search results", frozenset({"search"})),
    ("cart or checkout", frozenset({"cart", "checkout", "basket"})),
    ("feed or print", frozenset({"feed", "rss", "atom", "print"})),
)
_LISTING_SEGMENT: tuple[tuple[str, frozenset[str]], ...] = (
    ("tag archive", frozenset({"tag", "tags"})),
    ("category archive", frozenset({"category", "categories"})),
    ("dated archive", frozenset({"archive", "archives"})),
)
# Pagination shows up either as a /page/<n> path segment or a page=<n> query,
# so the query form gets its own anchored match while the segment form is read
# straight off the split path. WordPress spells the query form paged=<n>, so the
# optional d covers both without reaching for cursor, offset, or date forms.
_PAGINATION_QUERY = re.compile(r"(?:^|&)paged?=\d+(?:&|$)", re.IGNORECASE)

# Translated copies of a site (kubernetes.io serves /vi/docs, /zh-cn/docs and
# dozens more) would otherwise fill the file with duplicates of pages the crawl
# already keeps, so a first path segment naming a locale other than the crawl
# root's own is refused. A segment counts as a locale when it pairs a language
# with a region (zh-cn, en_us) or when it is a bare ISO 639-1 code. Bare codes
# that read as ordinary English URL words stay crawlable: /it/ can be IT
# services and /id/ identifiers, and a rare missed locale beats a dropped
# legitimate section. Words like "on", "at" or "do" are not ISO 639-1 codes at
# all, so only the real collisions need listing.
# All 183 codes carrying an ISO 639-1 value in the Library of Congress
# registry. Withdrawn codes like bh have no 639-1 entry there, so they are
# absent here too.
_ISO_639_1 = frozenset(
    "aa ab ae af ak am an ar as av ay az ba be bg bi bm bn bo br bs ca ce ch "
    "co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy "
    "ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it "
    "iu ja jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo "
    "lt lu lv mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny "
    "oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl "
    "sm sn so sq sr ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty "
    "ug uk ur uz ve vi vo wa wo xh yi yo za zh zu".split()
)
_LOCALE_WORD_COLLISIONS = frozenset("am an as be id is it my no or so to".split())
_BARE_LOCALE_CODES = _ISO_639_1 - _LOCALE_WORD_COLLISIONS
_LANG_REGION = re.compile(r"^([a-z]{2})[-_][a-z]{2}$")


def _is_locale_code(segment: str) -> bool:
    match = _LANG_REGION.match(segment)
    if match:
        # A region suffix settles the ambiguity, so even a collision code
        # counts when paired: /it-it/ is Italian even though /it/ may not be.
        return match.group(1) in _ISO_639_1
    return segment in _BARE_LOCALE_CODES


def url_locale(url: str) -> str | None:
    """The URL's locale, read off its first path segment, or None.

    The crawl computes this once for its root and hands it to
    `hard_drop_reason`, so a site living under /en/ keeps its own /en/ pages
    while every other language drops.
    """
    segments = [seg.lower() for seg in urlsplit(url).path.split("/") if seg]
    if segments and _is_locale_code(segments[0]):
        return segments[0]
    return None

# (bucket, set of path segments, title/heading keyword set). First matching
# row wins. Segments match on path boundaries, never as substrings, so
# /docs/authentication is docs and not an auth page. The keyword set only
# breaks ties when no segment matches. misc is the default when nothing does.
BUCKET_RULES: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = (
    ("docs", frozenset({"docs", "documentation", "guide", "guides", "manual"}), frozenset({"documentation", "guide", "reference"})),
    ("api", frozenset({"api", "apis", "reference"}), frozenset({"api", "endpoint"})),
    ("blog", frozenset({"blog", "news", "posts", "articles"}), frozenset({"blog", "article"})),
    ("product", frozenset({"product", "products", "features", "solutions"}), frozenset({"product", "feature"})),
    ("pricing", frozenset({"pricing", "plans", "price"}), frozenset({"pricing", "plan"})),
    ("legal", frozenset({"legal", "privacy", "terms", "tos", "cookie", "cookies", "gdpr"}), frozenset({"privacy", "terms"})),
)

# The sections assembly renders, in order. legal is not here: legal pages route
# to the Optional section instead of a section of their own.
SECTION_BUCKETS = ("docs", "api", "blog", "product", "pricing", "misc")

# Lower rank sorts earlier in the frontier and scores higher in the value sum.
# misc is the fallback bucket, so it ranks last among real pages.
_BUCKET_RANK = {"docs": 0, "api": 1, "product": 2, "pricing": 3, "blog": 4, "legal": 5, "misc": 6}
_MAX_RANK = max(_BUCKET_RANK.values())

# Five weights behind the value score. They sum to 1.0 and every signal
# normalizes to 0..1, so the score itself lands in 0..1. Starting values, tuned
# against the fixture corpus only, so treat any change here as worth flagging,
# not a silent tweak.
_WEIGHTS = {"bucket": 0.30, "depth": 0.20, "density": 0.20, "content_share": 0.15, "presence": 0.15}

_KEEP_THRESHOLD = 0.55
_OPTIONAL_THRESHOLD = 0.35

# Thin means all three hold at once. That is what separates an SPA shell that
# is empty until its JS runs from an index page thick with links that also
# reads thin on density alone.
_THIN_DENSITY = 0.05
_THIN_MAX_OUTBOUND = 2
_THIN_MAX_TEXT_CHARS = 200

_DESCRIPTION_MIN_CHARS = 40
_BOILERPLATE_REPEAT = 3

# Curation never ships fewer pages than this while dropped pages remain to
# promote. Small sites and harsh scoring both leave a file too thin to be
# useful, so the best of the dropped pages fill the gap as optional entries.
_CURATION_MIN_PAGES = 10


@dataclass
class PageDecision:
    bucket: str
    disposition: str  # "keep", "optional", or "drop"
    score: float | None
    drop_reason: str | None
    description_ok: bool


@dataclass
class ClassifyResult:
    decisions: dict[str, PageDecision]
    boilerplate_descriptions: set[str]
    thin_pages: list[str]
    thin_density_share: float


def _disposition(score: float) -> str:
    if score >= _KEEP_THRESHOLD:
        return "keep"
    if score >= _OPTIONAL_THRESHOLD:
        return "optional"
    return "drop"


def _path_depth(url: str) -> int:
    return len([seg for seg in urlsplit(url).path.split("/") if seg])


def _segments(url: str) -> set[str]:
    return {seg.lower() for seg in urlsplit(url).path.split("/") if seg}


def _segment_bucket(url: str) -> str | None:
    segments = _segments(url)
    for bucket, seg_set, _ in BUCKET_RULES:
        if segments & seg_set:
            return bucket
    return None


def _keyword_bucket(page: CrawledPage) -> str | None:
    # Only consulted when the URL path said nothing. The title and headings are
    # the next best hint at what a page is about. Match whole words, never
    # substrings, so "api" does not fire on "Rapid" and "plan" not on
    # "explanation".
    text = " ".join([page.extract.title, *page.extract.headings]).lower()
    tokens = set(re.split(r"[^a-z0-9]+", text))
    for bucket, _, keywords in BUCKET_RULES:
        if tokens & keywords:
            return bucket
    return None


def _bucket_for_url(url: str, page: CrawledPage | None = None) -> str:
    segment = _segment_bucket(url)
    if segment is not None:
        return segment
    if page is not None:
        keyword = _keyword_bucket(page)
        if keyword is not None:
            return keyword
    return "misc"


def frontier_prior(url: str, nav_urls: frozenset[str]) -> tuple[int, bool]:
    """Priority read of the shared table before the fetch: (bucket rank, nav member).

    Lower rank sorts first. Only the URL path is known here, so bucketing runs
    on path segments alone. Nav membership breaks ties between equal ranks.
    """
    return (_BUCKET_RANK[_bucket_for_url(url)], url in nav_urls)


def hard_drop_reason(url: str, root_locale: str | None = None) -> str | None:
    """Why the crawl should skip this URL, or None to keep it in play.

    The frontier and curation both call this, so a URL the crawler refuses to
    fetch and a page classification would discard are judged the same way. The
    URL is split first, so a /cart sitting inside a query value never counts:
    only the real path, and for pagination the real query, is read.
    `root_locale` is the crawl's effective root locale, read off the root URL
    or adopted from the root's links, so a page in the site's own language is
    never a locale variant of itself.
    """
    parts = urlsplit(url)
    segments = [seg.lower() for seg in parts.path.split("/") if seg]
    for index, segment in enumerate(segments[:-1]):
        if segment == "page" and segments[index + 1].isdigit():
            return "pagination segment"
    if _PAGINATION_QUERY.search(parts.query):
        return "pagination query"
    for reason, listing in _LISTING_SEGMENT:
        if any(segment in listing for segment in segments):
            return reason
    if segments:
        if _is_locale_code(segments[0]) and segments[0] != root_locale:
            return "locale variant"
        for reason, noise in _NOISE_FIRST_SEGMENT:
            if segments[0] in noise:
                return reason
    return None


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _boilerplate_descriptions(pages: list[CrawledPage]) -> set[str]:
    # A meta description stamped onto page after page is sitewide chrome, not a
    # real summary. Collapse the whitespace before counting so spacing noise
    # cannot hide a repeat, and never count an empty description.
    counts: dict[str, int] = {}
    for page in pages:
        collapsed = _collapse(page.extract.meta_description)
        if collapsed:
            counts[collapsed] = counts.get(collapsed, 0) + 1
    return {text for text, count in counts.items() if count >= _BOILERPLATE_REPEAT}


def _description_ok(page: CrawledPage, boilerplate: set[str]) -> bool:
    collapsed = _collapse(page.extract.meta_description)
    if len(collapsed) <= _DESCRIPTION_MIN_CHARS:
        return False
    return collapsed not in boilerplate


def _is_thin(page: CrawledPage) -> bool:
    return (
        page.extract.extraction_density < _THIN_DENSITY
        and page.outbound_count <= _THIN_MAX_OUTBOUND
        and len(page.extract.truncated_text) < _THIN_MAX_TEXT_CHARS
    )


def _thin_density_share(pages: list[CrawledPage]) -> float:
    # Share of pages whose extracted text is sparse, on density alone. Unlike
    # _is_thin this ignores link count and text length, so an SPA that ships a
    # full nav still counts as thin when its real content never rendered. Empty
    # crawls score 0.0 rather than dividing by zero.
    if not pages:
        return 0.0
    sparse = sum(1 for page in pages if page.extract.extraction_density < _THIN_DENSITY)
    return sparse / len(pages)


def _value_score(page: CrawledPage, bucket: str, description_ok: bool) -> float:
    extract = page.extract
    bucket_signal = 1 - _BUCKET_RANK[bucket] / _MAX_RANK
    depth_signal = 1 / (1 + _path_depth(page.url))
    density_signal = min(max(extract.extraction_density, 0.0), 1.0)
    outbound = page.outbound_count
    content_share = page.content_link_count / outbound if outbound else 0.0
    presence_signal = (bool(extract.title) + description_ok) / 2
    # fsum over the weighted parts, not a running +. A page whose signals sum to
    # exactly a threshold lands one ULP low under naive addition and slips the
    # wrong side of keep or optional. fsum keeps the total exact.
    return math.fsum((
        _WEIGHTS["bucket"] * bucket_signal,
        _WEIGHTS["depth"] * depth_signal,
        _WEIGHTS["density"] * density_signal,
        _WEIGHTS["content_share"] * content_share,
        _WEIGHTS["presence"] * presence_signal,
    ))


def _decide(page: CrawledPage, boilerplate: set[str], root_locale: str | None) -> PageDecision:
    url = page.url
    bucket = _bucket_for_url(url, page)
    reason = hard_drop_reason(url, root_locale)
    if reason is not None:
        # A hard drop keeps its bucket for the record but never scores, and its
        # description never gets a say.
        return PageDecision(bucket=bucket, disposition="drop", score=None, drop_reason=reason, description_ok=False)
    description_ok = _description_ok(page, boilerplate)
    score = _value_score(page, bucket, description_ok)
    disposition = _disposition(score)
    if bucket == "legal" and disposition != "drop":
        # Privacy and terms pages are exactly the skippable context Optional
        # exists for, so a surviving legal page never claims a keep slot.
        disposition = "optional"
    return PageDecision(bucket=bucket, disposition=disposition, score=score, drop_reason=None, description_ok=description_ok)


def _floor_order(decisions: dict[str, PageDecision]) -> list[str]:
    # Pages that scored but still dropped come first, best score leading. Hard
    # drops have no score, so they fall to the back ordered by URL for a
    # stable result.
    scored = sorted(
        (url for url, d in decisions.items() if d.score is not None),
        key=lambda url: (-_score_of(decisions[url]), url),
    )
    dropped = sorted(url for url, d in decisions.items() if d.score is None)
    return scored + dropped


def _score_of(decision: PageDecision) -> float:
    assert decision.score is not None  # only called on scored decisions
    return decision.score


def classify(result: CrawlResult) -> ClassifyResult:
    pages = result.pages
    boilerplate = _boilerplate_descriptions(pages)
    thin_pages = [page.url for page in pages if _is_thin(page)]
    # The crawl already settled the effective root locale, including the case
    # where it adopted one from the root's links, so reuse it rather than
    # rederiving a value the frontier may not have filtered against.
    decisions = {page.url: _decide(page, boilerplate, result.root_locale) for page in pages}
    root_decision = decisions.get(result.root_url)
    if root_decision is not None and root_decision.disposition == "drop":
        # The root is the front door of the site, so it ships no matter how it
        # scored. Promotion keeps its drop_reason and score untouched, the
        # same record a floor promotion leaves.
        decisions[result.root_url] = replace(root_decision, disposition="optional")
    surviving = sum(d.disposition in ("keep", "optional") for d in decisions.values())
    if surviving < _CURATION_MIN_PAGES:
        # Too few survivors means the thresholds cut too deep on this site,
        # not that the site is empty. Top up with the best of the dropped
        # pages until the file reaches the minimum or the drops run out. A
        # promoted page ships as optional but keeps its drop_reason and its
        # score, so the record still says what curation thought of it.
        for url in _floor_order(decisions):
            if surviving >= _CURATION_MIN_PAGES:
                break
            if decisions[url].disposition != "drop":
                continue
            decisions[url] = replace(decisions[url], disposition="optional")
            surviving += 1
    return ClassifyResult(
        decisions=decisions,
        boilerplate_descriptions=boilerplate,
        thin_pages=thin_pages,
        thin_density_share=_thin_density_share(pages),
    )
