from pathlib import Path

import pytest

from api import replay
from llmstxt_core.discover import crawl
from llmstxt_core.fetch import CrawlLimits, FetchedResponse, ProbeResult

CORPUS_DIR = Path(__file__).parent / "fixtures" / "e2e"
ROOT = "https://harborlight.test/"

# The pages the recorded crawl keeps: the root plus every page its sitemap
# lists. Discovery here runs off the sitemap, so the crawler asks for each
# sitemap location, not for page hrefs. Any sitemap location or requested path
# the recording never saw raises and fails the test, so the kept set below is
# the closure proof for the corpus.
EXPECTED_PAGES = {
    "https://harborlight.test/",
    "https://harborlight.test/guide/",
    "https://harborlight.test/guide/install/",
    "https://harborlight.test/guide/quickstart/",
    "https://harborlight.test/guide/configuration/",
    "https://harborlight.test/reference/",
    "https://harborlight.test/reference/cli/",
    "https://harborlight.test/reference/api/",
    "https://harborlight.test/pricing/",
    "https://harborlight.test/about/",
    "https://harborlight.test/changelog/",
}


async def test_probe_returns_the_recorded_landing():
    fetcher = replay.load_replay_fetcher(CORPUS_DIR, CrawlLimits(page_cap=1, politeness_delay=0), delay=0)
    try:
        result = await fetcher.probe(ROOT)
    finally:
        await fetcher.aclose()
    assert isinstance(result, ProbeResult)
    assert result.final_url == ROOT
    assert result.status == 200


async def test_repeat_fetch_serves_the_last_recording_again():
    # The corpus records the root once. Fetching it a second time on one
    # instance runs past that queue, so the handler hands back the last
    # recording rather than raising: a repeat fetch inside a live walkthrough
    # must not fail the run.
    fetcher = replay.load_replay_fetcher(CORPUS_DIR, CrawlLimits(page_cap=1, politeness_delay=0), delay=0)
    try:
        first = await fetcher.fetch(ROOT)
        second = await fetcher.fetch(ROOT)
    finally:
        await fetcher.aclose()
    assert isinstance(first, FetchedResponse)
    assert isinstance(second, FetchedResponse)
    assert second.status == first.status
    assert second.content == first.content


async def test_unrecorded_url_raises():
    # A host plus path the corpus never recorded has no queue at all, so the
    # handler raises. The fetcher only turns httpx errors into failure results,
    # so this AssertionError is none of those and surfaces as a raised error.
    fetcher = replay.load_replay_fetcher(CORPUS_DIR, CrawlLimits(page_cap=1, politeness_delay=0), delay=0)
    try:
        with pytest.raises(AssertionError, match="request not in the recording"):
            await fetcher.probe("https://harborlight.test/never-recorded/")
    finally:
        await fetcher.aclose()


async def test_crawl_completes_over_the_closed_corpus():
    limits = CrawlLimits(page_cap=len(EXPECTED_PAGES), politeness_delay=0)
    fetcher = replay.load_replay_fetcher(CORPUS_DIR, limits, delay=0)
    try:
        result = await crawl(ROOT, limits, fetcher=fetcher)
    finally:
        await fetcher.aclose()
    assert result.discovery == "sitemap"
    assert result.errors == []
    assert {page.url for page in result.pages} == EXPECTED_PAGES


async def test_delay_defaults_to_the_constant_and_is_honored(monkeypatch):
    # The default is the nonzero constant, and the handler waits it before each
    # response. Patch the sleep so the assertion reads the value the handler
    # asked for rather than timing a real pause.
    assert replay.REPLAY_DELAY_SECONDS > 0
    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("api.replay.asyncio.sleep", fake_sleep)
    # politeness_delay 0 so the only sleep in play is the replay handler's.
    fetcher = replay.load_replay_fetcher(CORPUS_DIR, CrawlLimits(page_cap=1, politeness_delay=0))
    try:
        await fetcher.probe(ROOT)
    finally:
        await fetcher.aclose()
    assert slept == [replay.REPLAY_DELAY_SECONDS]


async def test_delay_zero_waits_for_nothing(monkeypatch):
    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("api.replay.asyncio.sleep", fake_sleep)
    fetcher = replay.load_replay_fetcher(CORPUS_DIR, CrawlLimits(page_cap=1, politeness_delay=0), delay=0)
    try:
        await fetcher.probe(ROOT)
    finally:
        await fetcher.aclose()
    assert slept == []


async def test_two_instances_do_not_share_state():
    # The probe path and the crawl path each load their own playback from the
    # same directory. A full crawl on one must not consume the other's queue, so
    # both complete independently.
    limits = CrawlLimits(page_cap=len(EXPECTED_PAGES), politeness_delay=0)
    first = replay.load_replay_fetcher(CORPUS_DIR, limits, delay=0)
    second = replay.load_replay_fetcher(CORPUS_DIR, limits, delay=0)
    try:
        first_result = await crawl(ROOT, limits, fetcher=first)
        second_result = await crawl(ROOT, limits, fetcher=second)
    finally:
        await first.aclose()
        await second.aclose()
    assert {page.url for page in first_result.pages} == EXPECTED_PAGES
    assert {page.url for page in second_result.pages} == EXPECTED_PAGES
