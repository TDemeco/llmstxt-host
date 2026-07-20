import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from support import TEST_DB_URL, backdate, pages, versions
from test_change_summary_migration import _load_migration
from test_classify import page, result_of

from api import store
from api.config import Settings
from api.enhancement import RenderCandidate
from api.orm import Check, Page, Site, Version, utcnow
from api.store import (
    CloseoutResult,
    RunResult,
    canonical_host,
    close_run,
    decide_closeout,
    episode_active,
    load_generation_baseline,
)
from llmstxt_core.classify import classify
from llmstxt_core.discover import CrawlResult, PermanentLoss
from llmstxt_core.manifest_diff import diff_manifests
from llmstxt_core.models import ManifestEntry, RenderManifest, Section
from llmstxt_core.pipeline import GENERATOR_VERSION, PIPELINE_VERSION, build_manifest

ROOT = "https://s.test/"
DOCS = "https://s.test/docs/intro"
GUIDE = "https://s.test/docs/guide"


# --- fixtures for run inputs ------------------------------------------------

def site_pages():
    return [
        page(ROOT),
        page("https://s.test/docs/intro"),
        page("https://s.test/docs/guide"),
    ]


def site_pages_hashed(gen_hash):
    # The same page set with a moved generation baseline. Titles and descriptions
    # are untouched, so a render over these pages stays byte identical.
    built = site_pages()
    for p in built:
        p.extract.generation_input_hash = gen_hash
    return built


def _detail(*reasons):
    # The enhancement detail shape every candidate carries, with whatever
    # degradation reasons a test wants recorded.
    return {
        "reasons": list(reasons),
        "provider": None,
        "describe": {"model": None, "attempted": False, "needed": 0, "cache_hits": 0, "generated": 0, "fallback": 0},
        "synthesize": {"model": None, "attempted": False, "succeeded": False},
    }


def _extracted(crawl, classified):
    decisions = classified.decisions
    descriptions, sources = {}, {}
    for p in crawl.pages:
        if decisions[p.url].disposition in ("keep", "optional"):
            descriptions[p.url] = " ".join(p.extract.meta_description.split())
            sources[p.url] = "extracted"
    return descriptions, sources


def llm_maps(crawl, classified):
    # Model written descriptions for every surviving page, so a seeded full
    # version carries llm sourced inventory to preserve on a failed upgrade.
    decisions = classified.decisions
    descriptions, sources = {}, {}
    for p in crawl.pages:
        if decisions[p.url].disposition in ("keep", "optional"):
            descriptions[p.url] = f"Model written description for {p.url} with plenty of detail."
            sources[p.url] = "llm"
    return descriptions, sources


def enhanced_candidate(crawl, classified, *, text, state="full", degraded=None):
    descriptions, sources = llm_maps(crawl, classified)
    return RenderCandidate(
        text=text,
        manifest=build_manifest(crawl, classified),
        enhancement_state=state,
        enhancement_detail=_detail(*([degraded] if degraded else [])),
        degraded_reason=degraded,
        descriptions=descriptions,
        description_sources=sources,
    )


def make_run(
    *, outcome="succeeded", reason=None, observed_host=None, text="v1", pages=None,
    enhanced=None, generation_changed=True, state="none", degraded=None, detail=None,
):
    crawl = result_of(*(pages or site_pages()), root_url=ROOT)
    classified = classify(crawl)
    manifest = build_manifest(crawl, classified)
    extracted, extracted_sources = _extracted(crawl, classified)
    if degraded is None and reason in ("partial_crawl", "truncated_content"):
        degraded = reason
    if detail is None:
        detail = _detail(*([degraded] if degraded else []))
    deterministic = RenderCandidate(
        text=text,
        manifest=manifest,
        enhancement_state=state,
        enhancement_detail=detail,
        degraded_reason=degraded,
        descriptions=extracted,
        description_sources=extracted_sources,
    )
    inventory_descriptions = enhanced.descriptions if enhanced is not None else extracted
    inventory_sources = enhanced.description_sources if enhanced is not None else extracted_sources
    return RunResult(
        outcome=outcome,
        reason=reason,
        deterministic=deterministic,
        enhanced=enhanced,
        crawl_result=crawl,
        classify_result=classified,
        observed_host=observed_host,
        job_id=1,
        generation_changed=generation_changed,
        inventory_descriptions=inventory_descriptions,
        inventory_description_sources=inventory_sources,
    )


def failed_run(*, outcome="render_invalid", reason=None, observed_host=None):
    # A run that fell over before rendering carries no candidate at all.
    return RunResult(
        outcome=outcome,
        reason=reason,
        deterministic=None,
        enhanced=None,
        crawl_result=None,
        classify_result=None,
        observed_host=observed_host,
        job_id=1,
        generation_changed=False,
        inventory_descriptions={},
        inventory_description_sources={},
    )


# --- db helpers -------------------------------------------------------------

async def new_site(engine, *, host="s.test", interval=86400):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host=host, root_url=ROOT, check_interval_s=interval)
            session.add(site)
        return site.id


async def checks(engine, site_id):
    async with AsyncSession(engine) as session:
        return list(
            (
                await session.execute(
                    select(Check).where(Check.site_id == site_id).order_by(Check.id)
                )
            ).scalars()
        )


async def get_site(engine, site_id):
    async with AsyncSession(engine) as session:
        return await session.get(Site, site_id)


def _row_dicts(model, rows):
    return [{c.name: getattr(r, c.name) for c in model.__table__.columns} for r in rows]


async def page_rows(engine, site_id):
    # Every column of every page row, so a rollback check can prove the bytes
    # are untouched rather than trusting a couple of fields.
    async with AsyncSession(engine) as session:
        rows = (
            await session.execute(
                select(Page).where(Page.site_id == site_id).order_by(Page.url)
            )
        ).scalars().all()
        return _row_dicts(Page, rows)


async def version_rows(engine, site_id):
    async with AsyncSession(engine) as session:
        rows = (
            await session.execute(
                select(Version).where(Version.site_id == site_id).order_by(Version.number)
            )
        ).scalars().all()
        return _row_dicts(Version, rows)


async def update_current_version(engine, site_id, **values):
    async with AsyncSession(engine) as session:
        async with session.begin():
            current = (
                await session.execute(
                    select(Version)
                    .where(Version.site_id == site_id)
                    .order_by(Version.number.desc())
                    .limit(1)
                )
            ).scalar_one()
            for key, value in values.items():
                setattr(current, key, value)


def with_manifest(run, manifest):
    if run.enhanced is not None:
        return replace(run, enhanced=replace(run.enhanced, manifest=manifest))
    assert run.deterministic is not None
    return replace(run, deterministic=replace(run.deterministic, manifest=manifest))


def summary_manifest(*entries, summary="Summary"):
    return RenderManifest(
        site_name="Example",
        summary=summary,
        sections=[Section(name="Docs", entries=list(entries))],
    )


# --- closeout decision tests (pure logic, no database) ----------------------

DEAD = "https://s.test/gone"
MOVED = "https://s.test/old-link"
TARGET = "https://s.test/target"
OLD = "https://s.test/old"
NEW = "https://s.test/new"
NEVER_PUBLISHED = "https://s.test/never"

WINDOW = timedelta(hours=72)
NOW = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
INTERVAL = timedelta(days=1)


def _manifest():
    return RenderManifest(site_name="s", summary="s", sections=[])


def candidate(text, *, state="none", degraded=None, reasons=()):
    marks = list(reasons) if reasons else ([degraded] if degraded else [])
    return RenderCandidate(
        text=text,
        manifest=_manifest(),
        enhancement_state=state,
        enhancement_detail=_detail(*marks),
        degraded_reason=degraded,
        descriptions={},
        description_sources={},
    )


def version(text, *, gen=GENERATOR_VERSION, pipe=PIPELINE_VERSION, state="none", degraded=None, urls=()):
    # render_manifest is what published_urls reads. With no urls it holds an
    # empty section, so a loss check finds nothing.
    manifest = {"sections": [{"entries": [{"url": u} for u in urls]}]} if urls else {"sections": []}
    return Version(
        rendered_text=text, render_manifest=manifest, generator_version=gen,
        pipeline_version=pipe, enhancement_state=state, degraded_reason=degraded,
    )


def _bare_crawl(permanent_losses):
    # The smallest CrawlResult the pure decision reads: only its loss list
    # matters, so every page and counter field stays empty.
    return CrawlResult(
        pages=[], root_url=ROOT, discovery="sitemap", discovered=0, attempted=0,
        fetched=0, kept=0, non_html=[], errors=[], diagnostics=[], root_error=False,
        robots_denied=False, limit_hit=None, permanent_losses=list(permanent_losses),
    )


def successful_run(cand, *, generation_changed, permanent_losses=()):
    return RunResult(
        outcome="succeeded", reason=None, deterministic=cand, enhanced=None,
        crawl_result=_bare_crawl(permanent_losses), classify_result=None,
        observed_host=None, job_id=1, generation_changed=generation_changed,
        inventory_descriptions={}, inventory_description_sources={},
    )


def decide(run, current, *, since=None, since_reason=None, at=NOW):
    return decide_closeout(
        run, current,
        active_pending_since=since, active_pending_reason=since_reason,
        now=at, interval=INTERVAL, pending_window=WINDOW,
    )


@pytest.mark.parametrize(
    ("current", "cand", "publish", "reason"),
    [
        (None, candidate("same", state="none"), True, "initial"),
        (version("old", state="full"), candidate("new", state="full"), True, "rendered_text"),
        (version("same", gen="gen-0", state="full"), candidate("same", state="full"), True, "generator_version"),
        (version("same", pipe="pipe-0", state="full"), candidate("same", state="full"), True, "pipeline_version"),
        (version("same", state="none"), candidate("same", state="full"), True, "enhancement_state"),
        (version("same", state="partial"), candidate("same", state="full"), True, "enhancement_state"),
        (version("same", state="full"), candidate("same", state="partial"), False, None),
    ],
)
def test_publish_ladder(current, cand, publish, reason):
    decision = decide(successful_run(cand, generation_changed=True), current)
    assert (decision.publish, decision.publish_reason) == (publish, reason)


def test_clearing_primary_degradation_publishes_at_same_state():
    current = version("same", state="full", degraded="truncated_content")
    cleared = candidate("same", state="full", degraded=None)
    decision = decide(successful_run(cleared, generation_changed=False), current)
    assert (decision.publish, decision.publish_reason) == (True, "enhancement_state")


def test_changed_inputs_without_synthesis_start_a_pending_episode():
    current = version("enhanced body", state="full")
    fallback = candidate("deterministic body", state="none", reasons=["llm_failed"])
    decision = decide(successful_run(fallback, generation_changed=True), current)
    assert decision.publish is False
    assert decision.check_outcome == "update_pending"
    assert decision.pending_since == NOW
    assert decision.pending_reason == "llm_failed"
    assert decision.forced_fallback is None
    assert decision.forced_fallback_evaluated is True
    assert decision.next_check_in == timedelta(hours=1)


def test_continuing_episode_copies_the_marker_and_uses_the_interval():
    since = NOW - timedelta(hours=10)
    decision = decide(
        successful_run(candidate("det", state="none", reasons=["llm_failed"]),
                       generation_changed=False),
        version("enhanced", state="full"),
        since=since, since_reason="llm_failed",
    )
    assert decision.check_outcome == "update_pending"
    assert decision.pending_since == since
    assert decision.next_check_in == INTERVAL


def test_episode_schedule_clamps_to_the_deadline():
    # Sit 30 minutes short of the 72 hour deadline. The clamped remainder can only
    # come from the deadline math: a bug reusing the 1 hour first retry would miss.
    since = NOW - timedelta(hours=71.5)
    decision = decide(
        successful_run(candidate("det", state="none", reasons=["llm_failed"]),
                       generation_changed=False),
        version("enhanced", state="full"),
        since=since, since_reason="llm_failed",
    )
    assert decision.next_check_in == timedelta(minutes=30)


def test_one_second_before_the_deadline_still_holds():
    since = NOW - WINDOW + timedelta(seconds=1)
    decision = decide(
        successful_run(candidate("det", state="none", reasons=["llm_failed"]),
                       generation_changed=False),
        version("enhanced", state="full"),
        since=since, since_reason="llm_failed",
    )
    assert decision.publish is False
    assert decision.check_outcome == "update_pending"


def test_deadline_reached_publishes_deterministic_fallback():
    since = NOW - WINDOW
    decision = decide(
        successful_run(candidate("det", state="none", reasons=["llm_failed"]),
                       generation_changed=False),
        version("enhanced", state="full"),
        since=since, since_reason="llm_failed",
    )
    assert (decision.publish, decision.publish_reason) == (True, "rendered_text")
    assert decision.forced_fallback == "deadline"
    assert decision.pending_since is None


def test_forced_condition_with_byte_identical_fallback_clears_without_publishing():
    # Nothing to swap when the served text already equals the fallback, so the
    # episode ends without minting a duplicate version.
    since = NOW - WINDOW
    current = version("same body", state="full")
    decision = decide(
        successful_run(candidate("same body", state="none", reasons=["llm_failed"]),
                       generation_changed=False),
        current, since=since, since_reason="llm_failed",
    )
    assert decision.publish is False
    assert decision.check_outcome == "unchanged"
    assert decision.pending_since is None


def test_confirmed_loss_of_a_published_url_forces_fallback_immediately():
    current = version("enhanced body", state="full", urls=[ROOT, DEAD])
    run = successful_run(
        candidate("det", state="none", reasons=["llm_failed"]),
        generation_changed=True,
        permanent_losses=[PermanentLoss(url=DEAD, kind="http_404")],
    )
    decision = decide(run, current)
    assert (decision.publish, decision.forced_fallback) == (True, "confirmed_loss")


def test_loss_matching_only_the_final_url_form_still_forces():
    # The page was published under the final form of a redirect, and the recheck
    # reached it through the old link. Either form confirms.
    current = version("enhanced body", state="full", urls=[ROOT, TARGET])
    run = successful_run(
        candidate("det", state="none", reasons=["llm_failed"]),
        generation_changed=True,
        permanent_losses=[PermanentLoss(url=MOVED, kind="http_404", final_url=TARGET)],
    )
    assert decide(run, current).forced_fallback == "confirmed_loss"


def test_confirmed_loss_forces_even_with_unchanged_inputs():
    # The lost URL can leave the inventory on an earlier refresh, so this crawl's
    # inputs match the stored hashes while the served file still links a confirmed
    # dead page. It still swaps.
    current = version("enhanced body", state="full", urls=[ROOT, DEAD])
    run = successful_run(
        candidate("det", state="none", reasons=["llm_failed"]),
        generation_changed=False,
        permanent_losses=[PermanentLoss(url=DEAD, kind="http_404")],
    )
    assert decide(run, current).forced_fallback == "confirmed_loss"


def test_confirmed_loss_forces_over_an_unchanged_partial_artifact():
    # An unchanged enhancement retry gets no deadline clock, but a confirmed
    # loss still forces the swap regardless.
    current = version("partial body", state="partial", urls=[ROOT, DEAD])
    run = successful_run(
        candidate("det", state="none", reasons=["llm_failed"]),
        generation_changed=False,
        permanent_losses=[PermanentLoss(url=DEAD, kind="http_404")],
    )
    assert decide(run, current).forced_fallback == "confirmed_loss"


def test_loss_of_an_unpublished_url_does_not_force():
    current = version("enhanced body", state="full", urls=[ROOT])
    run = successful_run(
        candidate("det", state="none", reasons=["llm_failed"]),
        generation_changed=True,
        permanent_losses=[PermanentLoss(url=NEVER_PUBLISHED, kind="http_404")],
    )
    assert decide(run, current).check_outcome == "update_pending"


def test_canonical_replacement_of_a_published_url_forces():
    current = version("enhanced body", state="full", urls=[ROOT, OLD])
    run = successful_run(
        candidate("det", state="none", reasons=["llm_failed"]),
        generation_changed=True,
        permanent_losses=[
            PermanentLoss(url=OLD, kind="canonical_replacement", replacement=NEW)
        ],
    )
    assert decide(run, current).forced_fallback == "confirmed_loss"


def test_valid_enhanced_candidate_clears_pending_without_publishing():
    # A byte identical enhanced retry publishes nothing, but the explicit result
    # ends the episode.
    current = version("enhanced body", state="full")
    enhanced = candidate("enhanced body", state="full")
    decision = decide(
        successful_run(enhanced, generation_changed=False),
        current, since=NOW - timedelta(hours=5), since_reason="llm_failed",
    )
    assert decision.publish is False
    assert decision.check_outcome == "unchanged"
    assert decision.pending_since is None


def test_unchanged_enhancement_retry_never_starts_an_episode():
    # A failed retry on unchanged inputs holds the partial artifact with a plain
    # warning: no episode, no deadline.
    current = version("partial body", state="partial")
    decision = decide(
        successful_run(candidate("det", state="none", reasons=["llm_failed"]),
                       generation_changed=False),
        current,
    )
    assert decision.check_outcome == "unchanged"
    assert decision.pending_since is None


def test_deterministic_current_publishes_fresh_deterministic_immediately():
    # No enhancement quality to preserve, so no hold and no episode.
    current = version("old det", state="none")
    decision = decide(
        successful_run(candidate("new det", state="none", reasons=["llm_failed"]),
                       generation_changed=True),
        current,
    )
    assert (decision.publish, decision.publish_reason) == (True, "rendered_text")
    assert decision.check_outcome == "changed"


def test_budget_reason_wins_over_llm_failed_in_the_marker():
    decision = decide(
        successful_run(candidate("det", state="none", reasons=["budget_hit", "llm_failed"]),
                       generation_changed=True),
        version("enhanced", state="full"),
    )
    assert decision.pending_reason == "budget_hit"


def reuse_run(enhanced, deterministic, *, from_reuse):
    # A run that carries both candidates: the enhanced one and the deterministic
    # floor. from_reuse marks the enhanced candidate as a re-render of the current
    # stored manifest rather than a fresh synthesis.
    return RunResult(
        outcome="succeeded", reason=None, deterministic=deterministic, enhanced=enhanced,
        crawl_result=_bare_crawl(()), classify_result=None, observed_host=None, job_id=1,
        generation_changed=False, inventory_descriptions={}, inventory_description_sources={},
        enhanced_from_reuse=from_reuse,
    )


def test_reused_manifest_does_not_clear_an_active_episode():
    # A reused full candidate re-renders the held file, so its text matches the
    # current version. During a live episode it must not read as a recovery that
    # ends the hold: the episode continues carrying its original open time.
    since = NOW - timedelta(hours=5)
    current = version("enhanced body", state="full")
    reused = candidate("enhanced body", state="full")
    fresh_det = candidate("fresh deterministic", state="none", reasons=["llm_failed"])
    decision = decide(
        reuse_run(reused, fresh_det, from_reuse=True),
        current, since=since, since_reason="llm_failed",
    )
    assert decision.publish is False
    assert decision.check_outcome == "update_pending"
    assert decision.pending_since == since


def test_fresh_full_still_clears_the_episode():
    # The guard is specific to the reuse path. A genuine fresh full whose text
    # differs from the current file still publishes and ends the episode.
    since = NOW - timedelta(hours=5)
    current = version("enhanced body", state="full")
    fresh_full = candidate("genuinely new body", state="full")
    fresh_det = candidate("fresh deterministic", state="none", reasons=["llm_failed"])
    decision = decide(
        reuse_run(fresh_full, fresh_det, from_reuse=False),
        current, since=since, since_reason="llm_failed",
    )
    assert decision.publish is True
    assert decision.check_outcome == "changed"
    assert decision.pending_since is None


# --- closeout tests ---------------------------------------------------------

async def test_initial_run_publishes_version_one(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1]
    assert rows[0].rendered_text == "one"
    assert rows[0].trigger == "initial"
    assert rows[0].generator_version == GENERATOR_VERSION
    assert rows[0].change_summary is None
    check = (await checks(engine, site_id))[-1]
    assert check.trigger == "initial"
    assert check.outcome == "changed"
    assert check.detail["publish_reason"] == "initial"
    assert check.detail["pages_added"] == len(site_pages())
    assert check.version_id == rows[0].id


async def test_manual_first_run_records_manual_trigger(engine):
    site_id = await new_site(engine)
    await close_run(
        engine,
        site_id,
        make_run(text="one"),
        started_at=utcnow(),
        trigger_override="manual",
    )

    row = (await versions(engine, site_id))[0]
    check = (await checks(engine, site_id))[-1]
    assert row.number == 1
    assert row.trigger == "manual"
    assert check.trigger == "manual"
    assert check.version_id == row.id


async def test_closeout_writes_thin_share_on_published_version(engine):
    site_id = await new_site(engine)
    # Every crawled page reads sparse on density, so the classify share is 1.0
    # and the published version records it.
    thin = [page(ROOT, density=0.01), page("https://s.test/docs/a", density=0.01)]
    await close_run(engine, site_id, make_run(text="one", pages=thin), started_at=utcnow())

    rows = await versions(engine, site_id)
    assert rows[0].thin_share == 1.0


async def test_identical_render_does_not_publish_or_compute_summary(engine, monkeypatch):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())
    await backdate(engine, site_id)

    def fail_diff(old, new):
        raise AssertionError("nonpublishing closeout computed a summary")

    monkeypatch.setattr(store, "diff_manifests", fail_diff)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())

    assert [v.number for v in await versions(engine, site_id)] == [1]
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "unchanged"
    assert "publish_reason" not in last.detail
    assert last.version_id is None


async def test_manual_unchanged_run_records_manual_trigger(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())
    await backdate(engine, site_id)

    await close_run(
        engine,
        site_id,
        make_run(text="same"),
        started_at=utcnow(),
        trigger_override="manual",
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    check = (await checks(engine, site_id))[-1]
    assert check.trigger == "manual"
    assert check.outcome == "unchanged"
    assert check.version_id is None


async def test_changed_render_uses_scheduled_and_manual_triggers(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].rendered_text == "two"
    assert rows[1].trigger == "scheduled"
    check = (await checks(engine, site_id))[-1]
    assert check.trigger == "scheduled"
    assert check.detail["publish_reason"] == "rendered_text"

    await backdate(engine, site_id)
    await close_run(
        engine,
        site_id,
        make_run(text="three"),
        started_at=utcnow(),
        trigger_override="manual",
    )

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2, 3]
    assert rows[2].trigger == "manual"
    check = (await checks(engine, site_id))[-1]
    assert check.trigger == "manual"
    assert check.version_id == rows[2].id


async def test_semantic_publication_stores_the_manifest_diff(engine):
    site_id = await new_site(engine)
    old_manifest = summary_manifest(
        ManifestEntry(url="https://s.test/a", name="A"),
        summary="Old summary",
    )
    new_manifest = summary_manifest(
        ManifestEntry(url="https://s.test/a", name="A"),
        ManifestEntry(url="https://s.test/b", name="B"),
        summary="New summary",
    )
    await close_run(
        engine,
        site_id,
        with_manifest(make_run(text="one"), old_manifest),
        started_at=utcnow(),
    )
    await backdate(engine, site_id)
    await close_run(
        engine,
        site_id,
        with_manifest(make_run(text="two"), new_manifest),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert rows[1].change_summary == {
        "schema": 1,
        "entries_added": {"count": 1, "urls": ["https://s.test/b"]},
        "summary_reworded": True,
    }


async def test_cleared_degradation_with_identical_manifest_stores_bare_summary(engine):
    site_id = await new_site(engine)
    crawl = result_of(*site_pages(), root_url=ROOT)
    classified = classify(crawl)
    degraded = enhanced_candidate(
        crawl,
        classified,
        text="body",
        state="full",
        degraded="truncated_content",
    )
    await close_run(
        engine,
        site_id,
        make_run(text="body", enhanced=degraded),
        started_at=utcnow(),
    )
    await backdate(engine, site_id)
    improved = enhanced_candidate(crawl, classified, text="body", state="full")
    await close_run(
        engine,
        site_id,
        make_run(text="body", enhanced=improved, generation_changed=False),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert rows[1].change_summary == {"schema": 1}


@pytest.mark.parametrize(
    ("field", "old_value"),
    [("generator_version", "gen-0"), ("pipeline_version", "pipe-0")],
)
async def test_version_constant_only_publication_marks_deployment_change(
    engine, field, old_value
):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())
    await backdate(engine, site_id)
    await update_current_version(engine, site_id, **{field: old_value})

    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())

    rows = await versions(engine, site_id)
    assert rows[1].change_summary == {"schema": 1, "deployment_change": True}


async def test_version_constant_and_enhancement_change_store_both_flags(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="same", state="none"), started_at=utcnow())
    await backdate(engine, site_id)
    await update_current_version(engine, site_id, generator_version="gen-0")
    crawl = result_of(*site_pages(), root_url=ROOT)
    classified = classify(crawl)
    enhanced = enhanced_candidate(crawl, classified, text="same", state="full")

    await close_run(
        engine,
        site_id,
        make_run(text="same", enhanced=enhanced, generation_changed=False),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert rows[1].change_summary == {
        "schema": 1,
        "deployment_change": True,
        "enhancement": "improved",
    }


async def test_semantic_change_omits_deployment_flag_for_version_constant_change(engine):
    site_id = await new_site(engine)
    old_manifest = summary_manifest(ManifestEntry(url="https://s.test/a", name="A"))
    new_manifest = summary_manifest(
        ManifestEntry(url="https://s.test/a", name="A"),
        ManifestEntry(url="https://s.test/b", name="B"),
    )
    await close_run(
        engine,
        site_id,
        with_manifest(make_run(text="one"), old_manifest),
        started_at=utcnow(),
    )
    await backdate(engine, site_id)
    await update_current_version(engine, site_id, pipeline_version="pipe-0")

    await close_run(
        engine,
        site_id,
        with_manifest(make_run(text="two"), new_manifest),
        started_at=utcnow(),
    )

    summary = (await versions(engine, site_id))[1].change_summary
    assert summary["entries_added"] == {
        "count": 1,
        "urls": ["https://s.test/b"],
    }
    assert "deployment_change" not in summary


async def test_byte_identical_enhancement_rise_stores_improved_flag(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="body", state="none"), started_at=utcnow())
    await backdate(engine, site_id)
    crawl = result_of(*site_pages(), root_url=ROOT)
    classified = classify(crawl)
    enhanced = enhanced_candidate(crawl, classified, text="body", state="full")

    await close_run(
        engine,
        site_id,
        make_run(text="body", enhanced=enhanced, generation_changed=False),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert rows[1].change_summary == {"schema": 1, "enhancement": "improved"}


async def test_enhancement_fall_stores_reverted_flag(engine):
    site_id = await new_site(engine)
    crawl, classified = await _seed_full_version(engine, site_id, text="full body")
    await backdate(engine, site_id)
    partial = enhanced_candidate(crawl, classified, text="partial body", state="partial")

    await close_run(
        engine,
        site_id,
        make_run(text="partial body", enhanced=partial, generation_changed=False),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert rows[1].change_summary == {"schema": 1, "enhancement": "reverted"}


@pytest.mark.parametrize(
    ("case", "candidate_state"),
    [
        ("deployment", "none"),
        ("enhancement_rise", "full"),
        ("enhancement_fall", "partial"),
        ("forced_fallback", "none"),
    ],
)
async def test_frozen_migration_summary_matches_live_publication(
    engine, case, candidate_state
):
    if case == "forced_fallback":
        await seed_enhanced_version_and_pages(engine, urls=[ROOT, DOCS])
        site_id = SITE_ID
        run = pending_run(
            generation_changed=True,
            pages=[ROOT],
            permanent_losses=[PermanentLoss(url=DOCS, kind="http_404")],
        )
        await close_run(engine, site_id, run, started_at=utcnow(), settings=settings())
    else:
        site_id = await new_site(engine)
        if case == "deployment":
            await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())
            await backdate(engine, site_id)
            await update_current_version(engine, site_id, generator_version="gen-0")
            run = make_run(text="same")
        elif case == "enhancement_rise":
            await close_run(
                engine,
                site_id,
                make_run(text="same", state="none"),
                started_at=utcnow(),
            )
            await backdate(engine, site_id)
            crawl = result_of(*site_pages(), root_url=ROOT)
            classified = classify(crawl)
            run = make_run(
                text="same",
                enhanced=enhanced_candidate(crawl, classified, text="same", state="full"),
                generation_changed=False,
            )
        else:
            crawl, classified = await _seed_full_version(engine, site_id, text="full")
            await backdate(engine, site_id)
            run = make_run(
                text="partial",
                enhanced=enhanced_candidate(
                    crawl,
                    classified,
                    text="partial",
                    state="partial",
                ),
                generation_changed=False,
            )
        await close_run(engine, site_id, run, started_at=utcnow())

    previous, current = await versions(engine, site_id)
    assert current.generator_version == GENERATOR_VERSION
    assert current.pipeline_version == PIPELINE_VERSION
    assert current.enhancement_state == candidate_state
    migration = _load_migration()
    frozen = migration._frozen_diff_manifests(
        previous.render_manifest,
        current.render_manifest,
    )
    migration._apply_frozen_flags(
        frozen,
        {
            "generator_version": previous.generator_version,
            "pipeline_version": previous.pipeline_version,
            "enhancement_state": previous.enhancement_state,
        },
        {
            "generator_version": current.generator_version,
            "pipeline_version": current.pipeline_version,
            "enhancement_state": current.enhancement_state,
        },
    )
    assert current.change_summary == frozen


def test_frozen_migration_uses_stored_constants_for_historical_rows():
    migration = _load_migration()
    manifest = asdict(summary_manifest(ManifestEntry(url="https://s.test/a", name="A")))
    frozen = migration._frozen_diff_manifests(manifest, manifest)

    migration._apply_frozen_flags(
        frozen,
        {
            "generator_version": "gen-0",
            "pipeline_version": "pipe-0",
            "enhancement_state": "none",
        },
        {
            "generator_version": "gen-0",
            "pipeline_version": "pipe-0",
            "enhancement_state": "none",
        },
    )

    assert frozen == {"schema": 1}


async def test_manifest_diff_error_rolls_back_and_propagates(engine, monkeypatch):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    before = await version_rows(engine, site_id)

    def fail_diff(old, new):
        raise RuntimeError("manifest diff failed")

    monkeypatch.setattr(store, "diff_manifests", fail_diff)
    with pytest.raises(RuntimeError, match="manifest diff failed"):
        await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    assert await version_rows(engine, site_id) == before


async def test_changed_render_records_rendered_bytes_delta(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    # The very first run has nothing to measure against, so no delta is recorded.
    assert "rendered_bytes_delta" not in (await checks(engine, site_id))[-1].detail

    await backdate(engine, site_id)
    await close_run(engine, site_id, make_run(text="one plus more"), started_at=utcnow())

    detail = (await checks(engine, site_id))[-1].detail
    assert detail["rendered_bytes_delta"] == len(b"one plus more") - len(b"one")


async def test_generator_bump_publishes_over_identical_text(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="frozen"), started_at=utcnow())
    await backdate(engine, site_id)
    # Pretend the live version came from an older renderer.
    await update_current_version(engine, site_id, generator_version="gen-0")

    await close_run(engine, site_id, make_run(text="frozen"), started_at=utcnow())

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].generator_version == GENERATOR_VERSION
    assert (await checks(engine, site_id))[-1].detail["publish_reason"] == "generator_version"


async def test_render_invalid_writes_failed_check_and_leaves_state(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    before = {(p.url, p.content_hash) for p in await pages(engine, site_id)}

    await close_run(engine, site_id, failed_run(outcome="render_invalid"), started_at=utcnow())

    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert {(p.url, p.content_hash) for p in await pages(engine, site_id)} == before
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "failed"
    assert last.reason == "render_invalid"
    assert last.version_id is None


async def test_manual_failed_run_records_manual_trigger(engine):
    site_id = await new_site(engine)
    await close_run(
        engine,
        site_id,
        failed_run(outcome="render_invalid"),
        started_at=utcnow(),
        trigger_override="manual",
    )

    assert await versions(engine, site_id) == []
    check = (await checks(engine, site_id))[-1]
    assert check.trigger == "manual"
    assert check.outcome == "failed"
    assert check.version_id is None


async def test_partial_crawl_without_version_publishes_flagged(engine):
    site_id = await new_site(engine)
    await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="partial_crawl", text="one"),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1]
    assert rows[0].degraded_reason == "partial_crawl"
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "changed"
    assert last.reason == "partial_crawl"


async def test_partial_crawl_over_complete_version_fails_and_preserves(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    before = {(p.url, p.content_hash, p.generation_input_hash) for p in await pages(engine, site_id)}

    await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="partial_crawl", text="two"),
        started_at=utcnow(),
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert {(p.url, p.content_hash, p.generation_input_hash) for p in await pages(engine, site_id)} == before
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "failed"
    assert last.reason == "partial_crawl"


async def test_truncated_content_publishes_then_holds_on_repeat(engine):
    site_id = await new_site(engine)
    await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="truncated_content", text="big"),
        started_at=utcnow(),
    )
    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1]
    assert rows[0].degraded_reason == "truncated_content"

    await backdate(engine, site_id)
    await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="truncated_content", text="big"),
        started_at=utcnow(),
    )
    assert [v.number for v in await versions(engine, site_id)] == [1]
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "unchanged"
    assert last.reason == "truncated_content"


async def test_no_change_run_still_refreshes_inventory(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())
    await backdate(engine, site_id)
    # A body changed under the site without moving the rendered file. Corrupt a
    # stored hash by hand and prove the next run corrects it with no new version.
    target = "https://s.test/docs/intro"
    async with AsyncSession(engine) as session:
        async with session.begin():
            row = (await session.execute(select(Page).where(Page.url == target))).scalar_one()
            row.content_hash = "stale"

    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())

    assert [v.number for v in await versions(engine, site_id)] == [1]
    fresh = {p.url: p.content_hash for p in await pages(engine, site_id)}
    assert fresh[target] == "c"
    assert (await checks(engine, site_id))[-1].detail["content_hash_changed"] == 1


async def test_superseded_twin_returns_without_writes(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    checks_before = len(await checks(engine, site_id))
    pages_before = await page_rows(engine, site_id)
    next_before = (await get_site(engine, site_id)).next_check_at

    # next_check_at is in the future from the first run, so the twin bails.
    await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert len(await checks(engine, site_id)) == checks_before
    # The early return touches nothing: every inventory column and the schedule stand.
    assert await page_rows(engine, site_id) == pages_before
    assert (await get_site(engine, site_id)).next_check_at == next_before


async def test_zero_version_site_with_future_next_check_still_runs(engine):
    # A fresh row is due immediately, but even with a future schedule the
    # superseded rule must not fire while no version exists.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host="s.test", root_url=ROOT, next_check_at=utcnow() + timedelta(days=1))
            session.add(site)
        site_id = site.id

    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())

    assert [v.number for v in await versions(engine, site_id)] == [1]


async def test_drift_to_sibling_completes_and_records_observed_host(engine):
    site_id = await new_site(engine)
    await close_run(
        engine, site_id,
        make_run(text="one", observed_host="www.s.test"),
        started_at=utcnow(),
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert (await checks(engine, site_id))[-1].detail["observed_host"] == "www.s.test"


async def test_drift_to_foreign_host_fails_and_records_observed_host(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    before = {(p.url, p.content_hash) for p in await pages(engine, site_id)}

    await close_run(
        engine, site_id,
        failed_run(outcome="failed", reason="identity_drift", observed_host="evil.test"),
        started_at=utcnow(),
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert {(p.url, p.content_hash) for p in await pages(engine, site_id)} == before
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "failed"
    assert last.reason == "identity_drift"
    assert last.detail["observed_host"] == "evil.test"


def transient_run(reason):
    # partial_crawl only counts as a failure over an existing version, and it
    # arrives as a degraded success. The other two arrive as hard failures whose
    # outcome is the reason itself.
    if reason == "partial_crawl":
        return make_run(outcome="succeeded_degraded", reason="partial_crawl", text="one")
    return failed_run(outcome=reason)


@pytest.mark.parametrize("reason", ["unreachable", "timeout_budget", "partial_crawl"])
async def test_transient_first_failure_retries_soon_then_repeat_backs_off(engine, reason):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())

    # First failure after a success: the previous check reason differs, so this
    # earns the short retry. If the bump read the check row it is about to write,
    # it would see this same reason and back off a full interval instead.
    await backdate(engine, site_id)
    await close_run(engine, site_id, transient_run(reason), started_at=utcnow())
    soon = (await get_site(engine, site_id)).next_check_at - utcnow()
    assert timedelta(minutes=50) < soon < timedelta(hours=2)

    # A repeat of the same transient reason falls back to the full interval.
    await backdate(engine, site_id)
    await close_run(engine, site_id, transient_run(reason), started_at=utcnow())
    later = (await get_site(engine, site_id)).next_check_at - utcnow()
    assert later > timedelta(hours=20)


async def test_degraded_publish_then_first_partial_failure_retries_soon(engine):
    # A degraded initial publish records reason partial_crawl on a changed
    # check. The next partial crawl fails over that version. The retry ladder
    # counts only prior failures, so this first failure still earns the short
    # retry rather than reading the earlier success as a repeat.
    site_id = await new_site(engine)
    await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="partial_crawl", text="one"),
        started_at=utcnow(),
    )
    assert (await checks(engine, site_id))[-1].outcome == "changed"

    await backdate(engine, site_id)
    await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="partial_crawl", text="two"),
        started_at=utcnow(),
    )
    assert (await checks(engine, site_id))[-1].outcome == "failed"
    soon = (await get_site(engine, site_id)).next_check_at - utcnow()
    assert timedelta(minutes=50) < soon < timedelta(hours=2)


async def test_transient_failure_after_recovery_retries_soon(engine):
    # A success between two identical transient failures resets the ladder. The
    # second failure looks at the check right before it, which succeeded, so it
    # earns the short retry again rather than backing off a full interval.
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())

    await backdate(engine, site_id)
    await close_run(engine, site_id, failed_run(outcome="unreachable"), started_at=utcnow())
    first = (await get_site(engine, site_id)).next_check_at - utcnow()
    assert timedelta(minutes=50) < first < timedelta(hours=2)

    await backdate(engine, site_id)
    await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())
    assert (await checks(engine, site_id))[-1].outcome == "changed"

    await backdate(engine, site_id)
    await close_run(engine, site_id, failed_run(outcome="unreachable"), started_at=utcnow())
    again = (await get_site(engine, site_id)).next_check_at - utcnow()
    assert timedelta(minutes=50) < again < timedelta(hours=2)


async def test_fault_after_inventory_replace_rolls_back_whole_run(engine, monkeypatch):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    pages_before = await page_rows(engine, site_id)
    versions_before = await version_rows(engine, site_id)

    def boom(*args, **kwargs):
        raise RuntimeError("promotion write failed")

    monkeypatch.setattr(store, "_write_check", boom)

    with pytest.raises(RuntimeError):
        await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    # The inventory delete and insert and any version write share the run's one
    # transaction, so the fault leaves pages and versions byte for byte as they
    # were, every column intact, and no check row lands.
    assert await page_rows(engine, site_id) == pages_before
    assert await version_rows(engine, site_id) == versions_before
    assert len(await checks(engine, site_id)) == 1


async def test_second_run_renumbers_off_the_committed_version(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    # The second run reloads current under the row lock, so it numbers off the
    # committed version instead of minting a duplicate number one.
    await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    assert [v.number for v in await versions(engine, site_id)] == [1, 2]


async def test_concurrent_runs_serialize_on_the_row_lock(engine, monkeypatch):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)

    # Force a real overlap instead of hoping the scheduler interleaves them. The
    # winner takes the row lock and parks inside its transaction until the loser
    # has had time to issue its own FOR UPDATE and block behind it.
    holding = asyncio.Event()
    let_go = asyncio.Event()
    real_replace = store._replace_inventory

    async def parked_replace(session, sid, run, descriptions, sources, held_hashes=None):
        holding.set()
        await let_go.wait()
        await real_replace(session, sid, run, descriptions, sources, held_hashes)

    monkeypatch.setattr(store, "_replace_inventory", parked_replace)

    async def winner():
        await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    async def loser():
        await holding.wait()
        await close_run(engine, site_id, make_run(text="three"), started_at=utcnow())

    def loser_is_blocked():
        # A side connection sees the loser parked on its FOR UPDATE: an ungranted
        # lock whose backend is waiting on a Lock event. Fresh per poll so no
        # pooled handle hides the wait.
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            return conn.execute(
                "select count(*) from pg_locks l "
                "join pg_stat_activity a on l.pid = a.pid "
                "where not l.granted and a.wait_event_type = 'Lock'"
            ).fetchone()[0] > 0

    async def release_once_loser_is_blocked():
        await holding.wait()
        # Wait for the loser's FOR UPDATE to actually block behind the winner
        # rather than guessing at a sleep. The deadline turns a regression that
        # lets both run free into a loud failure instead of a hang.
        deadline = utcnow() + timedelta(seconds=10)
        while not await asyncio.to_thread(loser_is_blocked):
            if utcnow() > deadline:
                raise AssertionError("loser never blocked on the row lock")
            await asyncio.sleep(0.02)
        # The loser is blocking on FOR UPDATE now. Let the winner commit and hand
        # the lock over.
        let_go.set()

    await asyncio.gather(winner(), loser(), release_once_loser_is_blocked())

    # The lock serialized them: the winner minted version 2, and the loser read
    # the winner's committed schedule under the lock and returned superseded, so
    # no duplicate number 2 exists and no IntegrityError fires.
    assert [v.number for v in await versions(engine, site_id)] == [1, 2]

    # Neutralize the superseded guard by backdating after the winner committed,
    # then prove the next run re-evaluates the gate under the lock: it numbers
    # off the committed version 2 rather than minting a second number 2.
    await backdate(engine, site_id)
    await close_run(engine, site_id, make_run(text="four"), started_at=utcnow())
    assert [v.number for v in await versions(engine, site_id)] == [1, 2, 3]


# --- enhancement provenance and inventory preservation ----------------------

async def _seed_full_version(engine, site_id, *, text="enhanced body"):
    # Publish a full enhanced version so later tests can exercise upgrades,
    # holds, and the baseline read against a real stored artifact.
    crawl = result_of(*site_pages(), root_url=ROOT)
    classified = classify(crawl)
    enhanced = enhanced_candidate(crawl, classified, text=text)
    await close_run(engine, site_id, make_run(text=text, enhanced=enhanced), started_at=utcnow())
    return crawl, classified


async def test_initial_partial_crawl_records_none_state_and_reason(engine):
    site_id = await new_site(engine)
    await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="partial_crawl", text="one"),
        started_at=utcnow(),
    )
    v = (await versions(engine, site_id))[0]
    assert v.enhancement_state == "none"
    assert v.degraded_reason == "partial_crawl"
    assert v.enhancement_detail["reasons"] == ["partial_crawl"]


async def test_check_detail_records_job_id_and_enhancement_result(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    detail = (await checks(engine, site_id))[-1].detail
    assert detail["job_id"] == 1
    # A deterministic candidate with no valid synthesis reports unavailable.
    assert detail["enhancement_result"] == "unavailable"


async def test_failed_run_check_records_job_id(engine):
    # A crashed or failing run must still leave its job id on the check, so its
    # llm_calls rows stay joinable from the check that recorded the failure.
    site_id = await new_site(engine)
    await close_run(engine, site_id, failed_run(outcome="unreachable"), started_at=utcnow())
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "failed"
    assert last.detail["job_id"] == 1


async def test_held_upgrade_preserves_generation_baseline(engine):
    # A held version stays published, so its stored generation baseline must not
    # advance to the fresh crawl. Otherwise a later identical crawl reads as
    # unchanged and the fast path reuses the stale artifact forever.
    site_id = await new_site(engine)
    await _seed_full_version(engine, site_id, text="enhanced body")
    baseline = {p.url: p.generation_input_hash for p in await pages(engine, site_id)}
    assert set(baseline.values()) == {"g"}
    await backdate(engine, site_id)

    # Inputs moved to "b" and the model was unavailable, but the render is byte
    # identical, so the full version holds rather than downgrading to deterministic.
    await close_run(
        engine, site_id,
        make_run(
            text="enhanced body", state="none", degraded="llm_failed",
            generation_changed=True, pages=site_pages_hashed("b"),
        ),
        started_at=utcnow(),
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    held = {p.url: p.generation_input_hash for p in await pages(engine, site_id)}
    assert held == baseline


async def test_seeded_full_version_reports_full_enhancement_result(engine):
    site_id = await new_site(engine)
    await _seed_full_version(engine, site_id)
    assert (await checks(engine, site_id))[-1].detail["enhancement_result"] == "full"


async def test_load_generation_baseline_reads_current_and_llm_inventory(engine):
    site_id = await new_site(engine)
    crawl, classified = await _seed_full_version(engine, site_id)
    baseline = await load_generation_baseline(engine, site_id)
    assert baseline.current_version is not None
    assert baseline.current_version.enhancement_state == "full"
    docs = "https://s.test/docs/intro"
    assert baseline.description_sources[docs] == "llm"
    assert baseline.descriptions[docs].startswith("Model written")
    assert baseline.generation_hashes[docs] == "g"


async def test_failed_upgrade_holds_current_and_preserves_llm_inventory(engine):
    site_id = await new_site(engine)
    await _seed_full_version(engine, site_id)
    await backdate(engine, site_id)

    # A later run cannot enhance and offers only deterministic output, but the
    # inputs are unchanged, so the full artifact holds and its model
    # descriptions survive the inventory refresh.
    await close_run(
        engine, site_id,
        make_run(text="deterministic body", state="none", degraded="llm_failed", generation_changed=False),
        started_at=utcnow(),
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "unchanged"
    sources = {p.description_source for p in await pages(engine, site_id) if p.disposition in ("keep", "optional")}
    assert "llm" in sources


async def test_changed_input_model_failure_starts_pending_episode(engine, monkeypatch):
    site_id = await new_site(engine)
    await _seed_full_version(engine, site_id)
    await backdate(engine, site_id)

    def fail_diff(old, new):
        raise AssertionError("pending closeout computed a summary")

    monkeypatch.setattr(store, "diff_manifests", fail_diff)
    # Inputs changed and the model failed. The full artifact holds and a pending
    # episode opens rather than downgrading straight to deterministic output.
    await close_run(
        engine, site_id,
        make_run(text="brand new deterministic", state="none", degraded="llm_failed", generation_changed=True),
        started_at=utcnow(),
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "update_pending"
    assert last.detail["pending_reason"] == "llm_failed"
    assert datetime.fromisoformat(last.detail["pending_since"]) == last.finished_at


async def test_manual_pending_run_records_manual_trigger(engine):
    site_id = await new_site(engine)
    await _seed_full_version(engine, site_id)
    await backdate(engine, site_id)

    await close_run(
        engine,
        site_id,
        make_run(
            text="brand new deterministic",
            state="none",
            degraded="llm_failed",
            generation_changed=True,
        ),
        started_at=utcnow(),
        trigger_override="manual",
    )

    assert [v.number for v in await versions(engine, site_id)] == [1]
    check = (await checks(engine, site_id))[-1]
    assert check.trigger == "manual"
    assert check.outcome == "update_pending"
    assert check.version_id is None


async def test_byte_identical_enhancement_upgrade_publishes(engine):
    site_id = await new_site(engine)
    # First a deterministic version, then a full one over identical bytes and
    # unchanged inputs. Provenance alone motivates the new version.
    await close_run(engine, site_id, make_run(text="body", state="none"), started_at=utcnow())
    await backdate(engine, site_id)
    crawl = result_of(*site_pages(), root_url=ROOT)
    classified = classify(crawl)
    enhanced = enhanced_candidate(crawl, classified, text="body")
    await close_run(
        engine, site_id,
        make_run(text="body", enhanced=enhanced, generation_changed=False),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].enhancement_state == "full"
    assert (await checks(engine, site_id))[-1].detail["publish_reason"] == "enhancement_state"


async def test_pipeline_bump_publishes_over_identical_text(engine):
    site_id = await new_site(engine)
    crawl, classified = await _seed_full_version(engine, site_id, text="frozen")
    await backdate(engine, site_id)
    # Pretend the live version came from an older pipeline.
    await update_current_version(engine, site_id, pipeline_version="pipe-0")

    enhanced = enhanced_candidate(crawl, classified, text="frozen")
    await close_run(
        engine, site_id,
        make_run(text="frozen", enhanced=enhanced, generation_changed=False),
        started_at=utcnow(),
    )

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].pipeline_version == PIPELINE_VERSION
    assert (await checks(engine, site_id))[-1].detail["publish_reason"] == "pipeline_version"


def test_canonical_host_table():
    assert canonical_host("Example.COM.") == "example.com"
    assert canonical_host("xn--bcher-kva.ch") == "xn--bcher-kva.ch"
    assert canonical_host("2001:db8::443") == "2001:db8::443"
    assert canonical_host("site.test.") == "site.test"
    assert canonical_host("site.test") == "site.test"


# --- close_run return value -------------------------------------------------


async def test_superseded_twin_returns_superseded_result(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    pages_before = await page_rows(engine, site_id)
    checks_before = len(await checks(engine, site_id))

    # next_check_at is still in the future, so the twin bails without writing.
    result = await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    assert result == CloseoutResult("superseded")
    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert await page_rows(engine, site_id) == pages_before
    assert len(await checks(engine, site_id)) == checks_before


async def test_first_run_returns_committed_changed(engine):
    site_id = await new_site(engine)
    result = await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())

    assert result == CloseoutResult("committed", "changed", None)
    assert [v.number for v in await versions(engine, site_id)] == [1]


async def test_identical_recheck_returns_committed_unchanged(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())
    await backdate(engine, site_id)
    result = await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())

    assert result == CloseoutResult("committed", "unchanged", None)
    assert [v.number for v in await versions(engine, site_id)] == [1]


async def test_degraded_truncated_publish_then_recheck_return_reason(engine):
    site_id = await new_site(engine)
    first = await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="truncated_content", text="big"),
        started_at=utcnow(),
    )
    assert first == CloseoutResult("committed", "changed", "truncated_content")

    await backdate(engine, site_id)
    again = await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="truncated_content", text="big"),
        started_at=utcnow(),
    )
    assert again == CloseoutResult("committed", "unchanged", "truncated_content")


async def test_render_invalid_returns_committed_failed(engine):
    site_id = await new_site(engine)
    result = await close_run(
        engine, site_id, failed_run(outcome="render_invalid"), started_at=utcnow()
    )

    assert result == CloseoutResult("committed", "failed", "render_invalid")
    assert await versions(engine, site_id) == []
    assert await pages(engine, site_id) == []


async def test_partial_crawl_over_version_returns_committed_failed(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    result = await close_run(
        engine, site_id,
        make_run(outcome="succeeded_degraded", reason="partial_crawl", text="two"),
        started_at=utcnow(),
    )

    assert result == CloseoutResult("committed", "failed", "partial_crawl")
    assert [v.number for v in await versions(engine, site_id)] == [1]


# --- pending episode wiring -------------------------------------------------

SITE_ID = 1


def settings():
    return Settings(llm_update_pending_max_hours=72)


async def seed_enhanced_version_and_pages(engine, *, urls):
    # A site plus a full enhanced version 1 whose manifest carries the urls, and
    # a matching page row for each with an llm sourced description. Backdated so
    # the next close_run is due rather than superseded.
    built = [page(u) for u in urls]
    crawl = result_of(*built, root_url=ROOT)
    classified = classify(crawl)
    manifest = build_manifest(crawl, classified)
    decisions = classified.decisions
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            session.add(
                Site(id=SITE_ID, host="s.test", root_url=ROOT, next_check_at=utcnow() - timedelta(days=2))
            )
            # The page rows carry site_id as a plain value, so nothing tells the
            # unit of work to insert the site first. Flush it before they land.
            await session.flush()
            session.add(
                Version(
                    site_id=SITE_ID, number=1, rendered_text="enhanced body",
                    render_manifest=asdict(manifest), trigger="initial",
                    generator_version=GENERATOR_VERSION, pipeline_version=PIPELINE_VERSION,
                    enhancement_state="full", enhancement_detail={"reasons": []},
                )
            )
            for p in built:
                decision = decisions[p.url]
                extract = p.extract
                session.add(
                    Page(
                        site_id=SITE_ID, url=p.url, title=extract.title,
                        meta_description=extract.meta_description, heading_outline=extract.headings,
                        truncated_text=extract.truncated_text, content_hash=extract.content_hash,
                        generation_input_hash=extract.generation_input_hash,
                        description=f"Model text for {p.url}", description_source="llm",
                        bucket=decision.bucket, curation_score=decision.score, disposition=decision.disposition,
                    )
                )


async def seed_pending_episode(engine, *, pending_since, inventory=None, reason="llm_failed"):
    urls = list(inventory) if inventory else [ROOT, DOCS]
    await seed_enhanced_version_and_pages(engine, urls=urls)
    if inventory:
        async with AsyncSession(engine) as session:
            async with session.begin():
                for url, (gen_hash, desc) in inventory.items():
                    row = (
                        await session.execute(
                            select(Page).where(Page.site_id == SITE_ID, Page.url == url)
                        )
                    ).scalar_one()
                    row.generation_input_hash = gen_hash
                    row.description = desc
                    row.description_source = "llm"
    # The latest check marks the episode: recent finish, marker pointing back to
    # when the outage opened.
    async with AsyncSession(engine) as session:
        async with session.begin():
            session.add(
                Check(
                    site_id=SITE_ID, started_at=pending_since, finished_at=utcnow(),
                    trigger="scheduled", outcome="update_pending", reason=None,
                    detail={"job_id": 1, "pending_since": pending_since.isoformat(), "pending_reason": reason},
                    version_id=None,
                )
            )


def pending_run(*, generation_changed, pages, permanent_losses=(), text="pending det"):
    # A complete crawl that could only produce deterministic output. When pages
    # is a dict of url to hash and description pairs the run carries those
    # descriptions as its fresh inventory, so a continuing episode can prove the
    # map refresh.
    built = [page(u) for u in pages]
    if isinstance(pages, dict):
        by_url = {p.url: p for p in built}
        for url, (gen_hash, _desc) in pages.items():
            by_url[url].extract.generation_input_hash = gen_hash
    crawl = result_of(*built, root_url=ROOT)
    crawl.permanent_losses = list(permanent_losses)
    classified = classify(crawl)
    manifest = build_manifest(crawl, classified)
    extracted, extracted_sources = _extracted(crawl, classified)
    if isinstance(pages, dict):
        descriptions = {url: desc for url, (_h, desc) in pages.items()}
        sources = {url: "extracted" for url in pages}
    else:
        descriptions, sources = extracted, extracted_sources
    deterministic = RenderCandidate(
        text=text, manifest=manifest, enhancement_state="none",
        enhancement_detail=_detail("llm_failed"), degraded_reason="llm_failed",
        descriptions=extracted, description_sources=extracted_sources,
    )
    return RunResult(
        outcome="succeeded", reason=None, deterministic=deterministic, enhanced=None,
        crawl_result=crawl, classify_result=classified, observed_host=None, job_id=1,
        generation_changed=generation_changed,
        inventory_descriptions=descriptions, inventory_description_sources=sources,
    )


def partial_crawl_run(*, permanent_losses=(), pages=None):
    built = [page(u) for u in (pages or [ROOT, DOCS])]
    crawl = result_of(*built, root_url=ROOT)
    crawl.permanent_losses = list(permanent_losses)
    classified = classify(crawl)
    manifest = build_manifest(crawl, classified)
    extracted, extracted_sources = _extracted(crawl, classified)
    deterministic = RenderCandidate(
        text="partial", manifest=manifest, enhancement_state="none",
        enhancement_detail=_detail("partial_crawl"), degraded_reason="partial_crawl",
        descriptions=extracted, description_sources=extracted_sources,
    )
    return RunResult(
        outcome="succeeded_degraded", reason="partial_crawl", deterministic=deterministic,
        enhanced=None, crawl_result=crawl, classify_result=classified, observed_host=None,
        job_id=1, generation_changed=False,
        inventory_descriptions=extracted, inventory_description_sources=extracted_sources,
    )


async def version_count(engine, site_id):
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(func.count()).select_from(Version).where(Version.site_id == site_id)
            )
        ).scalar_one()


async def inventory_urls(engine, site_id):
    return {p.url for p in await pages(engine, site_id)}


async def inventory_descriptions(engine, site_id):
    return {p.url: p.description for p in await pages(engine, site_id)}


async def latest_check(engine, site_id):
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(Check).where(Check.site_id == site_id).order_by(Check.id.desc()).limit(1)
            )
        ).scalar_one()


async def load_site(engine, site_id):
    async with AsyncSession(engine) as session:
        return await session.get(Site, site_id)


async def _add_check(engine, *, detail, outcome="update_pending"):
    async with AsyncSession(engine) as session:
        async with session.begin():
            session.add(
                Check(
                    site_id=SITE_ID, started_at=utcnow(), finished_at=utcnow(),
                    trigger="scheduled", outcome=outcome, reason=None, detail=detail,
                    version_id=None,
                )
            )


@pytest.mark.parametrize("bad_since", ["not-a-timestamp", 12345])
async def test_episode_active_tolerates_a_malformed_marker(engine, bad_since):
    # A backfilled or hand edited row can leave the newest check with a
    # pending_since that does not parse, or is not a string at all. The reader
    # treats the stored detail as a boundary and reports no episode rather than
    # raising, so the pipeline probe keeps working.
    await seed_enhanced_version_and_pages(engine, urls=[ROOT, DOCS])
    await _add_check(engine, detail={"pending_since": bad_since, "pending_reason": "llm_failed"})
    assert await episode_active(engine, SITE_ID) is False


async def test_close_run_survives_a_malformed_pending_marker(engine):
    # The closeout reads the same marker outside its own try block, so an
    # unguarded parse would raise there, commit no check, and leave next_check_at
    # unmoved: every later retry would crash the same way and the site could
    # never recover. A malformed marker must read as no episode and let the run
    # close out normally.
    await seed_enhanced_version_and_pages(engine, urls=[ROOT, DOCS])
    await _add_check(engine, detail={"pending_since": "not-a-timestamp", "pending_reason": "llm_failed"})
    run = pending_run(generation_changed=True, pages=[ROOT, DOCS])
    result = await close_run(engine, SITE_ID, run, started_at=utcnow(), settings=settings())
    assert result.status == "committed"
    # No prior episode carried over, so this run opens a fresh one from now.
    check = await latest_check(engine, SITE_ID)
    assert check.outcome == "update_pending"
    assert datetime.fromisoformat(check.detail["pending_since"]) == check.finished_at


async def test_update_pending_refreshes_inventory_without_a_version(engine):
    await seed_enhanced_version_and_pages(engine, urls=[ROOT, DOCS])
    run = pending_run(generation_changed=True, pages=[ROOT, DOCS, GUIDE])
    result = await close_run(engine, SITE_ID, run, started_at=utcnow(), settings=settings())
    assert result == CloseoutResult("committed", "unchanged", run.reason)
    assert await version_count(engine, SITE_ID) == 1
    assert await inventory_urls(engine, SITE_ID) == {ROOT, DOCS, GUIDE}
    check = await latest_check(engine, SITE_ID)
    assert check.outcome == "update_pending"
    assert datetime.fromisoformat(check.detail["pending_since"]) == check.finished_at


async def test_continuing_episode_still_refreshes_description_maps(engine):
    since = utcnow() - timedelta(hours=5)
    await seed_pending_episode(
        engine, pending_since=since,
        inventory={ROOT: ("hash-r", "old model text"), DOCS: ("hash-d", "old model text")},
    )
    run = pending_run(
        generation_changed=False,
        pages={ROOT: ("hash-r", "fresh extracted"), DOCS: ("hash-d", "fresh extracted")},
    )
    await close_run(engine, SITE_ID, run, started_at=utcnow(), settings=settings())
    descriptions = await inventory_descriptions(engine, SITE_ID)
    assert descriptions[DOCS] == "fresh extracted"
    check = await latest_check(engine, SITE_ID)
    assert check.outcome == "update_pending"
    assert datetime.fromisoformat(check.detail["pending_since"]) == since


async def test_update_pending_check_detail_carries_the_full_marker(engine):
    await seed_enhanced_version_and_pages(engine, urls=[ROOT, DOCS])
    run = pending_run(generation_changed=True, pages=[ROOT, DOCS])
    await close_run(engine, SITE_ID, run, started_at=utcnow(), settings=settings())
    detail = (await latest_check(engine, SITE_ID)).detail
    assert detail["pending_reason"] == "llm_failed"
    assert detail["forced_fallback_evaluated"] is True
    assert detail["generation_changed"] is True
    assert detail["job_id"] == 1
    assert "next_retry_at" in detail


async def test_clears_pending_uses_the_runs_fresh_maps(engine):
    # A valid enhanced retry ends the episode and takes the run's descriptions,
    # not the stored ones, since the artifact really is being rebuilt.
    since = utcnow() - timedelta(hours=5)
    await seed_pending_episode(
        engine, pending_since=since,
        inventory={ROOT: ("hash-r", "old model text"), DOCS: ("hash-d", "old model text")},
    )
    crawl = result_of(page(ROOT), page(DOCS), root_url=ROOT)
    classified = classify(crawl)
    enhanced = enhanced_candidate(crawl, classified, text="enhanced body")
    run = make_run(text="enhanced body", pages=[page(ROOT), page(DOCS)], enhanced=enhanced, generation_changed=False)
    await close_run(engine, SITE_ID, run, started_at=utcnow(), settings=settings())
    check = await latest_check(engine, SITE_ID)
    assert check.outcome == "unchanged"
    assert "pending_since" not in check.detail
    sources = {p.description_source for p in await pages(engine, SITE_ID)}
    assert sources == {"llm"}
    # The text itself must be the run's rebuild, not the seeded model text. A
    # wrongly kept stored map would leave "old model text" in place and pass the
    # source check alone.
    descriptions = await inventory_descriptions(engine, SITE_ID)
    assert descriptions[DOCS] == f"Model written description for {DOCS} with plenty of detail."


async def test_partial_crawl_with_a_published_loss_still_holds(engine):
    # The lost page is one the seeded manifest actually links, so the loss really
    # is a published one. A partial crawl still cannot be trusted to swap, so the
    # run holds instead of forcing the fallback out.
    await seed_pending_episode(engine, pending_since=utcnow() - timedelta(hours=80))
    run = partial_crawl_run(permanent_losses=[PermanentLoss(url=DOCS, kind="http_404")])
    await close_run(engine, SITE_ID, run, started_at=utcnow(), settings=settings())
    assert await version_count(engine, SITE_ID) == 1
    assert (await latest_check(engine, SITE_ID)).outcome == "failed"


async def test_partial_crawl_during_episode_clamps_to_the_deadline(engine):
    since = utcnow() - timedelta(hours=71)
    await seed_pending_episode(engine, pending_since=since)
    await close_run(engine, SITE_ID, partial_crawl_run(), started_at=utcnow(), settings=settings())
    site = await load_site(engine, SITE_ID)
    check = await latest_check(engine, SITE_ID)
    assert datetime.fromisoformat(check.detail["pending_since"]) == since
    assert site.next_check_at <= since + timedelta(hours=72)


async def test_failure_after_the_deadline_backs_off_from_now(engine):
    await seed_pending_episode(engine, pending_since=utcnow() - timedelta(hours=80))
    before = utcnow()
    await close_run(engine, SITE_ID, partial_crawl_run(), started_at=before, settings=settings())
    site = await load_site(engine, SITE_ID)
    assert site.next_check_at > before
    assert site.next_check_at >= before + timedelta(minutes=30)
    # Past the deadline the backoff runs from now, not from a stale deadline, so
    # it lands near the 1 hour transient retry. The slack absorbs test runtime.
    assert site.next_check_at <= before + timedelta(hours=2)


async def test_publication_clears_the_pending_marker(engine):
    since = utcnow() - timedelta(hours=5)
    await seed_pending_episode(engine, pending_since=since)
    # A confirmed loss of a published page forces the swap and ends the episode.
    run = pending_run(
        generation_changed=True, pages=[ROOT],
        permanent_losses=[PermanentLoss(url=DOCS, kind="http_404")],
    )
    previous = (await versions(engine, SITE_ID))[0]
    expected = diff_manifests(previous.render_manifest, asdict(run.deterministic.manifest))
    expected["enhancement"] = "reverted"
    await close_run(engine, SITE_ID, run, started_at=utcnow(), settings=settings())
    published = await versions(engine, SITE_ID)
    assert [v.number for v in published] == [1, 2]
    assert published[1].change_summary == expected
    assert "entries_removed" in published[1].change_summary
    check = await latest_check(engine, SITE_ID)
    assert check.outcome == "changed"
    assert "pending_since" not in check.detail
    assert check.detail["forced_fallback"] == "confirmed_loss"


async def test_manual_forced_fallback_records_manual_trigger(engine):
    await seed_enhanced_version_and_pages(engine, urls=[ROOT, DOCS])
    run = pending_run(
        generation_changed=True,
        pages=[ROOT],
        permanent_losses=[PermanentLoss(url=DOCS, kind="http_404")],
    )

    await close_run(
        engine,
        SITE_ID,
        run,
        started_at=utcnow(),
        settings=settings(),
        trigger_override="manual",
    )

    published = await versions(engine, SITE_ID)
    assert [v.number for v in published] == [1, 2]
    assert published[1].trigger == "manual"
    check = await latest_check(engine, SITE_ID)
    assert check.trigger == "manual"
    assert check.outcome == "changed"
    assert check.detail["forced_fallback"] == "confirmed_loss"
