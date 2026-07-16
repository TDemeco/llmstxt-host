"""Per-page extraction: metadata, main text, and the two change hashes.

content_hash answers "did the page change" and generation_input_hash 
answers "is the stored description still valid", which is the only hash
regeneration considers.
"""
import hashlib
from dataclasses import dataclass

import trafilatura
from selectolax.parser import HTMLParser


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
    raw = trafilatura.extract(html, url=url) or ""
    # Normalize whitespace up front so both the truncation boundary and the
    # generation hash stay stable on otherwise unchanged text
    main_text = " ".join(raw.split())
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
