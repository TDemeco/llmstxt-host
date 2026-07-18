"""Offline pipeline outcomes and the recorded corpus replays.

Golden policy: a corpus golden changes only alongside the behavioral change
that caused it, stated in the description of the change that updates it,
never as a silent refresh.
"""
import json

import httpx
import pytest

from llmstxt_core.fetch import CrawlLimits
from llmstxt_core.pipeline import exit_code, generate_offline
from support import CORPUS_PAGE_CAP, FIXTURES, CorpusReplay
from test_discover import routed_fetcher, sitemap

_HTML = "<html><head><title>Acme Docs</title></head><body><p>hello world content here</p></body></html>"
_HTML_RESPONSE = httpx.Response(200, text=_HTML, headers={"content-type": "text/html"})


async def _run(routes, limits=None):
    # generate_offline owns the fetcher lifecycle and closes it, so this
    # helper does not close it again.
    limits = limits or CrawlLimits(politeness_delay=0, page_cap=20)
    return await generate_offline("https://site.test/", limits, fetcher=routed_fetcher(routes, limits))


async def test_outcome_robots_disallowed():
    result = await _run({"site.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /")})
    assert result.outcome == "robots_disallowed"
    assert result.text == "" and result.manifest is None and result.report is None
    assert exit_code(result) == 3


async def test_outcome_unreachable():
    result = await _run({"site.test/robots.txt": httpx.Response(404), "site.test/": httpx.Response(500)})
    assert result.outcome == "unreachable"
    assert exit_code(result) == 4


async def test_outcome_no_html():
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": httpx.Response(200, text="{}", headers={"content-type": "application/json"}),
    }
    result = await _run(routes)
    assert result.outcome == "no_html"
    assert exit_code(result) == 5


async def test_outcome_timeout_budget():
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _HTML_RESPONSE,
    }
    result = await _run(routes, limits=CrawlLimits(politeness_delay=0, crawl_deadline=0))
    assert result.outcome == "timeout_budget"
    assert exit_code(result) == 6


async def test_outcome_succeeded():
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _HTML_RESPONSE,
    }
    result = await _run(routes)
    assert result.outcome == "succeeded" and result.reason is None
    assert result.text.startswith("# ")
    assert result.report is not None and result.report.errors == [] and result.report.warnings == []
    # Three attempts: robots, the root page, and the sitemap probe.
    assert result.counters == {"discovered": 0, "attempted": 3, "fetched": 1, "kept": 1, "truncated": 0}
    assert exit_code(result) == 0


async def test_outcome_succeeded_degraded_partial_crawl():
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(
            200, text=sitemap("https://site.test/a", "https://site.test/bad")
        ),
        "site.test/": _HTML_RESPONSE,
        "site.test/a": _HTML_RESPONSE,
        "site.test/bad": httpx.Response(503),
    }
    result = await _run(routes)
    assert result.outcome == "succeeded_degraded" and result.reason == "partial_crawl"
    assert exit_code(result) == 0


async def test_outcome_succeeded_degraded_truncated_content():
    # The root body is over the fetch cap, so the page is kept but cut. The
    # run must say so rather than report a clean success.
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _HTML_RESPONSE,
    }
    limits = CrawlLimits(politeness_delay=0, page_cap=20, body_cap=len(_HTML) - 10)
    result = await _run(routes, limits=limits)
    assert result.outcome == "succeeded_degraded" and result.reason == "truncated_content"
    assert result.counters["truncated"] == 1
    assert exit_code(result) == 0


async def test_offsite_declared_sitemap_still_plain_succeeded():
    # A robots.txt naming a sitemap on another host records a diagnostic, not
    # a fetch failure, so a clean crawl stays a plain success.
    routes = {
        "site.test/robots.txt": httpx.Response(
            200, text="User-agent: *\nSitemap: https://cdn.example/sitemap.xml"
        ),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _HTML_RESPONSE,
    }
    result = await _run(routes)
    assert result.outcome == "succeeded" and result.reason is None
    assert exit_code(result) == 0


async def test_to_json_round_trips():
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _HTML_RESPONSE,
    }
    result = await _run(routes)
    decoded = json.loads(result.to_json())
    assert decoded["outcome"] == "succeeded"
    assert decoded["discovery"] == "bfs"
    assert decoded["manifest"]["sections"][-1]["name"] == "Optional"
    assert decoded["report"] == {"errors": [], "warnings": []}


async def test_to_json_failure_shape():
    result = await _run({"site.test/robots.txt": httpx.Response(404), "site.test/": httpx.Response(500)})
    decoded = json.loads(result.to_json())
    assert decoded["outcome"] == "unreachable"
    assert decoded["text"] == ""
    assert decoded["manifest"] is None and decoded["report"] is None


# --- recorded corpus ---

_CORPUS = FIXTURES / "corpus"


@pytest.mark.parametrize(
    ("site", "discovery"),
    [
        ("llmstxt-org", "sitemap"),
        ("iana-org", "bfs"),
        ("example-com", "bfs"),
    ],
)
async def test_corpus_replay_matches_golden(site, discovery):
    records = json.loads((_CORPUS / f"{site}.json").read_text())
    replay = CorpusReplay(records)
    root = f"{records[0]['scheme']}://{records[0]['host']}/"
    limits = CrawlLimits(politeness_delay=0, page_cap=CORPUS_PAGE_CAP)
    result = await generate_offline(root, limits, fetcher=replay.fetcher(limits))
    assert result.outcome in ("succeeded", "succeeded_degraded")
    # Byte equality against the golden, so a newline or encoding drift fails.
    assert result.text.encode("utf-8") == (_CORPUS / f"{site}.llms.txt").read_bytes()
    assert result.text.startswith("# ")
    assert result.report is not None and result.report.errors == [] and result.report.warnings == []
    assert result.discovery == discovery
    # Every recorded exchange replayed: the run made exactly the requests the
    # capture made, in the same multiplicities.
    replay.assert_consumed()
