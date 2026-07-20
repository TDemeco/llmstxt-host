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

from api.config import Settings
from api.enhancement import RenderCandidate, Source
from api.orm import Check, Page, Site, Version, utcnow
from llmstxt_core.classify import ClassifyResult
from llmstxt_core.discover import CrawlResult, PermanentLoss
from llmstxt_core.manifest_diff import diff_manifests
from llmstxt_core.pipeline import GENERATOR_VERSION, PIPELINE_VERSION

logger = logging.getLogger(__name__)

# Ranks the three enhancement states so a publish decision can tell an upgrade
# from a downgrade. A higher rank is a better artifact.
_STATE_RANK = {"none": 0, "partial": 1, "full": 2}

PublishReason = Literal[
    "initial",
    "rendered_text",
    "generator_version",
    "pipeline_version",
    "enhancement_state",
]

# What the closeout observed this run. update_pending marks a live hold: the
# model could not produce an enhanced file, so the site keeps serving the one
# it has.
CheckOutcome = Literal["changed", "unchanged", "update_pending"]

# Why the hold gave up and swapped in the deterministic file: a published page
# is confirmed gone, or the retry episode outlived its window.
ForcedFallback = Literal["confirmed_loss", "deadline"]

# The first retry after an episode opens comes fast, then the schedule falls
# back to the site's interval, clamped so it never overshoots the deadline.
_FIRST_PENDING_RETRY = timedelta(hours=1)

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


@dataclass(frozen=True)
class RunResult:
    """Everything close_run needs from a finished pipeline run.

    A successful run carries two candidates: the deterministic fallback, always
    built, and the enhanced one, present only when a valid synthesis rendered.
    The closeout picks between them and decides publication.
    """

    outcome: str            # the pipeline outcome, plus "failed" for a crash
                            # inside the task and for identity drift
    reason: str | None      # partial_crawl / truncated_content / failure
                            # reason (internal or identity_drift for "failed")
    deterministic: RenderCandidate | None
    enhanced: RenderCandidate | None
    crawl_result: CrawlResult | None
    classify_result: ClassifyResult | None
    observed_host: str | None   # canonical form of the crawl's final root host
    job_id: int
    # True when the crawl's generation inputs differ from the stored inventory.
    # Drives whether a failed enhancement upgrade holds the current artifact.
    generation_changed: bool
    # The final description and its source for every surviving page, from the
    # selected candidate. What the refreshed inventory records.
    inventory_descriptions: dict[str, str]
    inventory_description_sources: dict[str, Source]
    # True when enhanced is the current version's stored manifest re-rendered
    # with no model call, rather than a fresh synthesis. A reuse re-renders the
    # file already published, so it can never resolve a pending hold.
    enhanced_from_reuse: bool = False


@dataclass(frozen=True)
class GenerationBaseline:
    """The current published state a new run compares against before spending.

    Read once before enhancement so the run can detect an unchanged full site
    and reuse its stored manifest without any model call.
    """

    current_version: Version | None
    generation_hashes: dict[str, str]
    descriptions: dict[str, str]
    description_sources: dict[str, Source]


@dataclass(frozen=True)
class CloseoutDecision:
    """The sole publication authority's verdict for one run."""

    candidate: RenderCandidate
    publish: bool
    publish_reason: PublishReason | None
    check_outcome: CheckOutcome
    # Set on every check that belongs to a live pending episode: the instant the
    # episode opened, and the marker for why the model could not deliver.
    pending_since: datetime | None
    pending_reason: Literal["budget_hit", "llm_failed"] | None
    # forced_fallback is None both outside a hold and when the hold checked and
    # found nothing to force. forced_fallback_evaluated tells those two cases
    # apart.
    forced_fallback: ForcedFallback | None
    forced_fallback_evaluated: bool
    # How long until the next check for this site.
    next_check_in: timedelta


async def load_generation_baseline(engine: AsyncEngine, site_id: int) -> GenerationBaseline:
    """Read the current version and the stored inventory for a site.

    The generation hashes and stored descriptions let a run tell an unchanged
    full site from one that needs fresh model work, and let a held artifact keep
    its model descriptions when an upgrade attempt fails.
    """
    async with AsyncSession(engine, expire_on_commit=False) as session:
        current = (
            await session.execute(
                select(Version)
                .where(Version.site_id == site_id)
                .order_by(Version.number.desc())
                .limit(1)
            )
        ).scalars().first()
        rows = (
            await session.execute(
                select(Page.url, Page.generation_input_hash, Page.description, Page.description_source)
                .where(Page.site_id == site_id)
            )
        ).all()
    generation_hashes = {url: gen_hash for url, gen_hash, _, _ in rows}
    descriptions = {url: description for url, _, description, _ in rows}
    sources: dict[str, Source] = {
        url: ("llm" if source == "llm" else "extracted") for url, _, _, source in rows
    }
    return GenerationBaseline(current, generation_hashes, descriptions, sources)


@dataclass(frozen=True)
class CloseoutResult:
    """What close_run reports to the worker so it can write the terminal
    progress state. superseded means the run produced no durable outcome.
    committed carries the check outcome and its failure or degraded reason.
    Version existence is not carried: the progress endpoint derives that."""

    status: Literal["superseded", "committed"]
    check_outcome: Literal["changed", "unchanged", "failed"] | None = None
    reason: str | None = None


async def close_run(
    engine: AsyncEngine,
    site_id: int,
    run: RunResult,
    *,
    started_at: datetime,
    settings: Settings | None = None,
    trigger_override: Literal["manual"] | None = None,
) -> CloseoutResult:
    settings = settings or Settings()
    window = timedelta(hours=settings.llm_update_pending_max_hours)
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
            trigger = (
                trigger_override
                if trigger_override is not None
                else ("initial" if current is None else "scheduled")
            )

            # Another job already completed this cycle: the version is present
            # and the schedule has moved on, so this claim is a redundant twin.
            if current is not None and site.next_check_at > utcnow():
                logger.info("run for site %s superseded, skipping", site_id)
                return CloseoutResult("superseded")

            # One clock read for the whole closeout. The finish timestamp, the
            # schedule bump, and any pending marker all key off this instant, so a
            # stored pending_since equals the check's finished_at to the microsecond.
            now = utcnow()
            # Read once, before this run's own check row joins the session, and
            # share it: the retry ladder and the pending episode both need what
            # the last check recorded. Autoflush would otherwise let the query
            # see this run's own row as the previous one, turning a first
            # transient failure into an apparent repeat that waits the full
            # interval.
            previous = await _latest_check(session, site_id)
            active_since, active_reason = _active_episode(previous)

            if _is_failure(run, current):
                bump = _bump(previous, run, site)
                fail_detail: dict[str, Any] = {"job_id": run.job_id}
                if active_since is not None:
                    # A recheck that could not even crawl still belongs to the
                    # episode: carry the marker and honor the same deadline so one
                    # bad crawl does not make the hold forget itself.
                    fail_detail["pending_since"] = active_since.isoformat()
                    if active_reason is not None:
                        fail_detail["pending_reason"] = active_reason
                    bump = _clamp(bump, now, active_since, window)
                    fail_detail["next_retry_at"] = (now + bump).isoformat()
                if run.crawl_result is not None and run.crawl_result.permanent_losses:
                    fail_detail["permanent_losses"] = [asdict(loss) for loss in run.crawl_result.permanent_losses]
                _write_check(
                    session, site, trigger, "failed", run.reason or run.outcome, run,
                    version=None, started_at=started_at, finished_at=now, detail=fail_detail,
                )
                site.next_check_at = now + bump
                return CloseoutResult("committed", "failed", run.reason or run.outcome)

            # The failure branch returned above, so the fields the success path
            # persists are all present past this point.
            assert run.crawl_result is not None
            assert run.classify_result is not None
            decision = decide_closeout(
                run,
                current,
                active_pending_since=active_since,
                active_pending_reason=active_reason,
                now=now,
                interval=timedelta(seconds=site.check_interval_s),
                pending_window=window,
            )
            candidate = decision.candidate
            detail = await _inventory_detail(session, site_id, run, current, candidate)
            # Keep the current version's stored model descriptions only for a
            # plain deterministic downgrade hold. A pending episode and every
            # publication take this crawl's fresh observation instead.
            keep_stored = (
                decision.check_outcome == "unchanged"
                and candidate.enhancement_state == "none"
                and current is not None
                and current.enhancement_state in ("partial", "full")
            )
            descriptions, sources = await _inventory_maps(session, site_id, run, keep_stored)
            # Any run that leaves the current version published, whether an
            # explicit hold or simply nothing worth a new version, must keep its
            # generation baseline describing that version's inputs. Advancing the
            # stored hashes to this crawl would let a later identical crawl read
            # as unchanged and reuse the stale artifact forever.
            held_hashes = None if decision.publish else await _stored_generation_hashes(session, site_id)
            await _replace_inventory(session, site_id, run, descriptions, sources, held_hashes)
            version: Version | None = None
            if decision.publish:
                manifest = asdict(candidate.manifest)
                change_summary = None
                if current is not None:
                    change_summary = diff_manifests(current.render_manifest, manifest)
                    if (
                        len(change_summary) == 1
                        and (
                            current.generator_version != GENERATOR_VERSION
                            or current.pipeline_version != PIPELINE_VERSION
                        )
                    ):
                        change_summary["deployment_change"] = True
                    enhancement = _enhancement_change(
                        current.enhancement_state,
                        candidate.enhancement_state,
                    )
                    if enhancement is not None:
                        change_summary["enhancement"] = enhancement
                version = Version(
                    site_id=site_id,
                    number=1 if current is None else current.number + 1,
                    rendered_text=candidate.text,
                    render_manifest=manifest,
                    trigger=trigger,
                    generator_version=GENERATOR_VERSION,
                    pipeline_version=PIPELINE_VERSION,
                    enhancement_state=candidate.enhancement_state,
                    enhancement_detail=candidate.enhancement_detail,
                    degraded_reason=candidate.degraded_reason,
                    thin_share=run.classify_result.thin_density_share,
                    change_summary=change_summary,
                )
                session.add(version)
                await session.flush()
            merged: dict[str, Any] = dict(detail)
            merged["job_id"] = run.job_id
            merged["enhancement_result"] = _enhancement_result(candidate)
            merged["generation_changed"] = run.generation_changed
            merged["forced_fallback"] = decision.forced_fallback
            merged["forced_fallback_evaluated"] = decision.forced_fallback_evaluated
            if decision.pending_since is not None:
                merged["pending_since"] = decision.pending_since.isoformat()
                merged["pending_reason"] = decision.pending_reason
                merged["next_retry_at"] = (now + decision.next_check_in).isoformat()
            if run.crawl_result.permanent_losses:
                merged["permanent_losses"] = [asdict(loss) for loss in run.crawl_result.permanent_losses]
            if decision.publish:
                merged["publish_reason"] = decision.publish_reason
            _write_check(
                session, site, trigger, decision.check_outcome, run.reason, run,
                version, started_at=started_at, finished_at=now, detail=merged,
            )
            site.next_check_at = now + decision.next_check_in
            # The worker only knows a changed, unchanged, or failed terminal, so a
            # pending hold reports as unchanged: nothing new was published.
            return CloseoutResult(
                "committed", "changed" if decision.publish else "unchanged", run.reason
            )


def _enhancement_change(old: str, new: str) -> Literal["improved", "reverted"] | None:
    if old == new:
        return None
    return "improved" if _STATE_RANK[new] > _STATE_RANK[old] else "reverted"


def _provenance_improves(current: Version, candidate: RenderCandidate) -> bool:
    # A better enhancement state is an upgrade. So is clearing the primary
    # degradation reason while holding the same state: the artifact got cleaner.
    current_rank = _STATE_RANK[current.enhancement_state]
    candidate_rank = _STATE_RANK[candidate.enhancement_state]
    if candidate_rank > current_rank:
        return True
    return (
        candidate_rank == current_rank
        and current.degraded_reason is not None
        and candidate.degraded_reason is None
    )


def published_urls(current: Version) -> frozenset[str]:
    # The immutable manifest is the record of what the current artifact links.
    return frozenset(
        entry["url"]
        for section in current.render_manifest["sections"]
        for entry in section["entries"]
    )


def _published_losses(run: RunResult, current: Version) -> list[PermanentLoss]:
    # A loss counts only when the current file actually links the dead page,
    # under the URL as requested or the final URL a redirect served it under.
    assert run.crawl_result is not None
    published = published_urls(current)
    return [
        loss
        for loss in run.crawl_result.permanent_losses
        if loss.url in published or (loss.final_url is not None and loss.final_url in published)
    ]


def _clamp(delay: timedelta, now: datetime, since: datetime, window: timedelta) -> timedelta:
    # While the deadline is ahead, never schedule past it. Once it has passed,
    # plain backoff from now: scheduling against an old deadline would fire
    # every tick.
    deadline = since + window
    if deadline <= now:
        return delay
    return min(delay, deadline - now)


def _pending_reason(candidate: RenderCandidate) -> Literal["budget_hit", "llm_failed"] | None:
    # Why the model could not deliver, for the pending marker. A spend ceiling
    # outranks a plain failure so the banner can name the more specific cause.
    reasons = candidate.enhancement_detail.get("reasons", [])
    if "budget_hit" in reasons:
        return "budget_hit"
    if "llm_failed" in reasons:
        return "llm_failed"
    return None


def _publish(candidate: RenderCandidate, reason: PublishReason, interval: timedelta) -> CloseoutDecision:
    return CloseoutDecision(candidate, True, reason, "changed", None, None, None, False, interval)


def decide_closeout(
    run: RunResult,
    current: Version | None,
    *,
    active_pending_since: datetime | None,
    active_pending_reason: Literal["budget_hit", "llm_failed"] | None,
    now: datetime,
    interval: timedelta,
    pending_window: timedelta,
) -> CloseoutDecision:
    """The single publication authority: choose the candidate and whether it
    publishes.

    A valid enhanced candidate wins the selection. When only a deterministic
    downgrade is available over a better current artifact, the current file
    holds and a pending episode retries with backoff, until the model recovers,
    a published page is confirmed gone, or the retry window runs out.
    """
    # A non-failure run always carries a deterministic candidate, so the enhanced
    # candidate wins when present and the deterministic one is the guaranteed floor.
    candidate = run.enhanced or run.deterministic
    assert candidate is not None
    if current is None:
        return CloseoutDecision(
            candidate, True, "initial", "changed", None, None, None, False, interval
        )

    # A reused stored manifest is the held file re-rendered, not a recovery.
    # While an episode is live, ignore it and decide from the fresh deterministic
    # candidate, so the hold keeps running to its deadline or forces out the
    # deterministic file, instead of confirming unchanged and dropping the episode.
    if active_pending_since is not None and run.enhanced_from_reuse:
        candidate = run.deterministic
        assert candidate is not None

    held = (
        candidate.enhancement_state == "none"
        and current.enhancement_state in ("partial", "full")
    )
    if held:
        reason = _pending_reason(candidate)
        losses = _published_losses(run, current)
        overdue = (
            active_pending_since is not None
            and now >= active_pending_since + pending_window
        )
        if (losses or overdue) and candidate.text != current.rendered_text:
            # A confirmed dead page or an exhausted window forces the swap: the
            # served file is wrong, so the deterministic one goes out now.
            forced: ForcedFallback = "confirmed_loss" if losses else "deadline"
            return CloseoutDecision(
                candidate, True, "rendered_text", "changed", None, None, forced, True, interval
            )
        if losses or overdue:
            # The served file already equals the fallback, so there is nothing to
            # swap. Record the explicit result and end the episode.
            return CloseoutDecision(
                candidate, False, None, "unchanged", None, None, None, True, interval
            )
        if active_pending_since is not None:
            # A site that drifts back to its published baseline partway through an
            # episode still rides to the deadline, on purpose. Unchanged inputs
            # mid episode look identical to a stale file whose lost page already
            # left the inventory, so there is no safe way to end the hold early.
            return CloseoutDecision(
                candidate, False, None, "update_pending",
                active_pending_since, reason or active_pending_reason,
                None, True,
                _clamp(interval, now, active_pending_since, pending_window),
            )
        if run.generation_changed:
            return CloseoutDecision(
                candidate, False, None, "update_pending", now, reason, None, True,
                _clamp(_FIRST_PENDING_RETRY, now, now, pending_window),
            )
        # A failed enhancement retry on unchanged inputs holds the current
        # artifact with a plain warning: no episode and no deadline.
        return CloseoutDecision(
            candidate, False, None, "unchanged", None, None, None, True, interval
        )

    if candidate.text != current.rendered_text:
        return _publish(candidate, "rendered_text", interval)
    if current.generator_version != GENERATOR_VERSION:
        return _publish(candidate, "generator_version", interval)
    if current.pipeline_version != PIPELINE_VERSION:
        return _publish(candidate, "pipeline_version", interval)
    if _provenance_improves(current, candidate):
        return _publish(candidate, "enhancement_state", interval)
    return CloseoutDecision(
        candidate, False, None, "unchanged", None, None, None, False, interval
    )


def _enhancement_result(candidate: RenderCandidate) -> str:
    # What happened to enhancement this run, for the check record. A published
    # or held enhanced candidate reports its state, while a deterministic
    # fallback reports why the model did not produce one.
    if candidate.enhancement_state in ("full", "partial"):
        return candidate.enhancement_state
    reasons = candidate.enhancement_detail.get("reasons", [])
    if "partial_crawl" in reasons:
        return "not_run"
    if "budget_hit" in reasons:
        return "budget_skipped"
    return "unavailable"


async def _inventory_maps(
    session: AsyncSession,
    site_id: int,
    run: RunResult,
    keep_stored: bool,
) -> tuple[dict[str, str], dict[str, Source]]:
    # A held downgrade keeps the current artifact, so its stored model
    # descriptions must survive the inventory refresh rather than being
    # overwritten by the extracted fallback. Every other outcome writes the
    # selected candidate's descriptions.
    if not keep_stored:
        return run.inventory_descriptions, run.inventory_description_sources
    rows = (
        await session.execute(
            select(Page.url, Page.description, Page.description_source).where(
                Page.site_id == site_id
            )
        )
    ).all()
    descriptions = {url: description for url, description, _ in rows}
    sources: dict[str, Source] = {
        url: ("llm" if source == "llm" else "extracted") for url, _, source in rows
    }
    return descriptions, sources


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
    finished_at: datetime,
    detail: dict[str, Any] | None = None,
) -> None:
    body: dict[str, Any] = dict(detail or {})
    if run.observed_host is not None:
        body["observed_host"] = run.observed_host
    session.add(
        Check(
            site_id=site.id,
            started_at=started_at,
            finished_at=finished_at,
            trigger=trigger,
            outcome=outcome,
            reason=reason,
            detail=body,
            version_id=version.id if version else None,
        )
    )


async def _latest_check(session: AsyncSession, site_id: int) -> Check | None:
    # Ordered by id, not finished_at: every closeout for a site commits under
    # the same site row lock, so a higher id is always the later check, and a
    # backward clock step cannot resurrect a cleared episode marker by looking
    # newer.
    return (
        await session.execute(
            select(Check)
            .where(Check.site_id == site_id)
            .order_by(Check.id.desc())
            .limit(1)
        )
    ).scalars().first()


def _active_episode(
    previous: Check | None,
) -> tuple[datetime | None, Literal["budget_hit", "llm_failed"] | None]:
    # A pending episode is live only while the last check still carries its
    # marker. A publication or a valid enhanced result wrote a detail without
    # one, which ends the episode. The stored detail is a boundary, so a marker
    # that is missing, not a string, or unparseable reads as no episode rather
    # than raising and stalling the closeout, and a reason outside the two known
    # values drops to None.
    if previous is None:
        return None, None
    raw = previous.detail.get("pending_since")
    if not isinstance(raw, str):
        return None, None
    try:
        pending_since = datetime.fromisoformat(raw)
    except ValueError:
        return None, None
    reason = previous.detail.get("pending_reason")
    return pending_since, reason if reason in ("budget_hit", "llm_failed") else None


async def episode_active(engine: AsyncEngine, site_id: int) -> bool:
    # True while the latest check still carries a pending episode marker. The
    # pipeline reads this before enhancement so a held site retries the model
    # each cycle instead of reusing the held manifest and never noticing the
    # model come back.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        previous = await _latest_check(session, site_id)
    since, _ = _active_episode(previous)
    return since is not None


def _bump(previous: Check | None, run: RunResult, site: Site) -> timedelta:
    reason = run.reason or run.outcome
    interval = timedelta(seconds=site.check_interval_s)
    if reason not in _TRANSIENT_REASONS:
        return interval
    # The immediately preceding check decides the ladder. A run only forfeits its
    # early retry when the check right before it already failed the same way, so a
    # success in between resets the ladder and the next failure retries fast. A
    # repeat of the same transient reason falls back to the interval, so a dead
    # site costs one attempt per day.
    if previous is not None and previous.outcome == "failed" and previous.reason == reason:
        return interval
    return _RETRY_AFTER


async def _inventory_detail(
    session: AsyncSession,
    site_id: int,
    run: RunResult,
    current: Version | None,
    candidate: RenderCandidate,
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
        detail["rendered_bytes_delta"] = len(candidate.text.encode("utf-8")) - len(
            current.rendered_text.encode("utf-8")
        )
    return detail


async def _stored_generation_hashes(session: AsyncSession, site_id: int) -> dict[str, str]:
    # The generation baseline the current version keeps when this run does not
    # publish, read before the replace wipes it, keyed by url so each surviving
    # page can carry its own hash forward.
    rows = (
        await session.execute(
            select(Page.url, Page.generation_input_hash).where(Page.site_id == site_id)
        )
    ).all()
    return {url: gen_hash for url, gen_hash in rows}


async def _replace_inventory(
    session: AsyncSession,
    site_id: int,
    run: RunResult,
    descriptions: dict[str, str],
    sources: dict[str, Source],
    held_hashes: dict[str, str] | None = None,
) -> None:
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
        # A surviving page carries the selected candidate's final description and
        # source. Everything else keeps its extracted meta text.
        description = descriptions.get(page.url, extract.meta_description)
        source = sources.get(page.url, "extracted")
        # When this run does not publish, the generation baseline stays what it
        # was so the reuse predicate keeps comparing against the published
        # inputs, not this latest crawl. Every other column mirrors the crawl
        # and refreshes.
        generation_input_hash = (
            held_hashes.get(page.url, extract.generation_input_hash)
            if held_hashes is not None
            else extract.generation_input_hash
        )
        rows.append(
            Page(
                site_id=site_id,
                url=page.url,
                title=extract.title,
                meta_description=extract.meta_description,
                heading_outline=extract.headings,
                truncated_text=extract.truncated_text,
                content_hash=extract.content_hash,
                generation_input_hash=generation_input_hash,
                description=description,
                description_source=source,
                bucket=decision.bucket,
                curation_score=decision.score,
                disposition=decision.disposition,
                last_seen_at=seen_at,
            )
        )
    session.add_all(rows)
    await session.flush()
