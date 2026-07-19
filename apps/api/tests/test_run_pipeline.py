from dataclasses import asdict

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from support import backdate, pages, versions
from test_classify import page as classify_page
from test_classify import result_of
from test_discover import routed_fetcher

from api import tasks
from api.config import Settings
from api.orm import Check, JobProgress, LlmCall, Page, Site, Version, utcnow
from api.store import close_run
from llmstxt_core.assemble import render
from llmstxt_core.classify import classify
from llmstxt_core.linter import validate_generated_output
from llmstxt_core.llm import DispatchFailure
from llmstxt_core.pipeline import (
    GENERATOR_VERSION,
    PIPELINE_VERSION,
    RenderInvalid,
    build_manifest,
)

ROOT = "https://site.test/"
SROOT = "https://s.test/"


# --- mock site over the fetcher transport seam ------------------------------

def html(title, links=""):
    body = (
        f"<html><head><title>{title}</title>"
        '<meta name="description" content="A clear description of this page, long enough to survive curation.">'
        f"</head><body><main><h1>{title}</h1>"
        "<p>This page carries several sentences of real content so extraction keeps it. "
        "The crawler renders it into an llms.txt entry with a title and a note.</p>"
        f"{links}</main></body></html>"
    )
    return httpx.Response(200, text=body, headers={"content-type": "text/html"})


def link(href):
    return f'<a href="{href}">more</a>'


def two_page_site():
    return {
        "site.test/": html("Home", link("/docs/intro")),
        "site.test/docs/intro": html("Intro Guide"),
    }


def use_site(monkeypatch, engine, routes):
    # run_pipeline builds its own engine and fetcher. Point the engine at the
    # test database and swap the fetcher for one driven by a mock transport
    # over the given routes.
    monkeypatch.setattr(tasks, "get_engine", lambda: engine)
    monkeypatch.setattr(tasks, "Fetcher", lambda limits: routed_fetcher(routes, limits))


class _StubJob:
    def __init__(self, job_id):
        self.id = job_id


class _StubContext:
    # run_pipeline reads only context.job.id, so a duck typed stand-in stands in
    # for the procrastinate context the worker would inject.
    def __init__(self, job_id=1):
        self.job = _StubJob(job_id)


async def run_task(site_id, *, job_id=1):
    await tasks.run_pipeline.func(_StubContext(job_id), site_id)


# --- db helpers -------------------------------------------------------------

async def new_site(engine, *, host="site.test", root_url=ROOT):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host=host, root_url=root_url)
            session.add(site)
        return site.id


async def last_check(engine, site_id):
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(Check).where(Check.site_id == site_id).order_by(Check.id.desc()).limit(1)
            )
        ).scalar_one()


async def progress_row(engine, site_id):
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(JobProgress).where(JobProgress.site_id == site_id)
            )
        ).scalar_one_or_none()


# --- tests ------------------------------------------------------------------

async def test_full_run_lands_version_one_with_pages(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())
    site_id = await new_site(engine)

    await run_task(site_id)

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1]
    assert rows[0].trigger == "initial"
    assert rows[0].rendered_text
    urls = {p.url for p in await pages(engine, site_id)}
    assert urls == {ROOT, "https://site.test/docs/intro"}
    assert (await last_check(engine, site_id)).outcome == "changed"


async def test_identical_recheck_publishes_nothing_but_refreshes_inventory(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())
    site_id = await new_site(engine)
    await run_task(site_id)
    first_seen = {p.url: p.last_seen_at for p in await pages(engine, site_id)}

    await backdate(engine, site_id)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1]
    later = {p.url: p.last_seen_at for p in await pages(engine, site_id)}
    assert all(later[url] > first_seen[url] for url in first_seen)
    assert (await last_check(engine, site_id)).outcome == "unchanged"


async def test_mutated_page_lands_version_two(engine, monkeypatch):
    routes = two_page_site()
    use_site(monkeypatch, engine, routes)
    site_id = await new_site(engine)
    await run_task(site_id)

    # Change the home title so the rendered file differs and the gate publishes.
    routes["site.test/"] = html("A Whole New Home", link("/docs/intro"))
    await backdate(engine, site_id)
    await run_task(site_id)

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].trigger == "scheduled"
    assert rows[1].rendered_text != rows[0].rendered_text


async def test_identity_drift_fails_and_preserves_state(engine, monkeypatch):
    routes = two_page_site()
    use_site(monkeypatch, engine, routes)
    site_id = await new_site(engine)
    await run_task(site_id)
    before = {(p.url, p.content_hash) for p in await pages(engine, site_id)}

    # The root now redirects to an unrelated host. The crawler adopts it, so the
    # run must fail on drift rather than publish that host's content.
    routes["site.test/"] = httpx.Response(301, headers={"location": "https://evil.test/"})
    routes["evil.test/"] = html("Impostor")
    await backdate(engine, site_id)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert {(p.url, p.content_hash) for p in await pages(engine, site_id)} == before
    check = await last_check(engine, site_id)
    assert check.outcome == "failed"
    assert check.reason == "identity_drift"
    assert check.detail["observed_host"] == "evil.test"
    row = await progress_row(engine, site_id)
    assert row is not None
    assert row.phase == "failed"


async def test_drift_within_registrable_domain_publishes(engine, monkeypatch):
    routes = two_page_site()
    use_site(monkeypatch, engine, routes)
    site_id = await new_site(engine)
    await run_task(site_id)

    # The owner moves the site onto app.site.test, the same registrable domain.
    # The crawl is trusted rather than failed for drift, so the run completes,
    # publishes a new version, and records the host it landed on.
    routes["site.test/"] = httpx.Response(301, headers={"location": "https://app.site.test/"})
    routes["app.site.test/"] = html("Home", link("/docs/intro"))
    routes["app.site.test/docs/intro"] = html("Intro Guide")
    await backdate(engine, site_id)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1, 2]
    check = await last_check(engine, site_id)
    assert check.outcome == "changed"
    assert check.detail["observed_host"] == "app.site.test"


async def test_crash_records_failed_internal(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())

    async def boom(*args, **kwargs):
        raise RuntimeError("crawl exploded")

    monkeypatch.setattr(tasks, "crawl", boom)
    site_id = await new_site(engine)

    await run_task(site_id)

    assert await versions(engine, site_id) == []
    check = await last_check(engine, site_id)
    assert check.outcome == "failed"
    assert check.reason == "internal"
    async with AsyncSession(engine) as session:
        site = await session.get(Site, site_id)
    assert site.next_check_at > utcnow()
    row = await progress_row(engine, site_id)
    assert row is not None
    assert row.phase == "failed"


async def test_pre_superseded_skips_the_crawl(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())
    site_id = await new_site(engine)
    await run_task(site_id)

    # A follower claims the job while next_check_at still sits in the future. A
    # version exists, so it must return without crawling.
    async def explode(*args, **kwargs):
        raise AssertionError("crawl ran for a superseded job")

    monkeypatch.setattr(tasks, "crawl", explode)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1]


# --- context aware generation: the zero spend fast path ---------------------

def configured_settings(**overrides):
    base = dict(
        llm_api_key="k",
        llm_describe_model="d",
        llm_synthesize_model="sy",
        llm_describe_input_micros_per_million=1,
        llm_describe_output_micros_per_million=1,
        llm_synthesize_input_micros_per_million=1,
        llm_synthesize_output_micros_per_million=1,
        llm_daily_budget_micros=1_000_000_000,
    )
    base.update(overrides)
    return Settings(**base)


def s_crawl():
    crawl = result_of(
        classify_page(SROOT),
        classify_page("https://s.test/docs"),
        classify_page("https://s.test/guide"),
        root_url=SROOT,
    )
    return crawl, classify(crawl)


def rehash_all(crawl, gen_hash):
    # Move every page's generation baseline without touching titles or
    # descriptions, so the render stays byte identical while the inputs read as
    # changed against a stored baseline.
    for page in crawl.pages:
        page.extract.generation_input_hash = gen_hash
    return crawl


def rehash(crawl, url, gen_hash):
    for page in crawl.pages:
        if page.url == url:
            page.extract.generation_input_hash = gen_hash
    return crawl


def needy_s_crawl():
    # Two sparse pages force describe to call the model, and good filler keeps the
    # curation floor quiet so they survive to reach it.
    pages = [
        classify_page(SROOT),
        classify_page("https://s.test/docs", meta="Too sparse."),
        classify_page("https://s.test/guide", meta="Also sparse."),
    ]
    pages += [
        classify_page(f"https://s.test/f/{i}", meta=f"Unique filler description number {i} with real detail.")
        for i in range(8)
    ]
    return result_of(*pages, root_url=SROOT)


class _AuthFailClient:
    # A configured client that always fails authentication, so enhancement writes
    # a failed call row without a live provider.
    async def dispatch(self, request, *, mode, include_reasoning_effort):
        return DispatchFailure("authentication", False, False, None, None, None, 5, mode)

    async def aclose(self):
        pass


async def seed_full_version(engine, crawl, classified, *, manifest=None, gen=GENERATOR_VERSION, pipe=PIPELINE_VERSION, state="full"):
    # Store a full enhanced version whose rendered text matches its manifest, so
    # a re-render on the fast path reproduces exactly the served bytes.
    built = build_manifest(crawl, classified) if manifest is None else manifest
    text = render(built) if manifest is None else "stored body"
    decisions = classified.decisions
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host="s.test", root_url=SROOT)
            session.add(site)
            await session.flush()
            site_id = site.id
            session.add(
                Version(
                    site_id=site_id, number=1, rendered_text=text,
                    render_manifest=asdict(built) if manifest is None else manifest,
                    trigger="initial", generator_version=gen, pipeline_version=pipe,
                    enhancement_state=state, enhancement_detail={"reasons": []},
                )
            )
            for page in crawl.pages:
                decision = decisions[page.url]
                extract = page.extract
                session.add(
                    Page(
                        site_id=site_id, url=page.url, title=extract.title,
                        meta_description=extract.meta_description, heading_outline=extract.headings,
                        truncated_text=extract.truncated_text, content_hash=extract.content_hash,
                        generation_input_hash=extract.generation_input_hash,
                        description=f"Model description for {page.url}", description_source="llm",
                        bucket=decision.bucket, curation_score=decision.score, disposition=decision.disposition,
                    )
                )
    return site_id, text


async def load_site(engine, site_id):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await session.get(Site, site_id)


async def llm_calls(engine):
    async with AsyncSession(engine) as session:
        return list((await session.execute(select(LlmCall))).scalars())


async def test_unchanged_full_site_reuses_manifest_without_model_calls(engine):
    crawl, classified = s_crawl()
    site_id, text = await seed_full_version(engine, crawl, classified)
    site = await load_site(engine, site_id)

    run = await tasks._evaluate(engine, configured_settings(), site, crawl, job_id=99)

    assert run.enhanced is not None
    assert run.enhanced.text == text
    assert run.enhanced.enhancement_state == "full"
    # A reuse never touches the provider, so no call rows exist even though the
    # provider is configured with a budget.
    assert await llm_calls(engine) == []


async def test_generator_bump_reuses_stored_manifest(engine):
    crawl, classified = s_crawl()
    site_id, text = await seed_full_version(engine, crawl, classified, gen="gen-0")
    site = await load_site(engine, site_id)

    run = await tasks._evaluate(engine, configured_settings(), site, crawl, job_id=99)

    assert run.enhanced is not None
    assert run.enhanced.text == text
    assert await llm_calls(engine) == []


async def test_partial_current_is_not_reused(engine):
    crawl, classified = s_crawl()
    site_id, _ = await seed_full_version(engine, crawl, classified, state="partial")
    site = await load_site(engine, site_id)

    # A partial current artifact must retry enhancement. With no provider
    # configured, the retry lands on deterministic fallback rather than a reuse.
    run = await tasks._evaluate(engine, Settings(), site, crawl, job_id=99)

    assert run.enhanced is None


async def test_pipeline_bump_is_not_reused(engine):
    crawl, classified = s_crawl()
    site_id, _ = await seed_full_version(engine, crawl, classified, pipe="pipe-0")
    site = await load_site(engine, site_id)

    run = await tasks._evaluate(engine, Settings(), site, crawl, job_id=99)

    assert run.enhanced is None


async def test_invalid_stored_manifest_falls_through_to_enhancement(engine):
    crawl, classified = s_crawl()
    site_id, _ = await seed_full_version(engine, crawl, classified, manifest={"bad": "shape"})
    site = await load_site(engine, site_id)

    run = await tasks._evaluate(engine, Settings(), site, crawl, job_id=99)

    assert run.enhanced is None


async def test_single_changed_input_hash_takes_full_path(engine):
    crawl, classified = s_crawl()
    site_id, _ = await seed_full_version(engine, crawl, classified)
    site = await load_site(engine, site_id)

    # One page's generation input moved, so the inputs no longer match the stored
    # baseline. A near miss must regenerate rather than reuse the manifest. With no
    # provider the full path yields no enhanced candidate, unlike a reuse.
    changed, _ = s_crawl()
    rehash(changed, "https://s.test/docs", "changed-hash")
    run = await tasks._evaluate(engine, Settings(), site, changed, job_id=99)

    assert run.enhanced is None
    assert await llm_calls(engine) == []


async def test_reuse_render_failure_falls_through_to_enhancement(engine, monkeypatch):
    crawl, classified = s_crawl()
    site_id, _ = await seed_full_version(engine, crawl, classified)
    site = await load_site(engine, site_id)

    # Simulate a renderer change that no longer validates the stored manifest. The
    # reuse path must fall through to full regeneration rather than fail the job.
    def invalid_render(manifest):
        raise RenderInvalid(validate_generated_output(""))

    monkeypatch.setattr(tasks, "render_validated", invalid_render)

    run = await tasks._evaluate(engine, Settings(), site, crawl, job_id=99)

    assert run.enhanced is None
    assert await llm_calls(engine) == []


async def test_held_upgrade_baseline_forces_next_run_to_regenerate(engine):
    # Publish a full version from inputs A, hold it on inputs B with a byte
    # identical render and no provider, then run the identical B crawl again. The
    # preserved A baseline must make B read as changed, so the run regenerates
    # instead of reusing the stale A version.
    crawl_a, classified = s_crawl()
    site_id, _ = await seed_full_version(engine, crawl_a, classified)

    crawl_b, _ = s_crawl()
    rehash_all(crawl_b, "b")
    await backdate(engine, site_id)
    site = await load_site(engine, site_id)
    run_b = await tasks._evaluate(engine, Settings(), site, crawl_b, job_id=2)
    await close_run(engine, site_id, run_b, started_at=utcnow())
    assert [v.number for v in await versions(engine, site_id)] == [1]

    site = await load_site(engine, site_id)
    run_c = await tasks._evaluate(engine, Settings(), site, crawl_b, job_id=3)
    # A reuse would return the stored full candidate. The preserved baseline sends
    # the run down the full path instead, which yields nothing without a provider.
    assert run_c.enhanced is None


async def test_enhancement_call_rows_carry_the_queue_job_id(engine, monkeypatch):
    # The job id the queue assigns must thread through to every model call the run
    # records, so a run's spend stays attributable to it.
    crawl = needy_s_crawl()
    site_id = await new_site(engine, host="s.test", root_url=SROOT)
    monkeypatch.setattr(tasks, "LLMClient", lambda *args, **kwargs: _AuthFailClient())
    site = await load_site(engine, site_id)

    run = await tasks._evaluate(engine, configured_settings(), site, crawl, job_id=4242)

    assert run.enhanced is None
    rows = await llm_calls(engine)
    assert rows
    assert {row.job_id for row in rows} == {4242}


async def test_submit_then_run_then_recheck_end_to_end(engine, monkeypatch):
    # The whole slice in one test: submit lands a row and queues the first run,
    # the run publishes version 1, an unchanged recheck publishes nothing, and a
    # mutated recheck publishes version 2.
    from test_sites_api import api_client, ok_probe

    routes = two_page_site()
    async with api_client(engine, probe=ok_probe(final=ROOT)) as client:
        response = await client.post("/api/sites", json={"url": "https://site.test"})
        assert response.status_code == 201

    # The worker would fetch the queued job and run it. Run it inline over the
    # mock transport instead, which is all the task needs given the site id.
    use_site(monkeypatch, engine, routes)
    async with AsyncSession(engine) as session:
        site_id = (
            await session.execute(select(Site.id).where(Site.host == "site.test"))
        ).scalar_one()

    await run_task(site_id)
    assert [v.number for v in await versions(engine, site_id)] == [1]

    await backdate(engine, site_id)
    await run_task(site_id)
    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert (await last_check(engine, site_id)).outcome == "unchanged"

    routes["site.test/"] = html("A Whole New Home", link("/docs/intro"))
    await backdate(engine, site_id)
    await run_task(site_id)

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].rendered_text != rows[0].rendered_text

    # job_progress phase differs from check.outcome: a clean publish with no
    # reason lands here as succeeded, not degraded.
    row = await progress_row(engine, site_id)
    assert row is not None
    assert row.phase == "succeeded"
