"""Offline pipeline outcomes and the recorded corpus replays.

Golden policy: a corpus golden changes only alongside the behavioral change
that caused it, stated in the description of the change that updates it,
never as a silent refresh.
"""
import json
from dataclasses import asdict

import httpx
import pytest

from llmstxt_core.classify import PageDecision, classify
from llmstxt_core.discover import CrawlResult, PermanentLoss
from llmstxt_core.fetch import CrawlLimits
from llmstxt_core.linter import LintReport, validate_generated_output
from llmstxt_core.pipeline import (
    _entry,
    build_synthesized_manifest,
    exit_code,
    generate_offline,
    manifest_from_dict,
    outcome_of,
    render_validated,
)
from llmstxt_core.synthesize import SynthesisResponse, SynthesisSection, parse_synthesis
from support import CORPUS_PAGE_CAP, FIXTURES, CorpusReplay
from test_classify import page as _cpage
from test_classify import result_of
from test_discover import routed_fetcher, sitemap

_HTML = "<html><head><title>Acme Docs</title></head><body><p>hello world content here</p></body></html>"
_HTML_RESPONSE = httpx.Response(200, text=_HTML, headers={"content-type": "text/html"})


async def _run(routes, limits=None):
    # generate_offline owns the fetcher lifecycle and closes it, so this
    # helper does not close it again.
    limits = limits or CrawlLimits(politeness_delay=0, page_cap=20)
    return await generate_offline("https://site.test/", limits, fetcher=routed_fetcher(routes, limits))


# --- outcome boundary: permanent loss versus transient error ---

ROOT = "https://site.test/"
DEAD = "https://site.test/dead"
BROKEN = "https://site.test/broken"


def crawl_result(**overrides):
    base = dict(
        pages=[], root_url=ROOT, discovery="bfs", discovered=1, attempted=1,
        fetched=1, kept=1, non_html=[], errors=[], diagnostics=[],
        root_error=False, robots_denied=False, limit_hit=None,
    )
    base.update(overrides)
    return CrawlResult(**base)


def clean_report():
    return LintReport()


def loss(url):
    return PermanentLoss(url=url, kind="http_404")


def test_permanent_loss_alone_keeps_the_crawl_complete():
    result = crawl_result(errors=[], permanent_losses=[loss(DEAD)], limit_hit=None)
    assert outcome_of(result, clean_report()) == ("succeeded", None)


def test_permanent_loss_beside_transient_error_is_still_partial():
    result = crawl_result(errors=[(BROKEN, "HTTP 500")], permanent_losses=[loss(DEAD)])
    assert outcome_of(result, clean_report()) == ("succeeded_degraded", "partial_crawl")


def test_policy_diagnostics_never_degrade_the_run():
    result = crawl_result(diagnostics=[(ROOT, "robots declared 12 sitemaps, only first 10 tried")])
    assert outcome_of(result, clean_report()) == ("succeeded", None)


_ROOT_LINKING_DEAD = httpx.Response(
    200,
    text=(
        '<html><head><title>Acme Docs</title></head><body>'
        '<p>hello world content here</p><a href="/dead">d</a></body></html>'
    ),
    headers={"content-type": "text/html"},
)


async def test_offline_result_serializes_permanent_losses():
    # A dead linked page shows up as evidence in the JSON, and the run still
    # reads as a plain success because the loss never entered errors.
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": _ROOT_LINKING_DEAD,
        "site.test/dead": httpx.Response(404),
    }
    result = await _run(routes)
    assert result.outcome == "succeeded"
    decoded = json.loads(result.to_json())
    assert decoded["permanent_losses"] == [
        {"url": DEAD, "kind": "http_404", "final_url": None, "replacement": None}
    ]


async def test_run_that_fails_before_a_file_reports_no_loss_evidence():
    # The crawl learns /dead is gone via the sitemap, but the root itself is an
    # empty shell with nothing to render, so the run keeps zero pages and ends
    # in no_html before any file is built.
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(200, text=sitemap("https://site.test/dead")),
        "site.test/dead": httpx.Response(404),
        "site.test/": httpx.Response(
            200, text="<html><head></head><body></body></html>", headers={"content-type": "text/html"}
        ),
    }
    result = await _run(routes)
    assert result.outcome == "no_html"
    decoded = json.loads(result.to_json())
    assert decoded["permanent_losses"] == []


async def test_outcome_robots_disallowed():
    result = await _run({"site.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /")})
    assert result.outcome == "robots_disallowed"
    assert result.reason is None  # a real Disallow: /, so no policy reason
    assert result.text == "" and result.manifest is None and result.report is None
    assert exit_code(result) == 3


async def test_outcome_robots_disallowed_names_an_unreachable_robots():
    # When our policy, not the site, forced the denial, the outcome carries the
    # why, so diagnostics read "robots_disallowed (robots_server_error)" rather
    # than looking like a real Disallow: /.
    result = await _run({"site.test/robots.txt": httpx.Response(503)})
    assert result.outcome == "robots_disallowed"
    assert result.reason == "robots_server_error"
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


async def test_empty_extract_root_is_no_html():
    # A 200 text/html whose body extracts to nothing (no title, text, headings,
    # or links) is a shell. The run keeps zero pages and reports no_html.
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": httpx.Response(200, text="", headers={"content-type": "text/html"}),
    }
    result = await _run(routes)
    assert result.outcome == "no_html"
    assert result.counters["kept"] == 0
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
    assert result.counters == {
        "discovered": 0, "attempted": 3, "fetched": 1, "kept": 1, "truncated": 0, "frontier_dropped": 0,
    }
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


async def test_frontier_dropped_alone_stays_a_plain_success():
    # A page linking more URLs than the frontier holds drops the tail. That is
    # the same "site bigger than budget" signal as reaching page_cap, so it must
    # read as a plain success, never a degraded partial crawl.
    links = "".join(f'<a href="/p{i:04d}">p{i}</a>' for i in range(2500))
    body = f"<html><head><title>Acme Docs</title></head><body><p>hello world content here</p>{links}</body></html>"
    routes = {
        "site.test/robots.txt": httpx.Response(404),
        "site.test/sitemap.xml": httpx.Response(404),
        "site.test/": httpx.Response(200, text=body, headers={"content-type": "text/html"}),
    }
    result = await _run(routes, limits=CrawlLimits(politeness_delay=0, page_cap=1))
    assert result.outcome == "succeeded" and result.reason is None
    assert result.counters["frontier_dropped"] > 0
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


# --- synthesized manifest ---

_ROOT = "https://s.test/"
_DOCS = "https://s.test/docs"


def _synth_crawl():
    return result_of(
        _cpage(_ROOT),
        _cpage(_DOCS),
        *[_cpage(f"https://s.test/f/{i}") for i in range(9)],
    )


def _final_descriptions(crawl, classified):
    decisions = classified.decisions
    return {
        page.url: page.extract.meta_description
        for page in crawl.pages
        if decisions[page.url].disposition in ("keep", "optional")
    }


def _cover_all(crawl, classified):
    decisions = classified.decisions
    keep = [p.url for p in crawl.pages if decisions[p.url].disposition == "keep"]
    optional = [p.url for p in crawl.pages if decisions[p.url].disposition == "optional"]
    sections = []
    if keep:
        sections.append(SynthesisSection(name="Pages", optional=False, urls=keep))
    if optional:
        sections.append(SynthesisSection(name="Optional", optional=True, urls=optional))
    return SynthesisResponse(
        site_name="Example Site", summary="A short summary of the example site.", sections=sections
    )


def test_synthesized_manifest_renders_strictly_valid_output():
    crawl = _synth_crawl()
    classified = classify(crawl)
    descriptions = _final_descriptions(crawl, classified)
    synthesis = _cover_all(crawl, classified)
    manifest = build_synthesized_manifest(crawl, classified, descriptions, synthesis)
    from llmstxt_core.assemble import render

    report = validate_generated_output(render(manifest))
    assert report.errors == []
    assert report.warnings == []


def test_synthesized_manifest_keeps_the_optional_section_last():
    # The model may return the Optional section anywhere. The builder always
    # renders it last so the strict validator accepts the file.
    crawl = _synth_crawl()
    classified = classify(crawl)
    decisions = classified.decisions
    keep = [p.url for p in crawl.pages if decisions[p.url].disposition == "keep"]
    optional = [p.url for p in crawl.pages if decisions[p.url].disposition == "optional"]
    if not optional:
        pytest.skip("no optional survivors to reorder")
    synthesis = SynthesisResponse(
        site_name="Example Site",
        summary="A short summary of the example site.",
        sections=[
            SynthesisSection(name="Optional", optional=True, urls=optional),
            SynthesisSection(name="Pages", optional=False, urls=keep),
        ],
    )
    descriptions = _final_descriptions(crawl, classified)
    manifest = build_synthesized_manifest(crawl, classified, descriptions, synthesis)
    assert manifest.sections[-1].name == "Optional"


@pytest.mark.parametrize(
    "site_name, summary, section_name",
    [
        ("Docs [beta] <v2>", "Guides & notes: read [here] first.", "Section \\ one"),
        ("  Spaced   Name  ", "  lots   of   spaces   here  ", "  Trimmed  "),
        ("Café Ünïcode", "A short unicode summary of the site.", "Naïve Docs"),
        ("CleanName", "Summary with a  control char inside.", "BellSection"),
    ],
)
def test_parsed_synthesis_always_survives_the_render_gate(site_name, summary, section_name):
    # Whatever parse_synthesis accepts has to clear the strict render gate too,
    # so a parsed response can never trip RenderInvalid at render time. These
    # inputs carry the characters the renderer rewrites or strips.
    crawl = _synth_crawl()
    classified = classify(crawl)
    descriptions = _final_descriptions(crawl, classified)
    decisions = classified.decisions
    keep = [p.url for p in crawl.pages if decisions[p.url].disposition == "keep"]
    optional = [p.url for p in crawl.pages if decisions[p.url].disposition == "optional"]
    sections = []
    if keep:
        sections.append({"name": section_name, "optional": False, "urls": keep})
    if optional:
        sections.append({"name": "Optional", "optional": True, "urls": optional})
    payload = json.dumps({"site_name": site_name, "summary": summary, "sections": sections})
    parsed = parse_synthesis(payload, keep_urls=keep, optional_urls=optional)
    manifest = build_synthesized_manifest(crawl, classified, descriptions, parsed)
    text = render_validated(manifest)  # raises RenderInvalid if the gate rejects
    assert text.startswith("# ")


def test_deterministic_entry_note_is_whole_sentence():
    # The deterministic note ends on a sentence boundary, never a hard cut in
    # the middle of a run of characters past the cap.
    meta = "Whole one. " + "X" * 250
    built = _cpage(_DOCS, meta=meta)
    decision = PageDecision(
        bucket="docs", disposition="keep", score=0.9, drop_reason=None, description_ok=True
    )
    entry = _entry(built, decision, optional=False)
    assert entry.note == "Whole one."


def test_synthesized_note_ships_a_model_description_verbatim():
    # A model description is bounded at or under the ship cap upstream, so the
    # renderer passes it through untouched even without a trailing period. Only
    # an oversized or externally supplied value is ever trimmed.
    crawl = _synth_crawl()
    classified = classify(crawl)
    decisions = classified.decisions
    survivors = [p.url for p in crawl.pages if decisions[p.url].disposition in ("keep", "optional")]
    model_desc = (
        "A model written description of the docs page that carries real detail "
        "and stops before the cap with no trailing period at all"
    )
    assert len(model_desc) <= 200 and not model_desc.endswith((".", "?", "!"))
    descriptions = {url: model_desc for url in survivors}
    synthesis = _cover_all(crawl, classified)
    manifest = build_synthesized_manifest(crawl, classified, descriptions, synthesis)
    notes = [entry.note for section in manifest.sections for entry in section.entries]
    assert notes and all(note == model_desc for note in notes)


def test_manifest_round_trip_for_fast_path():
    crawl = _synth_crawl()
    classified = classify(crawl)
    descriptions = _final_descriptions(crawl, classified)
    synthesis = _cover_all(crawl, classified)
    manifest = build_synthesized_manifest(crawl, classified, descriptions, synthesis)
    assert manifest_from_dict(asdict(manifest)) == manifest


def test_manifest_from_dict_rejects_a_missing_field():
    with pytest.raises(ValueError):
        manifest_from_dict({"site_name": "x", "summary": "y"})


def test_manifest_from_dict_rejects_an_extra_field():
    with pytest.raises(ValueError):
        manifest_from_dict(
            {"site_name": "x", "summary": "y", "sections": [], "extra": True}
        )


# --- recorded corpus ---

_CORPUS = FIXTURES / "corpus"


def test_no_corpus_robots_declares_a_crawl_delay():
    # The replays run with a zero politeness floor, so a Crawl-delay in any
    # captured robots.txt would make a replay actually sleep the declared wait.
    # Guard that no fixture smuggles one in.
    for path in _CORPUS.glob("*.json"):
        for record in json.loads(path.read_text()):
            if record["path"].endswith("/robots.txt"):
                body = record.get("body", "")
                assert "crawl-delay" not in body.lower(), f"{path.name} robots declares a Crawl-delay"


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
