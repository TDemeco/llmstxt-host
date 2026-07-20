import logging
from datetime import timedelta
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import procrastinate
import sqlalchemy.exc
from procrastinate import JobContext, RetryStrategy, exceptions, jobs
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api.config import Settings
from api.db import get_engine
from api.enhancement import (
    DegradedReason,
    DescriptionPass,
    RenderCandidate,
    Source,
    build_enhancement_detail,
    enhance,
    unattempted_enhancement_detail,
)
from api.llm_runner import LLMRunner
from api.orm import JobProgress, Site, Version, utcnow
from api.progress import JOB_RETENTION_HOURS, ProgressWriter
from api.replay import load_replay_fetcher
from api.store import (
    GenerationBaseline,
    RunResult,
    canonical_host,
    close_run,
    episode_active,
    load_generation_baseline,
)
from llmstxt_core.assemble import render
from llmstxt_core.classify import ClassifyResult, classify
from llmstxt_core.describe import DESCRIPTION_MAX_CHARS, sentence_note
from llmstxt_core.discover import CrawlResult, crawl, same_registrable_domain
from llmstxt_core.fetch import CrawlLimits, Fetcher
from llmstxt_core.linter import validate_generated_output
from llmstxt_core.llm import LLMClient
from llmstxt_core.pipeline import (
    PIPELINE_VERSION,
    RenderInvalid,
    build_manifest,
    manifest_from_dict,
    outcome_of,
    render_validated,
)

logger = logging.getLogger(__name__)

# How often the scheduler wakes to defer due sites. A code constant, not an env
# knob: a cron string in the environment is failure surface with no use case.
SCHEDULER_CRON = "*/15 * * * *"

app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=Settings().database_url)
)


async def defer_run_pipeline(
    app: procrastinate.App,
    site_id: int,
    trigger: Literal["manual"] | None = None,
) -> bool:
    """One queued and one running job per site, at most. The queueing lock
    rejects queued twins (AlreadyEnqueued), the execution lock serializes
    running ones, and the doing check keeps redundant followers rare while
    a run is in flight. No check for whether the site needs a run comes
    first: the queueing lock already answers that atomically, and a query
    up front would just race it."""
    lock = f"site:{site_id}"
    if list(await app.job_manager.list_jobs_async(task="run_pipeline", lock=lock, status="doing")):
        return False
    try:
        configured = run_pipeline.configure(lock=lock, queueing_lock=lock)
        if trigger is None:
            await configured.defer_async(site_id=site_id)
        else:
            await configured.defer_async(site_id=site_id, trigger=trigger)
    except exceptions.AlreadyEnqueued:
        return False
    return True


@app.task(
    name="run_pipeline",
    pass_context=True,
    retry=RetryStrategy(
        max_attempts=1,
        retry_exceptions=(sqlalchemy.exc.OperationalError, sqlalchemy.exc.InterfaceError),
    ),
)
async def run_pipeline(
    context: JobContext,
    site_id: int,
    trigger: Literal["manual"] | None = None,
) -> None:
    """Crawl one site, render its llms.txt, enhance it when a model is
    configured, and close the run out into a version, an inventory refresh, and
    a check row. Every ending, success or failure, lands through close_run so the
    schedule always advances. The job identifier threads through so every model
    call this run makes is attributable to it, and the progress writer mirrors
    each phase into the job_progress row along the way."""
    engine = get_engine()
    site = await _load_site(engine, site_id)
    if site is None:
        return
    if await _pre_superseded(engine, site):
        return
    started = utcnow()
    assert context.job is not None and context.job.id is not None
    job_id = context.job.id
    settings = Settings()
    # The describe text bound is the fetch truncation ceiling too, so a page's
    # stored text and the text sent to the model come from one cut.
    limits = CrawlLimits(page_cap=settings.page_cap, truncate_chars=settings.llm_describe_text_chars)
    writer = ProgressWriter(engine, job_id, site_id, settings.page_cap)
    await writer.begin()
    try:
        # A walkthrough stack replays a recorded crawl from disk instead of
        # reaching the network. Only the fetcher changes: progress still threads
        # through the same crawl call, so the stepper advances either way.
        if settings.fetcher_replay_dir:
            fetcher = load_replay_fetcher(settings.fetcher_replay_dir, limits)
        else:
            fetcher = Fetcher(limits)
        try:
            crawl_result = await crawl(
                site.root_url, limits, fetcher=fetcher, on_progress=writer.on_progress
            )
        finally:
            await fetcher.aclose()
        await writer.mark("assembling")
        run = await _evaluate(engine, settings, site, crawl_result, job_id)
    except Exception:
        logger.exception("run_pipeline crashed for site %s", site_id)
        run = _failed_run("failed", "internal", job_id, None)
    await writer.mark("finishing")
    result = await close_run(
        engine,
        site_id,
        run,
        started_at=started,
        settings=settings,
        trigger_override=trigger,
    )
    await writer.terminal(result)


async def _load_site(engine: AsyncEngine, site_id: int) -> Site | None:
    # A plain SELECT with no lock: the crawl that follows runs for minutes and
    # must not hold a row lock across it. close_run takes the lock at the end.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return (
            await session.execute(select(Site).where(Site.id == site_id))
        ).scalar_one_or_none()


async def _pre_superseded(engine: AsyncEngine, site: Site) -> bool:
    # Another job already completed this cycle when a version exists and the
    # schedule has moved into the future. Skip the crawl rather than burn it on
    # a run close_run would discard under the lock anyway.
    if site.next_check_at <= utcnow():
        return False
    async with AsyncSession(engine) as session:
        version = (
            await session.execute(
                select(Version.id).where(Version.site_id == site.id).limit(1)
            )
        ).first()
    return version is not None


def _failed_run(
    outcome: str,
    reason: str | None,
    job_id: int,
    observed_host: str | None,
    crawl_result: CrawlResult | None = None,
) -> RunResult:
    """A run that carries no candidate: a crash, drift, or a crawl that never
    produced a publishable file.

    A failure that happened after a complete crawl carries that crawl, so any
    permanent losses it observed still reach the check detail. Crash paths, which
    hold no trustworthy crawl, keep None.
    """
    return RunResult(
        outcome=outcome,
        reason=reason,
        deterministic=None,
        enhanced=None,
        crawl_result=crawl_result,
        classify_result=None,
        observed_host=observed_host,
        job_id=job_id,
        generation_changed=False,
        inventory_descriptions={},
        inventory_description_sources={},
    )


def _extracted_descriptions(
    crawl_result: CrawlResult, classify_result: ClassifyResult
) -> tuple[dict[str, str], dict[str, Source]]:
    # The deterministic candidate ships every surviving page's extracted meta
    # description, bounded the same way the model path bounds its output, so
    # the inventory reads the same regardless of which one ran. This is also
    # the inventory map when the model is unavailable. The full raw text stays
    # in pages.meta_description, so nothing is lost.
    decisions = classify_result.decisions
    descriptions: dict[str, str] = {}
    sources: dict[str, Source] = {}
    for page in crawl_result.pages:
        if decisions[page.url].disposition in ("keep", "optional"):
            descriptions[page.url] = sentence_note(page.extract.meta_description, DESCRIPTION_MAX_CHARS)
            sources[page.url] = "extracted"
    return descriptions, sources


_EMPTY_PASS = DescriptionPass(
    descriptions={},
    sources={},
    needed_urls=frozenset(),
    cache_hits=0,
    generated_count=0,
    fallback_urls=frozenset(),
    reasons=(),
    provider_halted=False,
)


def _base_reasons(truncated: bool) -> tuple[DegradedReason, ...]:
    return ("truncated_content",) if truncated else ()


def _primary(detail: dict[str, Any]) -> DegradedReason | None:
    reasons = detail["reasons"]
    return reasons[0] if reasons else None


def _can_reuse(baseline: GenerationBaseline, generation_changed: bool, holding: bool) -> bool:
    # A fully enhanced current version whose generation inputs and pipeline
    # version are unchanged needs no model work: only the renderer can differ,
    # and re-rendering the stored manifest covers a generator bump. A held site
    # is the exception: it must keep calling the model every cycle so a recovered
    # provider ends the hold, rather than reusing the version it is holding as
    # maybe stale.
    current = baseline.current_version
    return (
        current is not None
        and current.enhancement_state == "full"
        and current.pipeline_version == PIPELINE_VERSION
        and not generation_changed
        and not holding
    )


def _reuse_candidate(baseline: GenerationBaseline) -> RenderCandidate | None:
    current = baseline.current_version
    assert current is not None  # guarded by _can_reuse
    try:
        manifest = manifest_from_dict(current.render_manifest)
        text = render_validated(manifest)
    except (ValueError, RenderInvalid):
        # A stored manifest is historical data. A schema mismatch, or a renderer
        # change that no longer validates old output, falls through to full
        # regeneration rather than failing every future run for the site.
        return None
    return RenderCandidate(
        text=text,
        manifest=manifest,
        enhancement_state="full",
        enhancement_detail=current.enhancement_detail,
        degraded_reason=cast("DegradedReason | None", current.degraded_reason),
        descriptions=baseline.descriptions,
        description_sources=baseline.description_sources,
    )


async def _run_enhancement(
    engine: AsyncEngine,
    settings: Settings,
    crawl_result: CrawlResult,
    classify_result: ClassifyResult,
    site_id: int,
    job_id: int,
    baseline: GenerationBaseline,
    generation_changed: bool,
    holding: bool,
    truncated: bool,
) -> tuple[RenderCandidate | None, dict[str, Any], bool]:
    """Produce the enhanced candidate for a complete crawl, or None with the
    deterministic fallback's enhancement detail.

    Three paths: reuse a stored full manifest with no model call (never while a
    hold is active, so a recovered provider can end it), skip straight to
    fallback when no provider is configured, or run describe and synthesize
    through the runner. Only internal faults escape. Expected provider and
    budget outcomes come back as a None candidate.

    The third return value is True only on the reuse path, so the closeout can
    tell a re-rendered stored manifest from a fresh synthesis.
    """
    reuse = _reuse_candidate(baseline) if _can_reuse(baseline, generation_changed, holding) else None
    if reuse is not None:
        return reuse, build_enhancement_detail(
            settings=settings,
            reasons=_base_reasons(truncated),
            describe=_EMPTY_PASS,
            describe_attempted=False,
            synthesize_attempted=False,
            synthesize_succeeded=False,
        ), True

    if not settings.llm_configured:
        # No key, models, or rates means no safe spend estimate, so enhancement
        # is unavailable and the run falls back with an llm_failed reason and no
        # call row.
        unconfigured: tuple[DegradedReason, ...] = (*_base_reasons(truncated), "llm_failed")
        return None, build_enhancement_detail(
            settings=settings,
            reasons=unconfigured,
            describe=_EMPTY_PASS,
            describe_attempted=False,
            synthesize_attempted=False,
            synthesize_succeeded=False,
        ), False

    client = LLMClient(settings.llm_base_url, settings.llm_api_key)
    try:
        runner = LLMRunner(engine, client, settings)
        result = await enhance(
            engine=engine,
            runner=runner,
            settings=settings,
            crawl_result=crawl_result,
            classify_result=classify_result,
            site_id=site_id,
            job_id=job_id,
        )
    finally:
        await client.aclose()

    describe = result.describe
    detail = build_enhancement_detail(
        settings=settings,
        reasons=result.reasons,
        describe=describe,
        describe_attempted=bool(describe.needed_urls),
        synthesize_attempted=result.synthesize_attempted,
        synthesize_succeeded=result.candidate is not None,
    )
    return result.candidate, detail, False


async def _evaluate(
    engine: AsyncEngine,
    settings: Settings,
    site: Site,
    crawl_result: CrawlResult,
    job_id: int,
) -> RunResult:
    """Turn a finished crawl into the RunResult close_run persists.

    Drift, hard crawl failure, and an invalid deterministic render each return
    early with no candidate. A partial crawl skips model work. A complete crawl
    builds the deterministic candidate, then enhances it, and hands both to the
    closeout for the publication decision.
    """
    site_host = canonical_host(site.host)
    observed = canonical_host(urlsplit(crawl_result.root_url).hostname or "")
    drift = observed if observed != site_host else None

    # The crawler adopts a redirect target as its scope, so a site now pointing
    # at an unrelated registrable domain would otherwise publish that domain's
    # content under the old key. A move within the same registrable domain, an
    # owner restructuring example.com onto app.example.com, stays trusted.
    if not same_registrable_domain(observed, site_host):
        return _failed_run("failed", "identity_drift", job_id, observed, crawl_result=crawl_result)

    crawl_ending = outcome_of(crawl_result, None)
    if crawl_ending is not None:
        # An empty crawl would crash build_manifest, which assumes a home page,
        # so return that failure before the render runs.
        outcome, reason = crawl_ending
        return _failed_run(outcome, reason, job_id, drift)

    classify_result = classify(crawl_result)
    manifest = build_manifest(crawl_result, classify_result)
    text = render(manifest)
    report = validate_generated_output(text)
    ending = outcome_of(crawl_result, report)
    assert ending is not None  # a real report always maps to a terminal outcome
    outcome, reason = ending
    if outcome == "render_invalid":
        return _failed_run("render_invalid", None, job_id, drift, crawl_result=crawl_result)

    baseline = await load_generation_baseline(engine, site.id)
    fresh_hashes = {page.url: page.extract.generation_input_hash for page in crawl_result.pages}
    generation_changed = fresh_hashes != baseline.generation_hashes
    extracted, extracted_sources = _extracted_descriptions(crawl_result, classify_result)

    if reason == "partial_crawl":
        # A partial crawl skips enhancement: an incomplete inventory is an unsafe
        # base for a synthesized structure. It publishes deterministic first
        # output or holds an existing artifact under the closeout rules.
        deterministic = RenderCandidate(
            text=text,
            manifest=manifest,
            enhancement_state="none",
            enhancement_detail=unattempted_enhancement_detail("partial_crawl"),
            degraded_reason="partial_crawl",
            descriptions=extracted,
            description_sources=extracted_sources,
        )
        return RunResult(
            outcome, reason, deterministic, None, crawl_result, classify_result, drift,
            job_id, generation_changed, extracted, extracted_sources,
        )

    truncated = bool(crawl_result.truncated_pages)
    holding = await episode_active(engine, site.id)
    enhanced, det_detail, from_reuse = await _run_enhancement(
        engine, settings, crawl_result, classify_result, site.id, job_id,
        baseline, generation_changed, holding, truncated,
    )
    deterministic = RenderCandidate(
        text=text,
        manifest=manifest,
        enhancement_state="none",
        enhancement_detail=det_detail,
        degraded_reason=_primary(det_detail),
        descriptions=extracted,
        description_sources=extracted_sources,
    )
    if enhanced is not None:
        inventory_descriptions = enhanced.descriptions
        inventory_sources = enhanced.description_sources
    else:
        inventory_descriptions = extracted
        inventory_sources = extracted_sources
    return RunResult(
        outcome, reason, deterministic, enhanced, crawl_result, classify_result, drift,
        job_id, generation_changed, inventory_descriptions, inventory_sources,
        enhanced_from_reuse=from_reuse,
    )


@app.periodic(cron="*/10 * * * *")
@app.task(queueing_lock="retry_stalled_jobs", pass_context=True)
async def retry_stalled_jobs(context: JobContext, timestamp: int) -> None:
    """A job whose worker died stays stuck as running forever. Workers
    heartbeat while alive, so a silent heartbeat means the job needs to go
    back in the queue."""
    manager = context.app.job_manager
    for job in await manager.get_stalled_jobs():
        try:
            await manager.retry_job(job)
        except exceptions.UniqueViolation:
            # A queued twin holds this job's queueing lock, so the retry can
            # never succeed and the twin can never run while this corpse
            # holds the execution lock. Failing the corpse frees the twin,
            # which is the retry this job wanted anyway. This depends on
            # procrastinate's retry_job raising UniqueViolation for exactly
            # that case, a contract worth naming since nothing else here
            # would catch a change to it.
            try:
                await manager.finish_job(job, jobs.Status.FAILED, delete_job=False)
            except Exception:
                # If even failing the corpse blows up, log it and move on so one
                # wedged job cannot starve the rest of the sweep.
                logger.exception("could not fail wedged stalled job %s", job.id)
        except Exception:
            logger.exception("could not retry stalled job %s", job.id)


# Finished queue jobs and the progress rows they wrote age out on the same
# window, so both clear together. The window lives in api.progress next to the
# writer that stamps those rows.


@app.periodic(cron="30 3 * * *")
@app.task(queueing_lock="remove_old_jobs", pass_context=True)
async def remove_old_jobs(context: JobContext, timestamp: int) -> None:
    """Finished jobs are table rows and nothing deletes them by default, and the
    progress rows those jobs wrote outlive them, so sweep both."""
    await context.app.job_manager.delete_old_jobs(
        nb_hours=JOB_RETENTION_HOURS,
        include_failed=True,
        include_cancelled=True,
        include_aborted=True,
    )
    await _sweep_progress(get_engine())


async def _sweep_progress(engine: AsyncEngine) -> None:
    # Its own short transaction after the queue delete, so a slow delete here
    # never holds a lock across the queue sweep. func.now() is the database
    # clock, matching how the rows are stamped.
    async with AsyncSession(engine) as session:
        async with session.begin():
            cutoff = func.now() - timedelta(hours=JOB_RETENTION_HOURS)
            await session.execute(delete(JobProgress).where(JobProgress.updated_at < cutoff))


@app.periodic(cron=SCHEDULER_CRON)
@app.task(queueing_lock="schedule_due_sites", pass_context=True)
async def schedule_due_sites(context: JobContext, timestamp: int) -> None:
    """Defer every tracked site whose recheck has come due, most overdue first,
    bounded by the room left under the pending job cap.

    The tick holds a queueing lock only and never an execution lock: a worker
    dying mid-tick must not wedge every later tick behind its corpse until the
    stalled sweep clears it, freezing all monitoring meanwhile. Overlapping
    ticks stay harmless because both defer paths are admission checked and lock
    guarded: a site holds at most one queued job plus one running job, and the
    execution lock keeps those two from running at the same time. A queued
    follower behind a running job is the rare case the locks allow, not a
    duplicate run."""
    settings = Settings()
    manager = context.app.job_manager
    active = [
        job
        for status in ("todo", "doing")
        for job in await manager.list_jobs_async(task="run_pipeline", status=status)
    ]
    overdue_total = await _count_due(get_engine())
    headroom = settings.max_pending_jobs - len(active)
    if headroom <= 0:
        # Saturation degrades freshness instead of growing the queue: the due
        # sites simply surface again on a later tick once the queue drains.
        logger.info(
            "scheduler: at capacity, %s overdue, 0 deferred, %s active, cap %s",
            overdue_total,
            len(active),
            settings.max_pending_jobs,
        )
        return
    busy_locks = {job.lock for job in active}
    due = await _due_sites(get_engine(), exclude_locks=busy_locks, limit=headroom)
    deferred = 0
    for site_id in due:
        try:
            if await defer_run_pipeline(context.app, site_id):
                deferred += 1
        except Exception:
            logger.exception("scheduler: defer failed for site %s", site_id)
    logger.info(
        "scheduler: %s overdue, %s deferred, %s active, cap %s",
        overdue_total,
        deferred,
        len(active),
        settings.max_pending_jobs,
    )


async def _count_due(engine: AsyncEngine) -> int:
    # The backlog figure is deliberately uncapped. Capping it at headroom would
    # make a saturated queue read as healthy in the log line above.
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(func.count())
                .select_from(Site)
                .where(Site.next_check_at <= utcnow(), Site.status == "active")
            )
        ).scalar_one()


async def _due_sites(engine: AsyncEngine, *, exclude_locks: set[str | None], limit: int) -> list[int]:
    # Sites already holding an active job are dropped in the query, not deferred
    # and skipped, so a busy site never consumes a headroom slot.
    busy_ids = {
        int(lock.split(":", 1)[1])
        for lock in exclude_locks
        if lock and lock.startswith("site:")
    }
    stmt = (
        select(Site.id)
        .where(Site.next_check_at <= utcnow(), Site.status == "active")
        .order_by(Site.next_check_at.asc())
        .limit(limit)
    )
    if busy_ids:
        stmt = stmt.where(Site.id.not_in(busy_ids))
    async with AsyncSession(engine) as session:
        return list((await session.execute(stmt)).scalars())
