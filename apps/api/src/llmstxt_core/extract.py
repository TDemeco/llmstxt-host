"""Per-page extraction: metadata, main text, and the two change hashes.

content_hash answers "did the page change" and generation_input_hash 
answers "is the stored description still valid", which is the only hash
regeneration considers.
"""
import hashlib
import unicodedata
from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin, urlsplit

import trafilatura
from lxml.etree import _Element
from selectolax.parser import HTMLParser
from trafilatura.settings import Document


@dataclass
class PageExtract:
    url: str
    title: str
    meta_description: str
    headings: list[str]
    truncated_text: str
    canonical: str | None
    content_hash: str
    generation_input_hash: str
    extraction_density: float


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind(". ", 0, limit)
    if cut >= limit // 2:
        return text[: cut + 1].rstrip()
    return text[:limit].rstrip()


# Tags whose start and end are word boundaries in the flattened text. lb is
# trafilatura's line break. code is deliberately absent: _flatten treats it as
# a block only outside running text, because inside a sentence its neighbors
# own the spacing and "Pass <code>--json</code>." must not grow a space
# before its period.
_BLOCK_TAGS = frozenset({"p", "head", "item", "cell", "quote", "lb"})


def _flatten(node: _Element, parts: list[str], inline: bool) -> None:
    # Walk the extraction tree collecting text. A block contributes a space on
    # each side, everything inside it joins raw, and the caller collapses the
    # whitespace at the end.
    boundary = node.tag in _BLOCK_TAGS or (node.tag == "code" and not inline)
    if boundary:
        parts.append(" ")
    if node.text:
        parts.append(node.text)
    for child in node:
        _flatten(child, parts, inline or boundary)
        if child.tail:
            parts.append(child.tail)
    if boundary:
        parts.append(" ")


def _sha(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode())
        h.update(b"\x00")
    return h.hexdigest()


def extract_page(url: str, html: str, truncate_chars: int = 5000) -> PageExtract:
    tree = HTMLParser(html)
    # These fields come straight off an untrusted page and land in the manifest
    # and the stored rows, so cap them here: one hostile page cannot store a
    # giant title, description, or heading list. truncated_text has its own cap.
    title_node = tree.css_first("title")
    title = _truncate(title_node.text(strip=True), 500) if title_node else ""
    meta = ""
    for sel in ('meta[name="description"]', 'meta[property="og:description"]'):
        node = tree.css_first(sel)
        content = node.attributes.get("content") if node else None
        if content:
            meta = _truncate(content.strip(), 500)
            break
    headings: list[str] = []
    for n in tree.css("h1, h2, h3"):
        text = n.text(strip=True)
        if not text:
            continue
        headings.append(_truncate(text, 300))
        if len(headings) == 100:
            break
    canonical = None
    # rel is a space-separated token set, so an exact attribute match misses
    # values like "alternate canonical". We check membership and keep the first
    for link in tree.css("link[rel]"):
        rel = link.attributes.get("rel") or ""
        href = link.attributes.get("href")
        if "canonical" in rel.split() and href:
            canonical = href.strip()
            break
    # trafilatura's plain text serializer glues words together where element
    # boundaries carry no whitespace (adjacent list items come out as
    # "propertiesbody element"), so take the extraction tree and flatten it
    # here: a space at every block boundary, raw text inside each block.
    # NFC matches what the serializer applied, keeping hashes stable.
    document = trafilatura.bare_extraction(html, url=url)
    parts: list[str] = []
    # bare_extraction only returns a dict when asked to, so the isinstance
    # check is here to narrow the type, not to handle a real case.
    if isinstance(document, Document):
        for subtree in (document.body, document.commentsbody):
            if subtree is not None:
                _flatten(subtree, parts, inline=False)
    # Collapsing whitespace up front keeps both the truncation boundary and
    # the generation hash stable on otherwise unchanged text
    main_text = unicodedata.normalize("NFC", " ".join("".join(parts).split()))
    truncated = _truncate(main_text, truncate_chars)
    density = len(main_text) / max(len(html), 1)
    return PageExtract(
        url=url,
        title=title,
        meta_description=meta,
        headings=headings,
        truncated_text=truncated,
        canonical=canonical,
        content_hash=_sha(main_text),
        generation_input_hash=_sha(title, meta, "\x00".join(headings), truncated),
        extraction_density=density,
    )


@dataclass
class TaggedLink:
    url: str
    region: str  # "nav" or "content"


_NAV_ANCESTORS = frozenset({"nav", "header", "footer"})


def extract_links(base_url: str, html: str) -> list[TaggedLink]:
    """Outbound links with a region tag. A link under nav, header, or footer is
    nav, everything else is content. Nav presence feeds the frontier and the
    content share feeds the value score. Fragments are dropped and the results
    deduped in first seen order, so only http and https survive."""
    tree = HTMLParser(html)
    seen: set[str] = set()
    links: list[TaggedLink] = []
    for anchor in tree.css("a[href]"):
        href = anchor.attributes.get("href")
        if not href:
            continue
        resolved, _ = urldefrag(urljoin(base_url, href.strip()))
        if urlsplit(resolved).scheme not in ("http", "https"):
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        node, region = anchor.parent, "content"
        while node is not None:
            if node.tag in _NAV_ANCESTORS:
                region = "nav"
                break
            node = node.parent
        links.append(TaggedLink(url=resolved, region=region))
    return links
