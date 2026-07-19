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

from api.enhancement import RenderCandidate, Source
from api.orm import Check, Page, Site, Version, utcnow
from llmstxt_core.classify import ClassifyResult
from llmstxt_core.discover import CrawlResult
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
    # True only for a held downgrade: an unchanged run whose deterministic
    # fallback would replace a better current artifact. The inventory refresh
    # reads this to keep the held version's model descriptions.
    held: bool = False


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
                    version=None, started_at=started_at, detail={"job_id": run.job_id},
                )
                site.next_check_at = utcnow() + bump
                return CloseoutResult("committed", "failed", run.reason or run.outcome)

            # The failure branch returned above, so the fields the success path
            # persists are all present past this point.
            assert run.crawl_result is not None
            assert run.classify_result is not None
            decision = decide_closeout(run, current)
            candidate = decision.candidate
            detail = await _inventory_detail(session, site_id, run, current, candidate)
            descriptions, sources = await _inventory_maps(session, site_id, run, decision)
            # Any run that leaves the current version published, whether an
            # explicit hold or simply nothing worth a new version, must keep its
            # generation baseline describing that version's inputs. Advancing the
            # stored hashes to this crawl would let a later identical crawl read
            # as unchanged and reuse the stale artifact forever.
            held_hashes = None if decision.publish else await _stored_generation_hashes(session, site_id)
            await _replace_inventory(session, site_id, run, descriptions, sources, held_hashes)
            version: Version | None = None
            if decision.publish:
                version = Version(
                    site_id=site_id,
                    number=1 if current is None else current.number + 1,
                    rendered_text=candidate.text,
                    render_manifest=asdict(candidate.manifest),
                    trigger=trigger,
                    generator_version=GENERATOR_VERSION,
                    pipeline_version=PIPELINE_VERSION,
                    enhancement_state=candidate.enhancement_state,
                    enhancement_detail=candidate.enhancement_detail,
                    degraded_reason=candidate.degraded_reason,
                    thin_share=run.classify_result.thin_density_share,
                )
                session.add(version)
                await session.flush()
            merged: dict[str, Any] = dict(detail)
            merged["job_id"] = run.job_id
            merged["enhancement_result"] = _enhancement_result(candidate)
            if decision.publish:
                merged["publish_reason"] = decision.publish_reason
            _write_check(
                session, site, trigger, "changed" if decision.publish else "unchanged", run.reason, run,
                version, started_at=started_at, detail=merged,
            )
            site.next_check_at = utcnow() + timedelta(seconds=site.check_interval_s)
            return CloseoutResult("committed", "changed" if decision.publish else "unchanged", run.reason)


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


def decide_closeout(run: RunResult, current: Version | None) -> CloseoutDecision:
    """The single publication authority: choose the candidate and whether it
    publishes.

    A valid enhanced candidate wins the selection. Publication then follows
    changed text, either version axis, or a material provenance improvement. A
    run whose generation inputs did not change, offering only a deterministic
    downgrade, holds the current enhanced or partial artifact instead of
    replacing it.
    """
    # A non-failure run always carries a deterministic candidate, so the enhanced
    # candidate wins when present and the deterministic one is the guaranteed floor.
    candidate = run.enhanced or run.deterministic
    assert candidate is not None
    if current is None:
        return CloseoutDecision(candidate, True, "initial")
    if (
        not run.generation_changed
        and current.enhancement_state in ("partial", "full")
        and candidate.enhancement_state == "none"
    ):
        return CloseoutDecision(candidate, False, None, held=True)
    if candidate.text != current.rendered_text:
        return CloseoutDecision(candidate, True, "rendered_text")
    if current.generator_version != GENERATOR_VERSION:
        return CloseoutDecision(candidate, True, "generator_version")
    if current.pipeline_version != PIPELINE_VERSION:
        return CloseoutDecision(candidate, True, "pipeline_version")
    if _provenance_improves(current, candidate):
        return CloseoutDecision(candidate, True, "enhancement_state")
    return CloseoutDecision(candidate, False, None)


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
    decision: CloseoutDecision,
) -> tuple[dict[str, str], dict[str, Source]]:
    # A held downgrade keeps the current artifact, so its stored model
    # descriptions must survive the inventory refresh rather than being
    # overwritten by the extracted fallback. Every other outcome writes the
    # selected candidate's descriptions.
    if not decision.held:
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
