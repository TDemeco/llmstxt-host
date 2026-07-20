"""The public site endpoints: submit a URL, read a site's state, read its
current llms.txt.

Submit runs a probe through the fetcher that already guards against SSRF and
reads no body, to learn the canonical host a site lands on after redirects
before committing a row, then defers the run. The reads never touch the queue's outbound capacity,
so a cap that closes the door on new sites still lets an existing one be
inspected.
"""
import asyncio
import difflib
import math
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal, cast, get_args
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api import tasks
from api.config import Settings
from api.db import get_engine
from api.orm import Check, JobProgress, Site, Version, utcnow
from api.replay import load_replay_fetcher
from api.store import canonical_host
from llmstxt_core.fetch import CrawlLimits, Fetcher, FetchFailure, ProbeResult
from llmstxt_core.manifest_diff import URL_SAMPLE_LIMIT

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
    thin_share: float | None


EnhancementReason = Literal["partial_crawl", "truncated_content", "budget_hit", "llm_failed"]


class EnhancementInfo(BaseModel):
    state: Literal["none", "partial", "full"]
    degraded_reasons: list[EnhancementReason]
    pipeline_version: str
    generated_at: datetime
    source_crawl_started_at: datetime


class UpdateInfo(BaseModel):
    # A site normally serves a current file with nothing waiting. When a newer
    # crawl detects a change but cannot yet produce a valid enhanced update, the
    # form flips to pending and carries when the wait began, the reason, and the
    # next retry time when one is known.
    state: Literal["current", "pending"] = "current"
    pending_since: datetime | None = None
    next_retry_at: datetime | None = None
    reason: str | None = None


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


def _miss(message: str) -> JSONResponse:
    # A 404 a shared cache must never hold, so a proxy stops serving the miss the
    # moment the awaited row appears. Set on the JSONResponse itself: a route's
    # injected Response headers do not ride a directly returned JSONResponse.
    response = _error(404, "not_found", message)
    response.headers["Cache-Control"] = "no-store"
    return response


_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {"model": ApiError},
    429: {"model": ApiError},
    502: {"model": ApiError},
    503: {"model": ApiError},
    504: {"model": ApiError},
}


# File Response Helpers

# The one label attached to every file response. Named without an X- prefix
# (RFC 6648 deprecates that for new headers) and scoped by the product name so
# it cannot clash with anything else on the wire. Its value never varies, so it
# takes no part in the ETag and never changes a cached reply.
_PROVENANCE_HEADER = "Llms-Txt-Provenance"
_PROVENANCE_VALUE = 'unofficial; generator="llmstxt.host"; removal="https://llmstxt.host/removal"'

# The current file may change on the next check, so proxies get a bounded hour.
# A pinned past version and a diff are frozen, so they cache effectively forever.
_MAX_AGE_CURRENT = "public, max-age=3600"
_MAX_AGE_IMMUTABLE = "public, max-age=31536000, immutable"


def _matches_etag(request: Request, etag: str) -> bool:
    # A client may send several validators or a wildcard. Strip each and match
    # our strong tag, accepting the weak form of the same number too.
    header = request.headers.get("if-none-match")
    if header is None:
        return False
    candidates = [tag.strip() for tag in header.split(",")]
    return "*" in candidates or etag in candidates or f"W/{etag}" in candidates


def _file_response(request: Request, text: str, number: int, cache_control: str) -> Response:
    # One builder for the current /api route, the pinned version route, and the
    # pretty root route. The ETag is the version number: within one site an
    # unchanged number means unchanged bytes, so a matching If-None-Match is a
    # safe 304 (a new number can be minted without a byte change, which only
    # forgoes a 304, never serves stale). The provenance header rides every reply,
    # 200 and 304 alike, so a cache holding the bytes always holds the claim.
    etag = f'"{number}"'
    headers = {
        "Cache-Control": cache_control,
        "ETag": etag,
        _PROVENANCE_HEADER: _PROVENANCE_VALUE,
    }
    if _matches_etag(request, etag):
        return Response(status_code=304, headers=headers)
    return PlainTextResponse(text, headers=headers)


# The documented contract for the three file routes. The runtime already sends
# these headers on every reply, answers a matching If-None-Match with a bodyless
# 304, and reads the optional If-None-Match request header. Declaring it here
# completes the OpenAPI without changing a single response.
_FILE_RESPONSE_HEADERS: dict[str, Any] = {
    "ETag": {
        "description": "The version number in quotes. A matching If-None-Match returns a 304.",
        "schema": {"type": "string"},
    },
    "Cache-Control": {
        "description": "How long a shared cache may hold this reply.",
        "schema": {"type": "string"},
    },
    _PROVENANCE_HEADER: {
        "description": "The unofficial provenance claim, carried on every 200 and 304 alike.",
        "schema": {"type": "string"},
    },
}

_NOT_MODIFIED_RESPONSE: dict[str, Any] = {
    "description": "The client's If-None-Match matched the current ETag, so no body is sent.",
    "headers": _FILE_RESPONSE_HEADERS,
}

_IF_NONE_MATCH_PARAM: dict[str, Any] = {
    "parameters": [
        {
            "name": "If-None-Match",
            "in": "header",
            "required": False,
            "schema": {"type": "string"},
            "description": "A prior ETag. A match returns a bodyless 304.",
        }
    ],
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


async def _defer(
    site_id: int,
    trigger: Literal["manual"] | None = None,
) -> bool | JSONResponse:
    # The row is committed already, so a queue that cannot take the job leaves a
    # site that is due now for the scheduler to heal on its next tick.
    try:
        if trigger is None:
            return await tasks.defer_run_pipeline(tasks.app, site_id)
        return await tasks.defer_run_pipeline(tasks.app, site_id, trigger=trigger)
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


@router.post(
    "/api/sites/{host}/check",
    status_code=202,
    response_model=SubmitAccepted,
    responses={404: {"model": ApiError}, 429: {"model": ApiError}, 503: {"model": ApiError}},
)
async def check_now(
    host: str,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> SubmitAccepted | JSONResponse:
    """Force a recheck of one tracked site right now.

    The scheduled path waits out the site's interval. This backdates the site so
    the run is due at once, then queues it. A run already queued or running short
    circuits to in_progress, and a per site cooldown refuses a fresh run too soon
    after the last check, so one caller cannot drive back to back recrawls.
    """
    key = canonical_host(host)
    settings = Settings()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        site_id = (
            await session.execute(select(Site.id).where(Site.host == key))
        ).scalar_one_or_none()
    if site_id is None:
        return _error(404, "not_found", "No site is tracked under that host.")

    # A run already queued or running is the recheck the caller is asking for, so
    # report it and change nothing. No backdate, no cooldown, no capacity check,
    # because no new work would be admitted and a full queue must never read as
    # at_capacity here.
    if await _site_has_active_job(site_id):
        return SubmitAccepted(host=key, action="in_progress")

    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            # The same row lock close_run's promotion takes, so a scheduled
            # closeout cannot commit a check between this cooldown read and the
            # backdate below.
            site = (
                await session.execute(
                    select(Site).where(Site.host == key).with_for_update()
                )
            ).scalar_one()
            # The fast path check above ran before this lock, so a run enqueued in
            # the gap would slip past it. Look again now that the row is held.
            # close_run takes this same lock, so a racing run is either still doing
            # (its close_run waits on the lock, so this catches it and reports
            # in_progress with no backdate) or has already committed its check (so
            # the cooldown read below sees it). Either way only one crawl runs.
            if await _site_has_active_job(site.id):
                return SubmitAccepted(host=key, action="in_progress")
            newest = (
                await session.execute(
                    select(Check)
                    .where(Check.site_id == site.id)
                    .order_by(Check.started_at.desc(), Check.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if newest is not None:
                # Pin the cooldown on started_at, not finished_at. The cooldown
                # bounds how often the site itself gets crawled, and a slow run
                # would otherwise push the next allowed check out further, for
                # no reason tied to the site.
                remaining = settings.check_cooldown_s - (utcnow() - newest.started_at).total_seconds()
                if remaining > 0:
                    return JSONResponse(
                        status_code=429,
                        content=ApiError(
                            reason="check_cooldown",
                            message="This site was checked too recently, try again later.",
                        ).model_dump(),
                        headers={"Retry-After": str(math.ceil(remaining))},
                    )
            if await _active_jobs() >= settings.max_pending_jobs:
                return _error(429, "at_capacity", "The pending job limit is reached.")
            # Due now, so run_pipeline's pre check and close_run's superseded
            # guard both let the run through instead of discarding it.
            site.next_check_at = utcnow()

    deferred = await _defer(site_id, trigger="manual")
    if isinstance(deferred, JSONResponse):
        return deferred
    # False means a twin was enqueued between the commit and the defer. The
    # defer's own queueing lock is the final guard, so that twin is the single
    # run, not a duplicate.
    return SubmitAccepted(host=key, action="requeued" if deferred else "in_progress")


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
        site_id = (
            await session.execute(select(Site.id).where(Site.host == key))
        ).scalar_one_or_none()
    if site_id is None:
        return _error(404, "not_found", "No site is tracked under that host.")

    # Read the queue state before the database rows, the same ordering the
    # progress endpoint uses. A retry that commits its final check and a fresh
    # schedule and then leaves the queue, in the gap between the two reads, would
    # otherwise let this report ready while the update still says pending with a
    # stale retry time, and the ready page does not poll to correct it. With the
    # queue read first, a job still todo or doing outranks the rows. The Site row
    # is re-read in the second session too, so its schedule and every field the
    # response builds come from one snapshot taken after the queue read, never a
    # copy the first read froze before a retry finished.
    has_todo, doing_id = await _job_states(site_id)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        site = (
            await session.execute(select(Site).where(Site.id == site_id))
        ).scalar_one()
        version = (
            await session.execute(
                select(Version)
                .where(Version.site_id == site_id)
                .order_by(Version.number.desc())
                .limit(1)
            )
        ).scalars().first()
        # Ordered by id, not finished_at, so this agrees with the closeout's own
        # newest check read: a backward clock step cannot make a superseded
        # pending check look newer and resurrect a cleared banner.
        last_check = (
            await session.execute(
                select(Check)
                .where(Check.site_id == site_id)
                .order_by(Check.id.desc())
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
        db_now = (await session.execute(select(func.now()))).scalar_one()

    state = _generation_state(has_todo, doing_id, version is not None, last_check)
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
                thin_share=version.thin_share,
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
        update=_update_info(last_check, site, state, db_now),
    )


def _update_info(
    last_check: Check | None, site: Site, generation_state: str, now: datetime
) -> UpdateInfo:
    # A pending marker on the newest check means a newer crawl changed the site
    # but its improved file is not ready yet. Without the marker the served file
    # is the current one and nothing is waiting. The stored detail is a boundary,
    # so a marker that is missing, not a string, or unparseable reads as current
    # rather than crashing the page.
    detail = last_check.detail if last_check is not None else {}
    raw = detail.get("pending_since")
    if not isinstance(raw, str):
        return UpdateInfo(state="current")
    try:
        pending_since = datetime.fromisoformat(raw)
    except ValueError:
        return UpdateInfo(state="current")
    # next_retry_at is honest only while the site sits idle with its due time
    # still ahead. A queued or running retry leaves next_check_at holding the old
    # due time until the job closes out, and the scheduler can leave a due site
    # unqueued when the job cap is full, so a past due time is not a real next
    # attempt. Either case reports no time and the banner drops the line.
    idle = generation_state not in ("queued", "running")
    retry_at = site.next_check_at if idle and site.next_check_at > now else None
    reason = detail.get("pending_reason")
    return UpdateInfo(
        state="pending",
        pending_since=pending_since,
        next_retry_at=retry_at,
        reason=reason if isinstance(reason, str) else None,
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


def _generation_state(
    has_todo: bool,
    doing_id: int | None,
    has_version: bool,
    last_check: Check | None,
) -> Literal["queued", "running", "ready", "failed", "pending"]:
    # The queue answers monitoring health, the version answers artifact health.
    # A queued or running job wins, then a live version, then a failed run, then
    # a row waiting for the scheduler to pick it up. The caller reads the queue
    # state before the database snapshot, so a retry finishing mid request cannot
    # rank this ready while the update still reads pending.
    if has_todo:
        return "queued"
    if doing_id is not None:
        return "running"
    if has_version:
        return "ready"
    if last_check is not None and last_check.outcome == "failed":
        return "failed"
    return "pending"


@router.get(
    "/api/sites/{host}/llms.txt",
    response_class=PlainTextResponse,
    openapi_extra=_IF_NONE_MATCH_PARAM,
    responses={
        200: {"content": {"text/plain": {}}, "headers": _FILE_RESPONSE_HEADERS},
        304: _NOT_MODIFIED_RESPONSE,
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
    request: Request,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> Response:
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        row = (
            await session.execute(
                select(Version.number, Version.rendered_text)
                .join(Site, Site.id == Version.site_id)
                .where(Site.host == key)
                .order_by(Version.number.desc())
                .limit(1)
            )
        ).first()
    if row is None:
        return _miss("No version has been generated for that host yet.")
    number, text = row
    return _file_response(request, text, number, _MAX_AGE_CURRENT)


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
    # The single queue read both site endpoints share. Reports whether a job
    # waits in todo and which run is doing, so a progress row can be matched to
    # the job that wrote it and the site view can rank its generation state.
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


# Version History
# Read side of the versions and checks a run already writes: a timeline with a
# coarse change count, the curated structure of any version, its exact bytes,
# and a plain text diff against the version before it.


class ChangeCounts(BaseModel):
    pages_added: int | None
    pages_removed: int | None
    rendered_bytes_delta: int | None


class CountedUrls(BaseModel):
    model_config = ConfigDict(extra="ignore")

    count: StrictInt = Field(gt=0)
    urls: list[str] = Field(min_length=1, max_length=URL_SAMPLE_LIMIT)

    @model_validator(mode="after")
    def sample_matches_count(self) -> "CountedUrls":
        if len(self.urls) != min(self.count, URL_SAMPLE_LIMIT):
            raise ValueError("URL sample length does not match count")
        return self


class ChangeSummary(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    # `schema` is the API key, while the attribute avoids shadowing BaseModel.schema().
    schema_version: StrictInt = Field(alias="schema")
    entries_added: CountedUrls | None = None
    entries_removed: CountedUrls | None = None
    entries_renamed: CountedUrls | None = None
    notes_changed: CountedUrls | None = None
    optional_flips: CountedUrls | None = None
    entries_moved: CountedUrls | None = None
    sections_added: list[str] | None = None
    sections_removed: list[str] | None = None
    sections_renamed: list[tuple[str, str]] | None = None
    summary_reworded: StrictBool | None = None
    site_name_changed: StrictBool | None = None
    deployment_change: StrictBool | None = None
    enhancement: Literal["improved", "reverted"] | None = None


def _change_summary(value: dict[str, Any] | None) -> ChangeSummary | None:
    return ChangeSummary.model_validate(value) if value is not None else None


class VersionTimelineItem(BaseModel):
    number: int
    created_at: datetime
    trigger: str
    generator_version: str
    degraded_reason: str | None
    is_current: bool
    change: ChangeCounts | None
    change_summary: ChangeSummary | None


class VersionTimeline(BaseModel):
    versions: list[VersionTimelineItem]


@router.get(
    "/api/sites/{host}/versions",
    response_model=VersionTimeline,
    responses={404: {"model": ApiError}},
)
async def get_versions(
    host: str,
    response: Response,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> VersionTimeline | JSONResponse:
    # no-store: the list grows and is_current moves without any row changing.
    response.headers["Cache-Control"] = "no-store"
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        site_id = (
            await session.execute(select(Site.id).where(Site.host == key))
        ).scalar_one_or_none()
        if site_id is None:
            return _miss("No site is tracked under that host.")
        # One publishing check carries each version's id, so the outer join is
        # one row per version. detail is null only when a version has no
        # publishing check, which a published version always has.
        rows = (
            await session.execute(
                select(Version, Check.detail)
                .outerjoin(Check, Check.version_id == Version.id)
                .where(Version.site_id == site_id)
                .order_by(Version.number.desc())
            )
        ).all()
    if not rows:
        return VersionTimeline(versions=[])
    current_number = rows[0][0].number
    items = [
        VersionTimelineItem(
            number=version.number,
            created_at=version.created_at,
            trigger=version.trigger,
            generator_version=version.generator_version,
            degraded_reason=version.degraded_reason,
            is_current=version.number == current_number,
            change=(
                None
                if detail is None
                else ChangeCounts(
                    pages_added=detail.get("pages_added"),
                    pages_removed=detail.get("pages_removed"),
                    rendered_bytes_delta=detail.get("rendered_bytes_delta"),
                )
            ),
            change_summary=_change_summary(version.change_summary),
        )
        for version, detail in rows
    ]
    return VersionTimeline(versions=items)


class SectionEntry(BaseModel):
    url: str
    name: str
    note: str | None
    optional: bool


class SectionOut(BaseModel):
    name: str
    entries: list[SectionEntry]


class VersionDetail(BaseModel):
    number: int
    created_at: datetime
    trigger: str
    generator_version: str
    degraded_reason: str | None
    is_current: bool
    site_name: str
    summary: str
    sections: list[SectionOut]
    change_summary: ChangeSummary | None


@router.get(
    "/api/sites/{host}/versions/{number}",
    response_model=VersionDetail,
    # A {number} that fails to parse as an int is turned into an ApiError by
    # the global request validation handler, so document 422 with that shape
    # rather than the default HTTPValidationError.
    responses={404: {"model": ApiError}, 422: {"model": ApiError}},
)
async def get_version_detail(
    host: str,
    number: int,
    response: Response,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> VersionDetail | JSONResponse:
    # no-store: most fields are immutable, but is_current flips to false when a
    # newer version publishes, so the response is not safe to cache.
    response.headers["Cache-Control"] = "no-store"
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        version = (
            await session.execute(
                select(Version)
                .join(Site, Site.id == Version.site_id)
                .where(Site.host == key, Version.number == number)
            )
        ).scalars().first()
        if version is None:
            return _miss("No such version for that host.")
        current_number = (
            await session.execute(
                select(func.max(Version.number)).where(Version.site_id == version.site_id)
            )
        ).scalar_one()
    manifest = version.render_manifest
    sections = [
        SectionOut(
            name=section["name"],
            entries=[
                SectionEntry(
                    url=entry["url"],
                    name=entry["name"],
                    note=entry.get("note"),
                    optional=entry.get("optional", False),
                )
                for entry in section["entries"]
            ],
        )
        for section in manifest["sections"]
    ]
    return VersionDetail(
        number=version.number,
        created_at=version.created_at,
        trigger=version.trigger,
        generator_version=version.generator_version,
        degraded_reason=version.degraded_reason,
        is_current=version.number == current_number,
        site_name=manifest["site_name"],
        summary=manifest["summary"],
        sections=sections,
        change_summary=_change_summary(version.change_summary),
    )


@router.get(
    "/api/sites/{host}/versions/{number}/llms.txt",
    response_class=PlainTextResponse,
    openapi_extra=_IF_NONE_MATCH_PARAM,
    responses={
        200: {"content": {"text/plain": {}}, "headers": _FILE_RESPONSE_HEADERS},
        304: _NOT_MODIFIED_RESPONSE,
        404: {
            "description": "No such version for that host.",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ApiError"}}},
        },
        # Same reason as the 404 above: the route class renders text/plain, but a
        # {number} that isn't an integer is answered by the global handler with
        # a JSON ApiError, so declare that shape under application/json.
        422: {
            "description": "The version number in the path was not an integer.",
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ApiError"}}},
        },
    },
)
async def get_version_llms_txt(
    host: str,
    number: int,
    request: Request,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> Response:
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        text = (
            await session.execute(
                select(Version.rendered_text)
                .join(Site, Site.id == Version.site_id)
                .where(Site.host == key, Version.number == number)
            )
        ).scalar_one_or_none()
    if text is None:
        return _miss("No such version for that host.")
    return _file_response(request, text, number, _MAX_AGE_IMMUTABLE)


class VersionDiff(BaseModel):
    number: int
    created_at: datetime
    previous_number: int | None
    previous_created_at: datetime | None
    diff: str


@router.get(
    "/api/sites/{host}/versions/{number}/diff",
    response_model=VersionDiff,
    # Same as the detail route above: a {number} that isn't an integer is
    # turned into an ApiError by the global request validation handler, so
    # document 422 with that shape rather than the default HTTPValidationError.
    responses={404: {"model": ApiError}, 422: {"model": ApiError}},
)
async def get_version_diff(
    host: str,
    number: int,
    response: Response,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> VersionDiff | JSONResponse:
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        current = (
            await session.execute(
                select(Version)
                .join(Site, Site.id == Version.site_id)
                .where(Site.host == key, Version.number == number)
            )
        ).scalars().first()
        if current is None:
            return _miss("No such version for that host.")
        # The version right before this one, looked up as the highest number
        # below N rather than computed as N - 1, so a gap in the history still
        # resolves the real prior version. (This is correct for gaps that exist
        # today. If retention ever prunes a predecessor, the diff at a pinned URL
        # would change under a year long immutable cache, so any future pruning
        # must preserve diff operands or revise this cache policy.)
        previous = (
            await session.execute(
                select(Version)
                .where(Version.site_id == current.site_id, Version.number < number)
                .order_by(Version.number.desc())
                .limit(1)
            )
        ).scalars().first()
    # Both operands are frozen version rows, so the answer never changes.
    response.headers["Cache-Control"] = _MAX_AGE_IMMUTABLE
    if previous is None:
        return VersionDiff(
            number=current.number, created_at=current.created_at,
            previous_number=None, previous_created_at=None, diff="",
        )
    diff = "\n".join(
        difflib.unified_diff(
            previous.rendered_text.splitlines(),
            current.rendered_text.splitlines(),
            fromfile=f"version {previous.number}",
            tofile=f"version {current.number}",
            lineterm="",
        )
    )
    return VersionDiff(
        number=current.number, created_at=current.created_at,
        previous_number=previous.number, previous_created_at=previous.created_at, diff=diff,
    )


# Hosted File Route
# The domain shaped address an owner can proxy. It sits at the app root, not
# under /api, so the file lives at a clean /{host}/llms.txt.


@router.get(
    "/{host}/llms.txt",
    response_class=PlainTextResponse,
    openapi_extra=_IF_NONE_MATCH_PARAM,
    responses={
        200: {"content": {"text/plain": {}}, "headers": _FILE_RESPONSE_HEADERS},
        304: _NOT_MODIFIED_RESPONSE,
        404: {"content": {"text/plain": {}}},
    },
)
async def get_hosted_llms_txt(
    host: str,
    request: Request,
    engine: AsyncEngine = Depends(get_engine_dep),
) -> Response:
    # Always the current version, a plain text 404 (never a JSON blob where a
    # file was expected), and the same provenance header and one hour cache as
    # the /api current route.
    key = canonical_host(host)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        row = (
            await session.execute(
                select(Version.number, Version.rendered_text)
                .join(Site, Site.id == Version.site_id)
                .where(Site.host == key)
                .order_by(Version.number.desc())
                .limit(1)
            )
        ).first()
    if row is None:
        # no-store so a proxy that polls before the first version never caches
        # the miss and keeps serving it after the file appears.
        return PlainTextResponse(
            f"No llms.txt has been generated for {host} yet.\n",
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    number, text = row
    return _file_response(request, text, number, _MAX_AGE_CURRENT)
