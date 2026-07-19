"""The public site endpoints: submit a URL, read a site's state, read its
current llms.txt.

Submit runs a probe through the fetcher that already guards against SSRF and
reads no body, to learn the canonical host a site lands on after redirects
before committing a row, then defers the run. The reads never touch the queue's outbound capacity,
so a cap that closes the door on new sites still lets an existing one be
inspected.
"""
import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal, cast, get_args
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api import tasks
from api.config import Settings
from api.db import get_engine
from api.orm import Check, JobProgress, Site, Version
from api.replay import load_replay_fetcher
from api.store import canonical_host
from llmstxt_core.fetch import CrawlLimits, Fetcher, FetchFailure, ProbeResult

router = APIRouter()


# Response Models

class SubmitRequest(BaseModel):
    url: str


class SubmitAccepted(BaseModel):
    host: str
    action: Literal["created", "requeued", "in_progress", "tracked"]


class ApiError(BaseModel):
    reason: str
    message: str


class CheckInfo(BaseModel):
    outcome: str
    reason: str | None
    finished_at: datetime
    detail: dict[str, Any]


class VersionInfo(BaseModel):
    number: int
    created_at: datetime
    trigger: str
    generator_version: str
    degraded_reason: str | None


EnhancementReason = Literal["partial_crawl", "truncated_content", "budget_hit", "llm_failed"]


class EnhancementInfo(BaseModel):
    state: Literal["none", "partial", "full"]
    degraded_reasons: list[EnhancementReason]
    pipeline_version: str
    generated_at: datetime
    source_crawl_started_at: datetime


class UpdateInfo(BaseModel):
    # Today every site serves a current file with nothing waiting. The pending
    # form, for when a newer crawl cannot yet produce a valid enhanced update,
    # arrives with monitored hold handling.
    state: Literal["current"] = "current"
    pending_since: None = None
    next_retry_at: None = None
    reason: None = None


class SiteInfo(BaseModel):
    host: str
    root_url: str
    status: str
    check_interval_s: int
    next_check_at: datetime
    generation_state: Literal["queued", "running", "ready", "failed", "pending"]
    current_version: VersionInfo | None
    last_check: CheckInfo | None
    enhancement: EnhancementInfo | None
    update: UpdateInfo


# Dependency Seams
# Both are overridable through app.dependency_overrides so tests can hand the
# endpoints a stub fetcher and an engine pointed at a test database without
# patching imports.

def get_engine_dep() -> AsyncEngine:
    return get_engine()


def get_fetcher_factory() -> Callable[[], Fetcher]:
    # A probe reads no body, so one page and the deadline are all it needs.
    settings = Settings()
    limits = CrawlLimits(page_cap=1, crawl_deadline=settings.probe_deadline_s)
    if settings.fetcher_replay_dir:
        # The probe answers from the recording through a mock transport, so no
        # network path opens and the live address policy has nothing to check.
        replay_dir = settings.fetcher_replay_dir
        return lambda: load_replay_fetcher(replay_dir, limits)
    return lambda: Fetcher(limits)


# Error Handling

def _error(status: int, reason: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content=ApiError(reason=reason, message=message).model_dump())


_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {"model": ApiError},
    429: {"model": ApiError},
    502: {"model": ApiError},
    503: {"model": ApiError},
    504: {"model": ApiError},
}


# URL Validation

def _validate_url(raw: str) -> str | JSONResponse:
    """Turn a submitted URL into the origin root to probe, or an ApiError.

    Submitting a URL is submitting its host, so path, query, and fragment are
    dropped down to `/` before the probe. The four rejections here are the
    ones on the caller's side that the probe cannot report with a precise
    reason: it folds them all into one blocked kind, so the endpoint checks
    them itself.
    """
    text = raw.strip()
    scheme = urlsplit(text).scheme
    # urlsplit reads the label before a colon as the scheme, so "example.com:8080"
    # parses with scheme "example.com". A real scheme is one written "scheme://"
    # or a bare scheme with no authority, like mailto: or ftp:, whose name
    # carries no dot. A dotted label with no "//" is a host and port, so treat
    # it as schemeless and default to https.
    has_scheme = bool(scheme) and (text.startswith(scheme + "://") or "." not in scheme)
    if has_scheme:
        if scheme not in ("http", "https"):
            return _error(422, "unsupported_scheme", "Only http and https URLs can be tracked.")
    else:
        text = "https://" + text
    try:
        parsed = httpx.URL(text)
    except httpx.InvalidURL:
        return _error(422, "invalid_url", "The submitted value is not a URL.")
    if not parsed.host:
        return _error(422, "invalid_url", "The submitted URL has no host.")
    if parsed.username or parsed.password:
        return _error(422, "userinfo", "A URL with embedded credentials is not accepted.")
    port = parsed.port
    if port is not None and port not in (80, 443):
        return _error(422, "forbidden_port", f"Port {port} is not allowed.")
    return str(parsed.copy_with(raw_path=b"/", query=None, fragment=None))


# Probe Result Mapping

# Kinds a probe can hand back, mapped to a public reason and status. disallowed,
# body_cap, and encoding cannot occur on a probe that skips robots and never
# reads a body, so they fall through to the upstream arm below rather than crash.
_PROBE_KIND_MAP: dict[str, tuple[str, int]] = {
    "blocked": ("blocked_address", 422),
    "transport": ("upstream_unreachable", 502),
    "redirect": ("upstream_unreachable", 502),
    "deadline": ("probe_timeout", 504),
    "attempt_cap": ("probe_timeout", 504),
}

_PROBE_MESSAGES: dict[str, str] = {
    "blocked_address": "The origin resolved to an address that is not allowed.",
    "upstream_unreachable": "The origin could not be reached.",
    "probe_timeout": "The origin did not answer within the probe deadline.",
    "root_error": "The origin answered with an error status.",
}


def _probe_failure_error(failure: FetchFailure) -> JSONResponse:
    reason, status = _PROBE_KIND_MAP.get(failure.kind, ("upstream_unreachable", 502))
    return _error(status, reason, _PROBE_MESSAGES[reason])


def _probe_status_error(status_code: int) -> JSONResponse | None:
    # A 5xx root is an upstream failure, a 4xx root is the origin refusing:
    # tracking either would recheck a bad answer on every interval.
    if 500 <= status_code <= 599:
        return _error(502, "upstream_unreachable", _PROBE_MESSAGES["upstream_unreachable"])
    if 400 <= status_code <= 499:
        return _error(422, "root_error", _PROBE_MESSAGES["root_error"])
    return None


# API Endpoints

@router.post(
    "/api/sites",
    status_code=201,
    response_model=SubmitAccepted,
    responses={200: {"model": SubmitAccepted}, 202: {"model": SubmitAccepted}, **_ERROR_RESPONSES},
)
async def submit_site(
    payload: SubmitRequest,
    request: Request,
    response: Response,
    engine: AsyncEngine = Depends(get_engine_dep),
    make_fetcher: Callable[[], Fetcher] = Depends(get_fetcher_factory),
) -> SubmitAccepted | JSONResponse:
    origin = _validate_url(payload.url)
    if isinstance(origin, JSONResponse):
        return origin

    probe = await _run_probe(request, make_fetcher, origin)
    if isinstance(probe, JSONResponse):
        return probe
    status_error = _probe_status_error(probe.status)
    if status_error is not None:
        return status_error

    final = httpx.URL(probe.final_url)
    host = canonical_host(final.raw_host.decode("ascii"))
    root_url = str(final.copy_with(query=None, fragment=None))
    return await _upsert_and_defer(engine, response, host, root_url)


async def _run_probe(
    request: Request, make_fetcher: Callable[[], Fetcher], origin: str
) -> ProbeResult | JSONResponse:
    semaphore: asyncio.Semaphore = request.app.state.probe_semaphore
    # A full semaphore means every outbound slot is busy. Reject rather than
    # queue the submit behind the probes: on one event loop the locked() check
    # and the acquire below have no yield point between them when a slot is
    # free, so a caller that passes the check always gets the permit.
    if semaphore.locked():
        return _error(429, "at_capacity", "The service is at capacity, try again shortly.")
    await semaphore.acquire()
    try:
        fetcher = make_fetcher()
        try:
            result = await fetcher.probe(origin)
        finally:
            await fetcher.aclose()
    finally:
        semaphore.release()
    if isinstance(result, FetchFailure):
        return _probe_failure_error(result)
    return result


async def _upsert_and_defer(
    engine: AsyncEngine, response: Response, host: str, root_url: str
) -> SubmitAccepted | JSONResponse:
    settings = Settings()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        existing = (
            await session.execute(select(Site).where(Site.host == host))
        ).scalar_one_or_none()

        if existing is None:
            # Caps guard new admissions only. Both are best-effort: a couple of
            # concurrent submits can overshoot by a bounded handful.
            tracked = (await session.execute(select(func.count()).select_from(Site))).scalar_one()
            if tracked >= settings.max_tracked_sites:
                return _error(429, "at_capacity", "The tracked site limit is reached.")
            if await _active_jobs() >= settings.max_pending_jobs:
                return _error(429, "at_capacity", "The pending job limit is reached.")
            site = Site(host=host, root_url=root_url, check_interval_s=settings.check_interval_s)
            session.add(site)
            try:
                await session.commit()
            except IntegrityError:
                # A concurrent submit won the unique constraint. Fall through and
                # treat the row it created as the established site.
                await session.rollback()
                existing = (
                    await session.execute(select(Site).where(Site.host == host))
                ).scalar_one()
            else:
                deferred = await _defer(site.id)
                if isinstance(deferred, JSONResponse):
                    return deferred
                # False here means a scheduler tick claimed the job between the
                # commit and the defer, so the job exists and the create still
                # succeeded.
                response.status_code = 201
                response.headers["Location"] = f"/api/sites/{host}"
                return SubmitAccepted(host=host, action="created")

        has_version = (
            await session.execute(select(Version.id).where(Version.site_id == existing.id).limit(1))
        ).first() is not None

    if has_version:
        # An established site with a live file. Resubmit does not force a check right now.
        response.status_code = 200
        return SubmitAccepted(host=host, action="tracked")

    # A site with no version has a failed run or one still running its initial,
    # so defer it again. A job already queued or running for this site
    # collapses to in_progress without touching the cap: no new work is
    # admitted, so the cap cannot block it. Only a defer that would enqueue a
    # fresh job is guarded, so the cap is checked after looking at this site
    # and before the defer.
    if await _site_has_active_job(existing.id):
        response.status_code = 200
        return SubmitAccepted(host=host, action="in_progress")
    if await _active_jobs() >= settings.max_pending_jobs:
        return _error(429, "at_capacity", "The pending job limit is reached.")
    deferred = await _defer(existing.id)
    if isinstance(deferred, JSONResponse):
        return deferred
    if deferred:
        response.status_code = 202
        return SubmitAccepted(host=host, action="requeued")
    response.status_code = 200
    return SubmitAccepted(host=host, action="in_progress")


async def _defer(site_id: int) -> bool | JSONResponse:
    # The row is committed already, so a queue that cannot take the job leaves a
    # site that is due now for the scheduler to heal on its next tick.
    try:
        return await tasks.defer_run_pipeline(tasks.app, site_id)
    except Exception:
        return _error(503, "queue_unavailable", "The job queue is unavailable, the site will be retried.")


async def _active_jobs() -> int:
    manager = tasks.app.job_manager
    todo = await manager.list_jobs_async(task="run_pipeline", status="todo")
    doing = await manager.list_jobs_async(task="run_pipeline", status="doing")
    return len(list(todo)) + len(list(doing))


async def _site_has_active_job(site_id: int) -> bool:
    lock = f"site:{site_id}"
    manager = tasks.app.job_manager
    todo = await manager.list_jobs_async(task="run_pipeline", lock=lock, status="todo")
    doing = await manager.list_jobs_async(task="run_pipeline", lock=lock, status="doing")
    return bool(list(todo) or list(doing))


@router.get(
    "/api/sites/{host}",
    response_model=SiteInfo,
    responses={404: {"model": ApiError}},
)
async def get_site(
    host: str,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> SiteInfo | JSONResponse:
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        site = (await session.execute(select(Site).where(Site.host == key))).scalar_one_or_none()
        if site is None:
            return _error(404, "not_found", "No site is tracked under that host.")
        version = (
            await session.execute(
                select(Version)
                .where(Version.site_id == site.id)
                .order_by(Version.number.desc())
                .limit(1)
            )
        ).scalars().first()
        last_check = (
            await session.execute(
                select(Check)
                .where(Check.site_id == site.id)
                .order_by(Check.finished_at.desc(), Check.id.desc())
                .limit(1)
            )
        ).scalars().first()
        publishing_check = (
            await session.execute(
                select(Check)
                .where(Check.version_id == version.id)
                .order_by(Check.id.desc())
                .limit(1)
            )
        ).scalars().first() if version is not None else None

    state = await _generation_state(site.id, version is not None, last_check)
    return SiteInfo(
        host=site.host,
        root_url=site.root_url,
        status=site.status,
        check_interval_s=site.check_interval_s,
        next_check_at=site.next_check_at,
        generation_state=state,
        current_version=(
            VersionInfo(
                number=version.number,
                created_at=version.created_at,
                trigger=version.trigger,
                generator_version=version.generator_version,
                degraded_reason=version.degraded_reason,
            )
            if version is not None
            else None
        ),
        last_check=(
            CheckInfo(
                outcome=last_check.outcome,
                reason=last_check.reason,
                finished_at=last_check.finished_at,
                detail=last_check.detail,
            )
            if last_check is not None
            else None
        ),
        enhancement=_enhancement_info(version, publishing_check),
        update=UpdateInfo(),
    )


def _enhancement_info(
    version: Version | None, publishing_check: Check | None
) -> EnhancementInfo | None:
    # Enhancement provenance comes from the current immutable version, and its
    # source crawl time comes from the check that published it, never inferred
    # from the version's own creation time. A version with no publishing check
    # cannot report that time, so it reports no provenance.
    if version is None or publishing_check is None:
        return None
    reasons = version.enhancement_detail.get("reasons")
    if reasons is None:
        # A version migrated from before enhancement carries no reason list, so
        # fall back to its single primary degradation reason.
        reasons = [version.degraded_reason] if version.degraded_reason else []
    return EnhancementInfo(
        state=cast(Literal["none", "partial", "full"], version.enhancement_state),
        degraded_reasons=reasons,
        pipeline_version=version.pipeline_version,
        generated_at=version.created_at,
        source_crawl_started_at=publishing_check.started_at,
    )


async def _generation_state(
    site_id: int, has_version: bool, last_check: Check | None
) -> Literal["queued", "running", "ready", "failed", "pending"]:
    # The queue answers monitoring health, the version answers artifact health.
    # A queued or running job wins, then a live version, then a failed run, then
    # a row waiting for the scheduler to pick it up.
    lock = f"site:{site_id}"
    manager = tasks.app.job_manager
    if list(await manager.list_jobs_async(task="run_pipeline", lock=lock, status="todo")):
        return "queued"
    if list(await manager.list_jobs_async(task="run_pipeline", lock=lock, status="doing")):
        return "running"
    if has_version:
        return "ready"
    if last_check is not None and last_check.outcome == "failed":
        return "failed"
    return "pending"


@router.get(
    "/api/sites/{host}/llms.txt",
    response_class=PlainTextResponse,
    responses={
        200: {"content": {"text/plain": {}}},
        # The route class renders text/plain, so a plain `model` here would key
        # the 404 under text/plain. The miss actually returns a JSON ApiError,
        # so declare its schema under application/json to match what runs.
        404: {
            "description": "No version has been generated for that host yet.",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ApiError"}}},
        },
    },
)
async def get_llms_txt(
    host: str,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> Response:
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        text = (
            await session.execute(
                select(Version.rendered_text)
                .join(Site, Site.id == Version.site_id)
                .where(Site.host == key)
                .order_by(Version.number.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if text is None:
        return _error(404, "not_found", "No version has been generated for that host yet.")
    return PlainTextResponse(text)


# Live Progress
# Read side of the crawl progress a running job publishes. State derives from the
# queue and the checks, never from the progress row: the row supplies display
# data only, so a stale or mismatched row can never change what state a caller
# sees.

ProgressPhase = Literal["queued", "crawling", "describing", "assembling", "finishing"]

# Phases a running job can be in. The row can also hold succeeded, degraded, or
# failed, but those are terminal writes the queue and checks already own, so the
# display is withheld unless the phase is one of these live ones.
_LIVE_PHASES: frozenset[str] = frozenset(get_args(ProgressPhase))


class ProgressCounters(BaseModel):
    model_config = ConfigDict(frozen=True)

    discovered: int
    fetched: int
    described: int
    page_cap: int | None


class ProgressOutcome(BaseModel):
    reason: str | None
    degraded_reason: str | None


class ProgressResponse(BaseModel):
    state: Literal["queued", "running", "succeeded", "degraded", "failed"]
    phase: ProgressPhase | None
    counters: ProgressCounters
    outcome: ProgressOutcome
    version_ready: bool
    updated_at: datetime | None


@router.get(
    "/api/sites/{host}/progress",
    response_model=ProgressResponse,
    responses={404: {"model": ApiError}},
)
async def get_progress(
    host: str,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> ProgressResponse | JSONResponse:
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        site_id = (
            await session.execute(select(Site.id).where(Site.host == key))
        ).scalar_one_or_none()
    if site_id is None:
        return _error(404, "not_found", "No site is tracked under that host.")

    # Read the queue state before the check and version. A retry that finishes
    # between those two reads would otherwise let the endpoint hand back the old
    # failed check as terminal, and the client stops polling for good. With the
    # queue read first, a job still todo or doing reports queued or running no
    # matter what the check says, and once the queue shows no job for the site,
    # the check read below is guaranteed to see the row close_run committed
    # before the job left doing.
    has_todo, doing_id = await _job_states(site_id)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        row = (
            await session.execute(
                select(JobProgress)
                .where(JobProgress.site_id == site_id)
                .order_by(JobProgress.started_at.desc())
                .limit(1)
            )
        ).scalars().first()
        last_check = (
            await session.execute(
                select(Check).where(Check.site_id == site_id)
                .order_by(Check.finished_at.desc(), Check.id.desc()).limit(1)
            )
        ).scalars().first()
        version_ready = (
            await session.execute(
                select(Version.id).where(Version.site_id == site_id).limit(1)
            )
        ).first() is not None
        db_now = (await session.execute(select(func.now()))).scalar_one()

    return _derive_progress(
        row, last_check, has_todo, doing_id, version_ready,
        stale_after_s=Settings().progress_stale_after_s, now=db_now,
    )


async def _job_states(site_id: int) -> tuple[bool, int | None]:
    # Mirrors _generation_state's queue lookups, but reports which run is doing
    # so the reader can match a progress row to the job that wrote it.
    lock = f"site:{site_id}"
    manager = tasks.app.job_manager
    todo = list(await manager.list_jobs_async(task="run_pipeline", lock=lock, status="todo"))
    doing = list(await manager.list_jobs_async(task="run_pipeline", lock=lock, status="doing"))
    doing_id = doing[0].id if doing else None
    return bool(todo), doing_id


# Shared placeholder when counters are not surfaced. Frozen, so one instance is
# safe to hand back on every withheld response.
_WITHHELD_COUNTERS = ProgressCounters(discovered=0, fetched=0, described=0, page_cap=None)


def _derive_progress(
    row: JobProgress | None,
    last_check: Check | None,
    has_todo: bool,
    doing_id: int | None,
    version_ready: bool,
    *,
    stale_after_s: int,
    now: datetime,
) -> ProgressResponse:
    """Turn the queue state, the newest progress row, and the newest check into a
    caller facing progress view. Pure: the clock and the stale bound are passed
    in, so this is unit testable without a database.

    The four rules run in order. A doing job outranks a queued one, which
    outranks a terminal check, which outranks the just submitted case. The
    freshness bound gates display only, never state: an indeterminate running job
    still reports running so the client keeps polling.
    """
    no_outcome = ProgressOutcome(reason=None, degraded_reason=None)

    # Rule 1: a job in doing is the run actually producing counters, so it wins
    # over any queued twin waiting behind it. Display comes from the row only
    # when the row belongs to this job, its phase is still live, and it is fresh
    # enough to trust, otherwise the run is running but its progress is unknown.
    if doing_id is not None:
        fresh = row is not None and row.updated_at >= now - timedelta(seconds=stale_after_s)
        if row is not None and row.job_id == doing_id and row.phase in _LIVE_PHASES and fresh:
            return ProgressResponse(
                state="running",
                phase=cast(ProgressPhase, row.phase),
                counters=ProgressCounters(
                    discovered=row.discovered,
                    fetched=row.fetched,
                    described=row.described,
                    page_cap=row.page_cap,
                ),
                outcome=no_outcome,
                version_ready=version_ready,
                updated_at=row.updated_at,
            )
        return ProgressResponse(
            state="running", phase=None, counters=_WITHHELD_COUNTERS,
            outcome=no_outcome, version_ready=version_ready, updated_at=None,
        )

    # Rule 2: a job still waiting in todo.
    if has_todo:
        return ProgressResponse(
            state="queued", phase=None, counters=_WITHHELD_COUNTERS,
            outcome=no_outcome, version_ready=version_ready, updated_at=None,
        )

    # Rule 3: no live job, so the newest check owns the terminal state, mapped
    # exactly as close_run wrote it. A failed check reports failed with its
    # reason, a changed or unchanged check reports succeeded, or degraded when it
    # carries any reason.
    if last_check is not None:
        if last_check.outcome == "failed":
            return ProgressResponse(
                state="failed", phase=None, counters=_WITHHELD_COUNTERS,
                outcome=ProgressOutcome(reason=last_check.reason, degraded_reason=None),
                version_ready=version_ready, updated_at=None,
            )
        if last_check.reason is not None:
            return ProgressResponse(
                state="degraded", phase=None, counters=_WITHHELD_COUNTERS,
                outcome=ProgressOutcome(reason=None, degraded_reason=last_check.reason),
                version_ready=version_ready, updated_at=None,
            )
        return ProgressResponse(
            state="succeeded", phase=None, counters=_WITHHELD_COUNTERS,
            outcome=no_outcome, version_ready=version_ready, updated_at=None,
        )

    # Rule 4: no job and no check. The submit inserted the row and the defer just
    # happened, or the scheduler will heal it on its next tick.
    return ProgressResponse(
        state="queued", phase=None, counters=_WITHHELD_COUNTERS,
        outcome=no_outcome, version_ready=version_ready, updated_at=None,
    )
