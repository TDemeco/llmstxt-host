import logging
from datetime import timedelta
from urllib.parse import urlsplit

import procrastinate
import sqlalchemy.exc
from procrastinate import JobContext, RetryStrategy, exceptions, jobs
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api.config import Settings
from api.db import get_engine
from api.orm import JobProgress, Site, Version, utcnow
from api.progress import JOB_RETENTION_HOURS, ProgressWriter
from api.store import RunResult, canonical_host, close_run
from llmstxt_core.assemble import render
from llmstxt_core.classify import classify
from llmstxt_core.discover import CrawlResult, crawl, same_registrable_domain
from llmstxt_core.fetch import CrawlLimits, Fetcher
from llmstxt_core.linter import validate_generated_output
from llmstxt_core.pipeline import build_manifest, outcome_of

logger = logging.getLogger(__name__)

# How often the scheduler wakes to defer due sites. A code constant, not an env
# knob: a cron string in the environment is failure surface with no use case.
SCHEDULER_CRON = "*/15 * * * *"

app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=Settings().database_url)
)


async def defer_run_pipeline(app: procrastinate.App, site_id: int) -> bool:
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
        await run_pipeline.configure(lock=lock, queueing_lock=lock).defer_async(site_id=site_id)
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
async def run_pipeline(context: JobContext, site_id: int) -> None:
    """Crawl one site, render its llms.txt, and close the run out into a
    version, an inventory refresh, and a check row. Every ending, success or
    failure, lands through close_run so the schedule always advances, and the
    progress writer mirrors each phase into the job_progress row along the
    way."""
    engine = get_engine()
    site = await _load_site(engine, site_id)
    if site is None:
        return
    if await _pre_superseded(engine, site):
        return
    started = utcnow()
    settings = Settings()
    limits = CrawlLimits(page_cap=settings.page_cap)
    assert context.job.id is not None  # a running job always carries its id
    writer = ProgressWriter(engine, context.job.id, site_id, settings.page_cap)
    await writer.begin()
    try:
        fetcher = Fetcher(limits)
        try:
            crawl_result = await crawl(
                site.root_url, limits, fetcher=fetcher, on_progress=writer.on_progress
            )
        finally:
            await fetcher.aclose()
        await writer.mark("assembling")
        run = _evaluate(site, crawl_result)
    except Exception:
        logger.exception("run_pipeline crashed for site %s", site_id)
        run = RunResult("failed", "internal", "", None, None, None, None)
    await writer.mark("finishing")
    result = await close_run(engine, site_id, run, started_at=started)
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


def _evaluate(site: Site, crawl_result: CrawlResult) -> RunResult:
    """Turn a finished crawl into the RunResult close_run persists. Three
    checks run in order, each able to return early: drift, crawl outcome,
    then render."""
    site_host = canonical_host(site.host)
    observed = canonical_host(urlsplit(crawl_result.root_url).hostname or "")
    drift = observed if observed != site_host else None

    # The crawler adopts a redirect target as its scope, so a site now pointing
    # at an unrelated registrable domain would otherwise publish that domain's
    # content under the old key. A move within the same registrable domain, an
    # owner restructuring example.com onto app.example.com, stays trusted.
    if not same_registrable_domain(observed, site_host):
        return RunResult("failed", "identity_drift", "", None, None, None, observed)

    crawl_ending = outcome_of(crawl_result, None)
    if crawl_ending is not None:
        # An empty crawl would crash build_manifest, which assumes a home page,
        # so return that failure before the render runs.
        outcome, reason = crawl_ending
        return RunResult(outcome, reason, "", None, None, None, drift)

    classify_result = classify(crawl_result)
    manifest = build_manifest(crawl_result, classify_result)
    text = render(manifest)
    report = validate_generated_output(text)
    ending = outcome_of(crawl_result, report)
    assert ending is not None  # a real report always maps to a terminal outcome
    outcome, reason = ending
    return RunResult(outcome, reason, text, manifest, crawl_result, classify_result, drift)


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
