"""Shared URL pattern table read by the frontier and, from the curation step,
by classification.

One table, two readers: discovery's frontier reads it before fetching a page,
classification reads it after, and keeping both here is what stops the two from
drifting. Today it carries only the hard-drop patterns and a flat bucket prior.
The bucket rules and value score land alongside curation.
"""
import re

# (reason, compiled pattern), matched against the NORMALIZED URL via
# pattern.search. Pagination and archive floods have to be refused at the
# frontier, or they fill the page cap with junk before scoring ever runs.
HARD_DROP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pagination query", re.compile(r"[?&]page=\d+")),
    ("pagination segment", re.compile(r"/page/\d+(?:/|$)")),
    ("tag archive", re.compile(r"/tags?/")),
    ("category archive", re.compile(r"/categor(?:y|ies)/")),
    ("dated archive", re.compile(r"/archives?/")),
)


def frontier_prior(url: str, nav_urls: frozenset[str]) -> tuple[int, bool]:
    """Priority read of the shared table before the fetch: (bucket rank, nav member).

    Lower rank sorts first. No bucket rules exist yet, so every URL gets rank 0
    and ordering falls to nav membership, then depth, then the URL. Curation
    replaces the flat 0 with the real rank for each bucket.
    """
    return (0, url in nav_urls)
