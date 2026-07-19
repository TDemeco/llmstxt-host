"""Turn a finished pipeline run into durable state: the publish gate, the
atomic version promotion, and the run log write.

Everything that mutates a site closes out here, under one row lock, so gate
evaluation, version numbering, inventory replace, and the schedule bump can
never interleave with a concurrent job on the same site.
"""
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api.orm import Check, Page, Site, Version, utcnow
from llmstxt_core.classify import ClassifyResult
from llmstxt_core.discover import CrawlResult
from llmstxt_core.models import RenderManifest
from llmstxt_core.pipeline import GENERATOR_VERSION

logger = logging.getLogger(__name__)

# Failure reasons that usually clear on their own: a DNS blip, a TLS hiccup, a
# slow origin, or a crawl that fell short of the whole site once. Their first
# occurrence earns a short retry instead of the full interval.
_TRANSIENT_REASONS = frozenset({"unreachable", "timeout_budget", "partial_crawl"})
_RETRY_AFTER = timedelta(hours=1)


def canonical_host(raw_host: str) -> str:
    """Normalize an already punycode HOST (no port) into the site key.

    Never re-encodes IDNA, the fetcher's raw_host is the source of truth, and
    never strips ports: raw_host carries none by construction, and a suffix
    strip would corrupt an IPv6 literal ending in hextet 443.
    """
    return raw_host.lower().rstrip(".")


@dataclass
class RunResult:
    """Everything close_run needs from a finished pipeline run."""

    outcome: str            # the pipeline outcome, plus "failed" for a crash
                            # inside the task and for identity drift
    reason: str | None      # partial_crawl / truncated_content / failure
                            # reason (internal or identity_drift for "failed")
    text: str
    manifest: RenderManifest | None
    crawl_result: CrawlResult | None
    classify_result: ClassifyResult | None
    observed_host: str | None   # canonical form of the crawl's final root host


@dataclass(frozen=True)
class CloseoutResult:
    """What close_run reports to the worker so it can write the terminal
    progress state. superseded means the run produced no durable outcome.
    committed carries the check outcome and its failure or degraded reason.
    Version existence is not carried: the progress endpoint derives that."""

    status: Literal["superseded", "committed"]
    check_outcome: Literal["changed", "unchanged", "failed"] | None = None
    reason: str | None = None


async def close_run(engine: AsyncEngine, site_id: int, run: RunResult, *, started_at: datetime) -> CloseoutResult:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = (
                await session.execute(
                    select(Site).where(Site.id == site_id).with_for_update()
                )
            ).scalar_one()
            current = (
                await session.execute(
                    select(Version)
                    .where(Version.site_id == site_id)
                    .order_by(Version.number.desc())
                    .limit(1)
                )
            ).scalars().first()
            trigger = "initial" if current is None else "scheduled"

            # Another job already completed this cycle: the version is present
            # and the schedule has moved on, so this claim is a redundant twin.
            if current is not None and site.next_check_at > utcnow():
                logger.info("run for site %s superseded, skipping", site_id)
                return CloseoutResult("superseded")

            if _is_failure(run, current):
                # The bump reads the previous check row, so it runs before this
                # run's check is added. Autoflush would otherwise let the query
                # see the new row as the previous one, and a first transient
                # failure would read as a repeat and wait the full interval
                # instead of the short retry.
                bump = await _bump(session, run, site)
                _write_check(
                    session, site, trigger, "failed", run.reason or run.outcome, run,
                    version=None, started_at=started_at,
                )
                site.next_check_at = utcnow() + bump
                return CloseoutResult("committed", "failed", run.reason or run.outcome)

            # The failure branch returned above, so the fields the success path
            # persists are all present past this point.
            assert run.manifest is not None
            assert run.crawl_result is not None
            assert run.classify_result is not None
            detail = await _inventory_detail(session, site_id, run, current)
            await _replace_inventory(session, site_id, run)
            publish, publish_reason = _gate(run, current)
            version: Version | None = None
            if publish:
                version = Version(
                    site_id=site_id,
                    number=1 if current is None else current.number + 1,
                    rendered_text=run.text,
                    render_manifest=asdict(run.manifest),
                    trigger=trigger,
                    generator_version=GENERATOR_VERSION,
                    degraded_reason=run.reason if run.outcome == "succeeded_degraded" else None,
                )
                session.add(version)
                await session.flush()
            merged: dict[str, Any] = dict(detail)
            if publish:
                merged["publish_reason"] = publish_reason
            _write_check(
                session, site, trigger, "changed" if publish else "unchanged", run.reason, run,
                version, started_at=started_at, detail=merged,
            )
            site.next_check_at = utcnow() + timedelta(seconds=site.check_interval_s)
            return CloseoutResult("committed", "changed" if publish else "unchanged", run.reason)


def _gate(run: RunResult, current: Version | None) -> tuple[bool, str | None]:
    if current is None:
        return True, "initial"
    if run.text != current.rendered_text:
        return True, "rendered_text"
    if current.generator_version != GENERATOR_VERSION:
        return True, "generator_version"
    return False, None


def _is_failure(run: RunResult, current: Version | None) -> bool:
    if run.outcome not in ("succeeded", "succeeded_degraded"):
        return True
    # A partial crawl beats nothing, but it never overwrites a complete
    # version with a shrunken one.
    return run.reason == "partial_crawl" and current is not None


def _write_check(
    session: AsyncSession,
    site: Site,
    trigger: str,
    outcome: str,
    reason: str | None,
    run: RunResult,
    version: Version | None,
    *,
    started_at: datetime,
    detail: dict[str, Any] | None = None,
) -> None:
    body: dict[str, Any] = dict(detail or {})
    if run.observed_host is not None:
        body["observed_host"] = run.observed_host
    session.add(
        Check(
            site_id=site.id,
            started_at=started_at,
            finished_at=utcnow(),
            trigger=trigger,
            outcome=outcome,
            reason=reason,
            detail=body,
            version_id=version.id if version else None,
        )
    )


async def _bump(session: AsyncSession, run: RunResult, site: Site) -> timedelta:
    reason = run.reason or run.outcome
    interval = timedelta(seconds=site.check_interval_s)
    if reason not in _TRANSIENT_REASONS:
        return interval
    # The immediately preceding check decides the ladder. A run only forfeits its
    # early retry when the check right before it already failed the same way, so a
    # success in between resets the ladder and the next failure retries fast.
    previous = (
        await session.execute(
            select(Check)
            .where(Check.site_id == site.id)
            .order_by(Check.finished_at.desc(), Check.id.desc())
            .limit(1)
        )
    ).scalars().first()
    # A repeat of the same transient reason has already had its early retry, so
    # it falls back to the interval and a dead site costs one attempt per day.
    if previous is not None and previous.outcome == "failed" and previous.reason == reason:
        return interval
    return _RETRY_AFTER


async def _inventory_detail(
    session: AsyncSession, site_id: int, run: RunResult, current: Version | None
) -> dict[str, int]:
    # Read the stored inventory before the wholesale replace wipes it, so the
    # check row can carry cheap diff counts without a manifest differ.
    assert run.crawl_result is not None
    stored = {
        url: (content_hash, generation_input_hash)
        for url, content_hash, generation_input_hash in (
            await session.execute(
                select(Page.url, Page.content_hash, Page.generation_input_hash).where(
                    Page.site_id == site_id
                )
            )
        ).all()
    }
    fresh = {
        page.url: (page.extract.content_hash, page.extract.generation_input_hash)
        for page in run.crawl_result.pages
    }
    common = stored.keys() & fresh.keys()
    detail = {
        "pages_added": len(fresh.keys() - stored.keys()),
        "pages_removed": len(stored.keys() - fresh.keys()),
        "content_hash_changed": sum(1 for url in common if stored[url][0] != fresh[url][0]),
        "generation_input_hash_changed": sum(1 for url in common if stored[url][1] != fresh[url][1]),
    }
    # How much the rendered file grew or shrank, in utf-8 bytes. Only meaningful
    # once there is a prior version to measure against.
    if current is not None:
        detail["rendered_bytes_delta"] = len(run.text.encode("utf-8")) - len(
            current.rendered_text.encode("utf-8")
        )
    return detail


async def _replace_inventory(session: AsyncSession, site_id: int, run: RunResult) -> None:
    assert run.crawl_result is not None
    assert run.classify_result is not None
    await session.execute(delete(Page).where(Page.site_id == site_id))
    await session.flush()
    decisions = run.classify_result.decisions
    seen_at = utcnow()
    rows = []
    for page in run.crawl_result.pages:
        decision = decisions[page.url]
        extract = page.extract
        rows.append(
            Page(
                site_id=site_id,
                url=page.url,
                title=extract.title,
                meta_description=extract.meta_description,
                heading_outline=extract.headings,
                truncated_text=extract.truncated_text,
                content_hash=extract.content_hash,
                generation_input_hash=extract.generation_input_hash,
                description=extract.meta_description,
                description_source="extracted",
                bucket=decision.bucket,
                curation_score=decision.score,
                disposition=decision.disposition,
                last_seen_at=seen_at,
            )
        )
    session.add_all(rows)
    await session.flush()
