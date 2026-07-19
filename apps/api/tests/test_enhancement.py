import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings
from api.description_cache import (
    DescriptionCacheEntry,
    DescriptionCacheKey,
    write_description_batch,
)
from api.enhancement import (
    DescriptionPass,
    build_enhancement_detail,
    describe_pages,
    enhance,
    enhancement_state,
)
from api.llm_runner import ModelSuccess, ModelUnavailable
from api.orm import DescriptionCache, Site
from llmstxt_core.classify import classify
from llmstxt_core.describe import ParsedDescriptions
from llmstxt_core.pipeline import PIPELINE_VERSION, RenderInvalid
from llmstxt_core.synthesize import SynthesisResponse, SynthesisSection
from test_classify import page as _classify_page
from test_classify import result_of

ROOT = "https://s.test/"
DOCS = "https://s.test/docs"
GUIDE = "https://s.test/guide"
MODEL = "describe-m"


def page(url, description="A clear unique description with more than enough detail to keep it.", **kw):
    built = _classify_page(url, meta=description, **kw)
    # The classify factory stamps a placeholder hash. The cache check constraint
    # wants a real 64 character digest, so derive a stable one from the URL.
    built.extract.generation_input_hash = hashlib.sha256(url.encode()).hexdigest()
    return built


def good_filler(count):
    return [
        page(f"https://s.test/f/{i}", description=f"Unique filler description number {i} with real detail.")
        for i in range(count)
    ]


def needy_crawl():
    # DOCS and GUIDE need model descriptions, every other page is already good.
    return result_of(
        page(ROOT),
        page(DOCS, description="Too sparse."),
        page(GUIDE, description="Also sparse."),
        *good_filler(8),
    )


def settings(**overrides) -> Settings:
    base = dict(
        llm_api_key="k",
        llm_describe_model=MODEL,
        llm_synthesize_model="synth-m",
        llm_describe_input_micros_per_million=1,
        llm_describe_output_micros_per_million=1,
        llm_synthesize_input_micros_per_million=1,
        llm_synthesize_output_micros_per_million=1,
        llm_daily_budget_micros=1_000_000_000,
    )
    base.update(overrides)
    return Settings(**base)


class StubRunner:
    """Returns queued model results in order and records every operation it was
    handed, so a test can assert how many batches were dispatched."""

    def __init__(self, results):
        self._results = list(results)
        self.operations: list = []

    async def run(self, *, site_id, job_id, operation):
        self.operations.append(operation)
        if not self._results:
            raise AssertionError("runner called more times than queued results")
        return self._results.pop(0)


def success(mapping, *, invalid=frozenset()):
    value = ParsedDescriptions(valid=dict(mapping), invalid_urls=frozenset(invalid))
    return ModelSuccess(value, uuid4(), 1)


def unavailable(reason, *, halt_job):
    return ModelUnavailable(reason=reason, error_kind=None, operation_id=uuid4(), attempts=1, halt_job=halt_job)


@pytest.fixture
async def site_id(engine):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host="s.test", root_url=ROOT)
            session.add(site)
            await session.flush()
            return site.id


async def _run(engine, runner, site_id, *, crawl=None, batch_size, **kw):
    crawl = crawl or needy_crawl()
    return await describe_pages(
        engine=engine,
        runner=runner,
        settings=settings(**kw),
        crawl_result=crawl,
        classify_result=classify(crawl),
        site_id=site_id,
        job_id=1,
        batch_size=batch_size,
    )


async def cached(engine, url):
    async with AsyncSession(engine) as session:
        row = (
            await session.execute(select(DescriptionCache).where(DescriptionCache.url == url))
        ).scalar_one_or_none()
        return row.description if row else None


async def test_describe_pages_caches_success_before_later_failure(engine, site_id):
    runner = StubRunner(
        [
            success({DOCS: "Install and configure the package for a first project today."}),
            unavailable("llm_failed", halt_job=True),
        ]
    )
    result = await _run(engine, runner, site_id, batch_size=1)
    assert result.sources[DOCS] == "llm"
    assert result.sources[GUIDE] == "extracted"
    assert result.descriptions[GUIDE] == "Also sparse."
    assert len(result.needed_urls) == 2
    assert result.generated_count == 1
    assert GUIDE in result.fallback_urls
    assert result.reasons == ("llm_failed",)
    assert await cached(engine, DOCS) == "Install and configure the package for a first project today."


async def test_non_needed_pages_keep_their_extracted_description(engine, site_id):
    runner = StubRunner([success({DOCS: "A generated description for the documentation landing page here."}),
                         success({GUIDE: "A generated description for the guide landing page over here."})])
    result = await _run(engine, runner, site_id, batch_size=1)
    # ROOT never needed model work, so it reports its own extracted description.
    assert result.sources[ROOT] == "extracted"
    assert ROOT in result.descriptions


async def test_cache_hits_skip_the_runner(engine, site_id):
    docs_hash = hashlib.sha256(DOCS.encode()).hexdigest()
    await write_description_batch(
        engine,
        [
            DescriptionCacheEntry(
                DescriptionCacheKey(DOCS, docs_hash, PIPELINE_VERSION, MODEL),
                "Cached description for the documentation landing page here now.",
            )
        ],
    )
    runner = StubRunner([success({GUIDE: "Freshly generated description for the guide page over here now."})])
    result = await _run(engine, runner, site_id, batch_size=10)
    assert result.cache_hits == 1
    assert result.generated_count == 1
    assert result.sources[DOCS] == "llm"
    assert result.descriptions[DOCS].startswith("Cached")
    assert result.sources[GUIDE] == "llm"
    # DOCS came from cache, so only the GUIDE miss reached the runner.
    assert len(runner.operations) == 1


async def test_losing_racer_adopts_the_cached_winner(engine, site_id):
    docs_hash = hashlib.sha256(DOCS.encode()).hexdigest()
    winner = "Pre-inserted winning description for the documentation page here now."

    class RacingRunner:
        # A parallel replay stores its own winner between the cache read and
        # this run's write. This runner plants that row before returning, so the
        # write here hits ON CONFLICT DO NOTHING and must read back the winner.
        def __init__(self):
            self.operations: list = []

        async def run(self, *, site_id, job_id, operation):
            self.operations.append(operation)
            await write_description_batch(
                engine,
                [
                    DescriptionCacheEntry(
                        DescriptionCacheKey(DOCS, docs_hash, PIPELINE_VERSION, MODEL), winner
                    )
                ],
            )
            return success({DOCS: "A different losing description this replay generated on its own."})

    crawl = result_of(page(DOCS, description="Too sparse."), *good_filler(9))
    result = await describe_pages(
        engine=engine,
        runner=RacingRunner(),
        settings=settings(),
        crawl_result=crawl,
        classify_result=classify(crawl),
        site_id=site_id,
        job_id=1,
        batch_size=10,
    )
    assert result.sources[DOCS] == "llm"
    assert result.descriptions[DOCS] == winner
    assert await cached(engine, DOCS) == winner


async def test_partial_salvage_falls_back_and_caches_only_valid(engine, site_id):
    runner = StubRunner(
        [
            success(
                {DOCS: "A valid generated description for the documentation page here."},
                invalid=frozenset({GUIDE}),
            )
        ]
    )
    result = await _run(engine, runner, site_id, batch_size=10)
    assert result.sources[DOCS] == "llm"
    assert result.sources[GUIDE] == "extracted"
    assert result.generated_count == 1
    assert GUIDE in result.fallback_urls
    assert result.reasons == ("llm_failed",)
    assert await cached(engine, DOCS) is not None
    assert await cached(engine, GUIDE) is None


async def test_partial_batches_record_llm_failed_once(engine, site_id):
    api = "https://s.test/api"
    blog = "https://s.test/blog"
    crawl = result_of(
        page(ROOT),
        page(api, description="Sparse."),
        page(blog, description="Sparse too."),
        page(DOCS, description="Too sparse."),
        page(GUIDE, description="Also sparse."),
        *good_filler(8),
    )
    # Two batches, each publishing one valid description and dropping the other.
    # Sorted by URL the misses split into [api, blog] then [docs, guide].
    runner = StubRunner(
        [
            success(
                {api: "A valid generated description for the API reference page here now."},
                invalid=frozenset({blog}),
            ),
            success(
                {DOCS: "A valid generated description for the documentation page here now."},
                invalid=frozenset({GUIDE}),
            ),
        ]
    )
    result = await describe_pages(
        engine=engine,
        runner=runner,
        settings=settings(),
        crawl_result=crawl,
        classify_result=classify(crawl),
        site_id=site_id,
        job_id=1,
        batch_size=2,
    )
    assert blog in result.fallback_urls
    assert GUIDE in result.fallback_urls
    assert result.reasons == ("llm_failed",)


async def test_isolated_failure_falls_back_only_its_batch(engine, site_id):
    runner = StubRunner(
        [
            unavailable("llm_failed", halt_job=False),
            success({GUIDE: "Generated description for the guide page with sufficient length here."}),
        ]
    )
    result = await _run(engine, runner, site_id, batch_size=1)
    assert result.sources[DOCS] == "extracted"
    assert result.sources[GUIDE] == "llm"
    assert result.fallback_urls == frozenset({DOCS})
    assert result.reasons == ("llm_failed",)
    assert len(runner.operations) == 2


async def test_budget_hit_stops_remaining_batches(engine, site_id):
    runner = StubRunner([unavailable("budget_hit", halt_job=True)])
    result = await _run(engine, runner, site_id, batch_size=1)
    assert result.sources[DOCS] == "extracted"
    assert result.sources[GUIDE] == "extracted"
    assert result.fallback_urls == frozenset({DOCS, GUIDE})
    assert result.reasons == ("budget_hit",)
    # The second batch is never dispatched once the budget is hit.
    assert len(runner.operations) == 1


async def test_oversized_fallback_ships_a_whole_sentence(engine, site_id):
    # An oversized meta routes to the model, but a budget halt falls back to
    # the extracted text. That fallback ships the whole first sentence, never a
    # hard cut mid word.
    long_url = "https://s.test/long"
    oversized = "A full first sentence about the page. " + "Tail " * 60
    crawl = result_of(page(ROOT), page(long_url, description=oversized), *good_filler(9))
    runner = StubRunner([unavailable("budget_hit", halt_job=True)])
    result = await _run(engine, runner, site_id, crawl=crawl, batch_size=1)
    assert result.sources[long_url] == "extracted"
    assert long_url in result.fallback_urls
    assert result.descriptions[long_url] == "A full first sentence about the page."


# --- enhancement state ---


def test_full_state_all_needed_descriptions_resolved():
    assert enhancement_state(needed={DOCS}, fallback=set(), synthesis_valid=True) == "full"


def test_good_extracted_page_does_not_make_state_partial():
    assert enhancement_state(needed=set(), fallback=set(), synthesis_valid=True) == "full"


def test_partial_state_only_for_needed_fallback():
    assert enhancement_state(needed={DOCS}, fallback={DOCS}, synthesis_valid=True) == "partial"


def test_none_state_without_valid_synthesis():
    assert enhancement_state(needed=set(), fallback=set(), synthesis_valid=False) == "none"


# --- full enhancement orchestration ---


def _survivors(crawl, classified):
    decisions = classified.decisions
    keep = [p.url for p in crawl.pages if decisions[p.url].disposition == "keep"]
    optional = [p.url for p in crawl.pages if decisions[p.url].disposition == "optional"]
    return keep, optional


def cover_all(crawl, classified):
    keep, optional = _survivors(crawl, classified)
    sections = []
    if keep:
        sections.append(SynthesisSection(name="Pages", optional=False, urls=keep))
    if optional:
        sections.append(SynthesisSection(name="Optional", optional=True, urls=optional))
    return SynthesisResponse(
        site_name="Example Site", summary="A short summary of the example site.", sections=sections
    )


def synth_success(crawl, classified):
    return ModelSuccess(cover_all(crawl, classified), uuid4(), 1)


async def _enhance(engine, runner, site_id, *, crawl=None, **kw):
    crawl = crawl or needy_crawl()
    return await enhance(
        engine=engine,
        runner=runner,
        settings=settings(**kw),
        crawl_result=crawl,
        classify_result=classify(crawl),
        site_id=site_id,
        job_id=1,
    )


async def test_enhance_full_publishes_enhanced_candidate(engine, site_id):
    crawl = needy_crawl()
    classified = classify(crawl)
    runner = StubRunner(
        [
            success(
                {
                    DOCS: "Install and configure the package for a first project today.",
                    GUIDE: "Follow the guide from install to a first working project here.",
                }
            ),
            synth_success(crawl, classified),
        ]
    )
    result = await _enhance(engine, runner, site_id, crawl=crawl)
    assert result.candidate is not None
    assert result.candidate.enhancement_state == "full"
    assert result.candidate.degraded_reason is None
    assert result.reasons == ()
    assert result.candidate.text.startswith("# ")
    assert result.candidate.enhancement_detail == {
        "reasons": [],
        "provider": "openrouter",
        "describe": {
            "model": MODEL,
            "attempted": True,
            "needed": 2,
            "cache_hits": 0,
            "generated": 2,
            "fallback": 0,
        },
        "synthesize": {"model": "synth-m", "attempted": True, "succeeded": True},
    }


async def test_enhance_partial_when_a_needed_page_falls_back(engine, site_id):
    crawl = needy_crawl()
    classified = classify(crawl)
    runner = StubRunner(
        [
            success(
                {DOCS: "Install and configure the package for a first project today."},
                invalid=frozenset({GUIDE}),
            ),
            synth_success(crawl, classified),
        ]
    )
    result = await _enhance(engine, runner, site_id, crawl=crawl)
    assert result.candidate is not None
    assert result.candidate.enhancement_state == "partial"
    assert result.candidate.degraded_reason == "llm_failed"
    assert result.candidate.enhancement_detail["describe"]["fallback"] == 1
    assert result.candidate.description_sources[GUIDE] == "extracted"


async def test_enhance_none_when_synthesis_unavailable(engine, site_id):
    runner = StubRunner(
        [
            success(
                {
                    DOCS: "Install and configure the package for a first project today.",
                    GUIDE: "Follow the guide from install to a first working project here.",
                }
            ),
            unavailable("llm_failed", halt_job=False),
        ]
    )
    result = await _enhance(engine, runner, site_id)
    assert result.candidate is None
    assert "llm_failed" in result.reasons
    # The described pages are still cached for the next run.
    assert await cached(engine, DOCS) is not None


async def test_enhance_skips_synthesis_when_no_page_is_eligible(engine, site_id):
    # With no eligible page, synthesis can never satisfy exact set equality, so
    # it is never dispatched. A dispatch here would burn a call that always fails
    # to parse.
    crawl = result_of()
    runner = StubRunner([])  # raises if the runner is ever called
    result = await enhance(
        engine=engine,
        runner=runner,
        settings=settings(),
        crawl_result=crawl,
        classify_result=classify(crawl),
        site_id=site_id,
        job_id=1,
    )
    assert result.candidate is None
    assert runner.operations == []


async def test_enhance_skips_synthesis_after_a_describe_budget_halt(engine, site_id):
    runner = StubRunner([unavailable("budget_hit", halt_job=True)])
    result = await _enhance(engine, runner, site_id)
    assert result.candidate is None
    assert result.reasons == ("budget_hit",)
    # Describe halted, so synthesis is never dispatched.
    assert len(runner.operations) == 1


async def test_enhance_orders_reasons_by_precedence(engine, site_id):
    crawl = needy_crawl()
    crawl.truncated_pages = [DOCS]
    classified = classify(crawl)
    runner = StubRunner(
        [
            success(
                {DOCS: "Install and configure the package for a first project today."},
                invalid=frozenset({GUIDE}),
            ),
            synth_success(crawl, classified),
        ]
    )
    result = await _enhance(engine, runner, site_id, crawl=crawl)
    assert result.reasons == ("llm_failed", "truncated_content")
    assert result.candidate is not None
    assert result.candidate.degraded_reason == "llm_failed"


async def test_enhance_raises_render_invalid_for_a_bad_structure(engine, site_id):
    crawl = needy_crawl()
    classified = classify(crawl)
    keep, optional = _survivors(crawl, classified)
    assert len(keep) >= 2
    half = len(keep) // 2
    sections = [
        SynthesisSection(name="Docs", optional=False, urls=keep[:half]),
        SynthesisSection(name="Docs", optional=False, urls=keep[half:]),
    ]
    if optional:
        sections.append(SynthesisSection(name="Optional", optional=True, urls=optional))
    duplicate_names = ModelSuccess(
        SynthesisResponse(site_name="Example", summary="Duplicate section names.", sections=sections),
        uuid4(),
        1,
    )
    runner = StubRunner(
        [
            success(
                {
                    DOCS: "Install and configure the package for a first project today.",
                    GUIDE: "Follow the guide from install to a first working project here.",
                }
            ),
            duplicate_names,
        ]
    )
    with pytest.raises(RenderInvalid):
        await _enhance(engine, runner, site_id, crawl=crawl)


# --- detail builder ---


def _pass(**overrides) -> DescriptionPass:
    base = dict(
        descriptions={},
        sources={},
        needed_urls=frozenset(),
        cache_hits=0,
        generated_count=0,
        fallback_urls=frozenset(),
        reasons=(),
        halted=False,
    )
    base.update(overrides)
    return DescriptionPass(**base)


def test_detail_builder_attempted_but_failed_synthesis():
    detail = build_enhancement_detail(
        settings=settings(),
        reasons=("llm_failed",),
        describe=_pass(
            needed_urls=frozenset({DOCS, GUIDE}),
            cache_hits=1,
            generated_count=1,
            fallback_urls=frozenset({GUIDE}),
        ),
        describe_attempted=True,
        synthesize_attempted=True,
        synthesize_succeeded=False,
    )
    assert detail == {
        "reasons": ["llm_failed"],
        "provider": "openrouter",
        "describe": {
            "model": MODEL,
            "attempted": True,
            "needed": 2,
            "cache_hits": 1,
            "generated": 1,
            "fallback": 1,
        },
        "synthesize": {"model": "synth-m", "attempted": True, "succeeded": False},
    }


def test_detail_builder_canonicalizes_raw_reasons():
    # The builder is exported so integrations reuse it. Handed reasons in
    # encounter order with repeats, it stores them in publication precedence
    # with no duplicates, so a caller cannot drift from the contract.
    detail = build_enhancement_detail(
        settings=settings(),
        reasons=("llm_failed", "partial_crawl", "llm_failed", "budget_hit"),
        describe=_pass(),
        describe_attempted=True,
        synthesize_attempted=True,
        synthesize_succeeded=True,
    )
    assert detail["reasons"] == ["partial_crawl", "budget_hit", "llm_failed"]


def test_detail_builder_not_attempted_matches_partial_crawl_shape():
    detail = build_enhancement_detail(
        settings=settings(),
        reasons=("partial_crawl",),
        describe=_pass(),
        describe_attempted=False,
        synthesize_attempted=False,
        synthesize_succeeded=False,
    )
    assert detail == {
        "reasons": ["partial_crawl"],
        "provider": None,
        "describe": {
            "model": None,
            "attempted": False,
            "needed": 0,
            "cache_hits": 0,
            "generated": 0,
            "fallback": 0,
        },
        "synthesize": {"model": None, "attempted": False, "succeeded": False},
    }
