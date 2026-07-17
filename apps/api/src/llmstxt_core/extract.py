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


def _sha(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode())
        h.update(b"\x00")
    return h.hexdigest()


def extract_page(url: str, html: str, truncate_chars: int = 5000) -> PageExtract:
    tree = HTMLParser(html)
    title_node = tree.css_first("title")
    title = title_node.text(strip=True) if title_node else ""
    meta = ""
    for sel in ('meta[name="description"]', 'meta[property="og:description"]'):
        node = tree.css_first(sel)
        content = node.attributes.get("content") if node else None
        if content:
            meta = content.strip()
            break
    headings = [
        n.text(strip=True) for n in tree.css("h1, h2, h3") if n.text(strip=True)
    ]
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
    # here: every text node joined with a space, then whitespace collapsed.
    # NFC matches what the serializer applied, keeping hashes stable.
    document = trafilatura.bare_extraction(html, url=url)
    parts: list[str] = []
    # bare_extraction only returns a dict when asked to, so the isinstance
    # check is here to narrow the type, not to handle a real case.
    if isinstance(document, Document):
        for subtree in (document.body, document.commentsbody):
            if subtree is not None:
                parts.extend(subtree.itertext())
    # Collapsing whitespace up front keeps both the truncation boundary and
    # the generation hash stable on otherwise unchanged text
    main_text = unicodedata.normalize("NFC", " ".join(" ".join(parts).split()))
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
