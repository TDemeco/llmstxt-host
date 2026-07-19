"""One call from URL to llms.txt: crawl, classify, assemble, render, lint.

This is the offline pipeline behind the `crawl-preview` CLI. Every step is
deterministic, so the same crawl renders byte identical output, which is what
lets change monitoring trust a diff of two runs.
"""
import argparse
import asyncio
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

from llmstxt_core.assemble import render
from llmstxt_core.classify import SECTION_BUCKETS, ClassifyResult, PageDecision, classify
from llmstxt_core.describe import sentence_note
from llmstxt_core.discover import CrawledPage, CrawlResult, PermanentLoss, RobotsDenyReason, crawl
from llmstxt_core.fetch import CrawlLimits, Fetcher
from llmstxt_core.linter import LintReport, validate_generated_output
from llmstxt_core.models import ManifestEntry, RenderManifest, Section
from llmstxt_core.synthesize import SynthesisResponse

# Bumped by hand when a renderer change should reach sites whose content did
# not move. The publish gate republishes any live version stamped older.
GENERATOR_VERSION = "gen-1"

# Covers everything that shapes model enhancement: describe and synthesize
# prompts, input truncation, response schemas, and their bounds. A change to any
# of those invalidates cached descriptions and marks a new provenance, so bump
# this by hand alongside the change.
PIPELINE_VERSION = "pipe-2"

_SECTION_NAMES = {
    "docs": "Documentation",
    "api": "API Reference",
    "blog": "Blog",
    "product": "Product",
    "pricing": "Pricing",
    "misc": "Pages",
}

_SUMMARY_CAP = 200
_AFFIX_MIN_PAGES = 3
_AFFIX_MIN_CHARS = 3

# Title separators sites put around their name: a pipe with any spacing, a
# hyphen or dash or middle dot standing alone between spaces (so a hyphenated
# word never splits), and a colon followed by space. The dash family is
# spelled in escapes to keep the source ASCII.
_TITLE_SEPARATOR = re.compile(r"\s*\|\s*|\s+[-\u2012\u2013\u2014\u2015\u00b7\u2022]\s+|:\s+")

Outcome = Literal[
    "succeeded",
    "succeeded_degraded",
    "robots_disallowed",
    "unreachable",
    "no_html",
    "timeout_budget",
    "render_invalid",
]

Reason = Literal["partial_crawl", "truncated_content"]


def outcome_of(
    crawl_result: CrawlResult, report: LintReport | None
) -> tuple[Outcome, Reason | RobotsDenyReason | None] | None:
    """Map a finished crawl and its lint report to a terminal outcome.

    Called in two phases so the CLI and the queue task share one mapping. With
    report=None it reads only the crawl outcome and returns None to mean "the
    render is worth attempting". With a real report it reads the endings that
    depend on the render, which always resolve to a terminal outcome.
    """
    if report is None:
        if crawl_result.robots_denied:
            # Carry why our policy refused the site, so diagnostics and the
            # stored run tell an unreachable robots apart from a real Disallow: /.
            return "robots_disallowed", crawl_result.robots_denied_reason
        if crawl_result.root_error:
            return "unreachable", None
        if crawl_result.kept == 0:
            budget_hit = crawl_result.limit_hit in ("deadline", "attempt_cap")
            return ("timeout_budget" if budget_hit else "no_html"), None
        return None
    if report.errors or report.warnings:
        # The builder guarantees a lintable file, so this is a bug surfacing,
        # not a property of the site.
        return "render_invalid", None
    if crawl_result.errors or crawl_result.limit_hit in ("deadline", "attempt_cap"):
        return "succeeded_degraded", "partial_crawl"
    if crawl_result.truncated_pages:
        # Every page landed, but at least one body was cut at the fetch cap, so
        # its entry was generated from incomplete content. A partial crawl
        # outranks it above: missing pages are the bigger loss.
        return "succeeded_degraded", "truncated_content"
    return "succeeded", None


@dataclass
class OfflineResult:
    outcome: Outcome
    # A short qualifier printed in parens after the outcome. The degraded
    # reasons plus, for a robots denial, why our policy refused the site.
    reason: Reason | RobotsDenyReason | None
    text: str  # rendered llms.txt, empty when the run fails before rendering
    manifest: RenderManifest | None  # None when the run fails before rendering
    report: LintReport | None  # None when the run fails before rendering
    counters: dict[str, int]  # keys: "discovered", "attempted", "fetched", "kept", "truncated", "frontier_dropped"
    discovery: str  # "sitemap" or "bfs", the crawl's default before a sitemap lands
    thin_pages: list[str] = field(default_factory=list)
    # Linked pages the site reports permanently gone, carried through so
    # crawl-preview --json shows the evidence behind a clean recheck.
    permanent_losses: list[PermanentLoss] = field(default_factory=list)

    def to_json(self) -> str:
        # asdict recurses through the nested manifest and report dataclasses,
        # and None fields serialize as null.
        return json.dumps(asdict(self), indent=2)


# argparse exits 2 on a usage error and an uncaught crash exits 1, so the
# failure codes start at 3 to avoid colliding with either.
_EXIT_CODES: dict[Outcome, int] = {
    "succeeded": 0,
    "succeeded_degraded": 0,
    "robots_disallowed": 3,
    "unreachable": 4,
    "no_html": 5,
    "timeout_budget": 6,
    "render_invalid": 7,
}


def exit_code(result: OfflineResult) -> int:
    return _EXIT_CODES[result.outcome]


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _affixes(title: str) -> tuple[str, str] | None:
    parts = [part.strip() for part in _TITLE_SEPARATOR.split(title) if part.strip()]
    if len(parts) < 2:
        return None
    return parts[0], parts[-1]


def _site_name(survivors: list[CrawledPage], home: CrawledPage, host: str) -> str:
    # A site stamps its name onto most titles as "Page | Name" or "Name: Page".
    # An affix shared by enough surviving pages is that name. Suffix wins over
    # prefix because real sites overwhelmingly put the name at the tail, and a
    # minimum length keeps a shared stray letter from winning.
    prefix_counts: dict[str, int] = {}
    suffix_counts: dict[str, int] = {}
    for page in survivors:
        affixes = _affixes(page.extract.title)
        if affixes is None:
            continue
        prefix, suffix = affixes
        prefix_counts[prefix] = prefix_counts.get(prefix, 0) + 1
        suffix_counts[suffix] = suffix_counts.get(suffix, 0) + 1
    for counts in (suffix_counts, prefix_counts):
        qualified = sorted(
            (name for name, count in counts.items() if count >= _AFFIX_MIN_PAGES and len(name) >= _AFFIX_MIN_CHARS),
            key=lambda name: (-counts[name], name),
        )
        if qualified:
            return qualified[0]
    return home.extract.title.strip() or host


def _clean_cut(text: str, cap: int) -> str:
    # Cut at the last word boundary under the cap, so a truncated string
    # never ends mid word.
    if len(text) <= cap:
        return text
    cut = text.rfind(" ", 0, cap)
    if cut <= 0:
        cut = cap
    return text[:cut].rstrip()


def _first_sentence(text: str) -> str:
    collapsed = _collapse(text)
    if not collapsed:
        return ""
    end = collapsed.find(". ")
    sentence = collapsed[: end + 1] if end != -1 else collapsed
    return _clean_cut(sentence, _SUMMARY_CAP)


def _summary(home: CrawledPage, boilerplate: set[str], host: str) -> str:
    # The cap applies whatever the source: a pathological meta description
    # must not become a multi kilobyte summary line.
    meta = _collapse(home.extract.meta_description)
    if meta and meta not in boilerplate:
        return _clean_cut(meta, _SUMMARY_CAP)
    sentence = _first_sentence(home.extract.truncated_text)
    if sentence:
        return sentence
    return f"Pages from {host}."


def _ordered(pairs: list[tuple[CrawledPage, PageDecision]]) -> list[tuple[CrawledPage, PageDecision]]:
    # Score descending then URL ascending. A promoted hard drop carries no
    # score, so unscored entries follow the scored ones, ordered by URL.
    def score_key(pair: tuple[CrawledPage, PageDecision]) -> tuple[float, str]:
        page, decision = pair
        assert decision.score is not None  # split below keeps unscored out
        return (-decision.score, page.url)

    scored = sorted((pair for pair in pairs if pair[1].score is not None), key=score_key)
    unscored = sorted((pair for pair in pairs if pair[1].score is None), key=lambda pair: pair[0].url)
    return scored + unscored


def _entry(page: CrawledPage, decision: PageDecision, *, optional: bool) -> ManifestEntry:
    # Notes get the same cap as the summary: both carry one line of meta
    # description prose, and a huge one would drown the link list. A note is
    # only ever a whole sentence, so an oversized meta ends cleanly or drops.
    note = sentence_note(page.extract.meta_description, _SUMMARY_CAP) if decision.description_ok else None
    return ManifestEntry(url=page.url, name=page.extract.title, note=note or None, optional=optional)


def build_manifest(crawl_result: CrawlResult, classify_result: ClassifyResult) -> RenderManifest:
    decisions = classify_result.decisions
    survivors = [
        page for page in crawl_result.pages if decisions[page.url].disposition in ("keep", "optional")
    ]
    home = next(page for page in crawl_result.pages if page.url == crawl_result.root_url)
    host = urlsplit(crawl_result.root_url).hostname or crawl_result.root_url
    sections: list[Section] = []
    for bucket in SECTION_BUCKETS:
        kept = [
            (page, decisions[page.url])
            for page in survivors
            if decisions[page.url].disposition == "keep" and decisions[page.url].bucket == bucket
        ]
        entries = [_entry(page, decision, optional=False) for page, decision in _ordered(kept)]
        if entries:
            sections.append(Section(name=_SECTION_NAMES[bucket], entries=entries))
    # Surviving legal pages are always disposition optional, so this one
    # section collects them along with every other optional page.
    optionals = [
        (page, decisions[page.url]) for page in survivors if decisions[page.url].disposition == "optional"
    ]
    entries = [_entry(page, decision, optional=True) for page, decision in _ordered(optionals)]
    if entries:
        sections.append(Section(name="Optional", entries=entries))
    return RenderManifest(
        site_name=_site_name(survivors, home, host),
        summary=_summary(home, classify_result.boilerplate_descriptions, host),
        sections=sections,
    )


class RenderInvalid(Exception):
    """A manifest we built rendered to a file the strict validator rejects.

    That points at a bug in our own builder, not at provider unreliability, so a
    run never absorbs it by falling back to deterministic output.
    """

    def __init__(self, report: LintReport) -> None:
        self.report = report
        super().__init__("; ".join(report.errors + report.warnings))


def render_validated(manifest: RenderManifest) -> str:
    """Render a manifest and confirm it passes the strict validator, or raise."""
    text = render(manifest)
    report = validate_generated_output(text)
    if report.errors or report.warnings:
        raise RenderInvalid(report)
    return text


def build_synthesized_manifest(
    crawl_result: CrawlResult,
    classify_result: ClassifyResult,
    descriptions: dict[str, str],
    synthesis: SynthesisResponse,
) -> RenderManifest:
    """Turn a validated synthesis into a manifest.

    Each supplied URL maps to its crawled title and final description. The model
    text only names the site, groups pages, and orders sections. It never
    becomes unchecked markdown. The Optional section renders last so the output
    matches the deterministic format.
    """
    decisions = classify_result.decisions
    survivors = {
        page.url: page
        for page in crawl_result.pages
        if decisions[page.url].disposition in ("keep", "optional")
    }
    ordered = [section for section in synthesis.sections if not section.optional]
    ordered += [section for section in synthesis.sections if section.optional]
    sections = [
        Section(
            name=section.name,
            entries=[
                ManifestEntry(
                    url=url,
                    name=survivors[url].extract.title,
                    note=sentence_note(descriptions[url], _SUMMARY_CAP) or None,
                    optional=section.optional,
                )
                for url in section.urls
            ],
        )
        for section in ordered
    ]
    return RenderManifest(site_name=synthesis.site_name, summary=synthesis.summary, sections=sections)


def _require_exact_keys(data: dict[str, Any], keys: set[str], label: str) -> None:
    if set(data) != keys:
        raise ValueError(f"{label} keys {sorted(data)} do not match {sorted(keys)}")


def manifest_from_dict(data: dict[str, Any]) -> RenderManifest:
    """Rebuild a RenderManifest from its `asdict` form, checking every field.

    Used by the fast path that re-renders a stored manifest without new model
    calls. A missing or unexpected field raises rather than guessing a
    conversion, which would let a stale schema slip through as a live manifest.
    """
    _require_exact_keys(data, {"site_name", "summary", "sections"}, "manifest")
    sections = [_section_from_dict(section) for section in data["sections"]]
    return RenderManifest(site_name=data["site_name"], summary=data["summary"], sections=sections)


def _section_from_dict(data: dict[str, Any]) -> Section:
    _require_exact_keys(data, {"name", "entries"}, "section")
    return Section(name=data["name"], entries=[_entry_from_dict(entry) for entry in data["entries"]])


def _entry_from_dict(data: dict[str, Any]) -> ManifestEntry:
    _require_exact_keys(data, {"url", "name", "note", "optional"}, "entry")
    return ManifestEntry(url=data["url"], name=data["name"], note=data["note"], optional=data["optional"])


async def generate_offline(url: str, limits: CrawlLimits, *, fetcher: Fetcher | None = None) -> OfflineResult:
    """Crawl a site and render its llms.txt, mapping every ending to an outcome.

    Owns the fetcher lifecycle: builds one from `limits` when none is injected
    and closes whichever one it used, so callers never close it themselves.
    """
    if fetcher is None:
        fetcher = Fetcher(limits)
    try:
        crawl_result = await crawl(url, limits, fetcher=fetcher)
    finally:
        await fetcher.aclose()
    counters = {
        "discovered": crawl_result.discovered,
        "attempted": crawl_result.attempted,
        "fetched": crawl_result.fetched,
        "kept": crawl_result.kept,
        "truncated": len(crawl_result.truncated_pages),
        "frontier_dropped": crawl_result.frontier_dropped,
    }
    discovery = crawl_result.discovery
    crawl_ending = outcome_of(crawl_result, None)
    if crawl_ending is not None:
        outcome, reason = crawl_ending
        return OfflineResult(outcome, reason, "", None, None, counters, discovery)
    classify_result = classify(crawl_result)
    manifest = build_manifest(crawl_result, classify_result)
    text = render(manifest)
    report = validate_generated_output(text)
    thin = classify_result.thin_pages
    ending = outcome_of(crawl_result, report)
    assert ending is not None  # a real report always maps to a terminal outcome
    outcome, reason = ending
    return OfflineResult(
        outcome, reason, text, manifest, report, counters, discovery, thin,
        permanent_losses=crawl_result.permanent_losses,
    )


def _diagnostics(result: OfflineResult) -> None:
    counters = result.counters
    line = (
        f"{result.outcome}: discovered {counters['discovered']}, attempted {counters['attempted']}, "
        f"fetched {counters['fetched']}, kept {counters['kept']}, truncated {counters['truncated']}, "
        f"frontier dropped {counters['frontier_dropped']}"
    )
    if result.reason is not None:
        line += f" ({result.reason})"
    print(line, file=sys.stderr)
    if result.thin_pages:
        print(f"{len(result.thin_pages)} thin pages, likely rendered by script", file=sys.stderr)
    if result.report is not None:
        for problem in result.report.errors + result.report.warnings:
            print(f"lint: {problem}", file=sys.stderr)


# RFC 3986 scheme syntax anchored at the start, so a URL is only "already
# schemed" when it begins with one, not when a query parameter carries one.
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*)://")


def _url_argument(value: str) -> str:
    match = _SCHEME_RE.match(value)
    if match is None:
        return "https://" + value
    if match.group(1).lower() not in ("http", "https"):
        raise argparse.ArgumentTypeError(f"unsupported scheme {match.group(1)!r}, use http or https")
    return value


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: list[str] | None = None, *, fetcher: Fetcher | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="crawl-preview",
        description="Crawl a site and print the llms.txt it would ship, without touching the database.",
    )
    parser.add_argument("url", type=_url_argument, help="site to crawl, https:// assumed when the scheme is missing")
    parser.add_argument("--json", action="store_true", help="print the full result as JSON instead of the file body")
    parser.add_argument(
        "--max-pages", type=_positive_int, default=100, metavar="N", help="page cap for the crawl (default 100)"
    )
    args = parser.parse_args(argv)
    limits = CrawlLimits(page_cap=args.max_pages)
    result = asyncio.run(generate_offline(args.url, limits, fetcher=fetcher))
    if args.json:
        print(result.to_json())
    elif result.text:
        sys.stdout.write(result.text)
    _diagnostics(result)
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
