import asyncio
from datetime import timedelta

import psycopg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from support import TEST_DB_URL, backdate, pages, versions
from test_classify import page, result_of

from api import store
from api.orm import Check, Page, Site, Version, utcnow
from api.store import CloseoutResult, RunResult, _gate, canonical_host, close_run
from llmstxt_core.classify import classify
from llmstxt_core.pipeline import GENERATOR_VERSION, build_manifest

ROOT = "https://s.test/"


# --- fixtures for run inputs ------------------------------------------------

def site_pages():
    return [
        page(ROOT),
        page("https://s.test/docs/intro"),
        page("https://s.test/docs/guide"),
    ]


def make_run(*, outcome="succeeded", reason=None, observed_host=None, text="v1", pages=None):
    crawl = result_of(*(pages or site_pages()), root_url=ROOT)
    classified = classify(crawl)
    manifest = build_manifest(crawl, classified)
    return RunResult(
        outcome=outcome,
        reason=reason,
        text=text,
        manifest=manifest,
        crawl_result=crawl,
        classify_result=classified,
        observed_host=observed_host,
    )


def failed_run(*, outcome="render_invalid", reason=None, observed_host=None):
    # A run that fell over before rendering carries no crawl or manifest.
    return RunResult(
        outcome=outcome,
        reason=reason,
        text="",
        manifest=None,
        crawl_result=None,
        classify_result=None,
        observed_host=observed_host,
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


# --- gate table tests (pure logic, no database) -----------------------------

def _gate_run(text):
    return RunResult(
        outcome="succeeded", reason=None, text=text, manifest=None,
        crawl_result=None, classify_result=None, observed_host=None,
    )


def _existing(text, gen=GENERATOR_VERSION):
    return Version(rendered_text=text, generator_version=gen)


def test_gate_no_version_publishes_initial():
    assert _gate(_gate_run("body"), None) == (True, "initial")


def test_gate_changed_render_publishes_rendered_text():
    assert _gate(_gate_run("new"), _existing("old")) == (True, "rendered_text")


def test_gate_generator_bump_publishes():
    assert _gate(_gate_run("same"), _existing("same", gen="gen-0")) == (True, "generator_version")


def test_gate_rendered_text_wins_over_generator_bump():
    # Both clauses fire, and the text clause is checked first, so it names the reason.
    assert _gate(_gate_run("new"), _existing("old", gen="gen-0")) == (True, "rendered_text")


def test_gate_identical_render_and_generator_does_not_publish():
    assert _gate(_gate_run("same"), _existing("same")) == (False, None)


def test_gate_ignores_non_gated_fields_and_does_not_publish():
    # The gate reads only rendered text and generator version. A run that
    # differs elsewhere, a degraded reason and an observed host here, still does
    # not publish while those two match.
    run = RunResult(
        outcome="succeeded_degraded", reason="truncated_content", text="same",
        manifest=None, crawl_result=None, classify_result=None, observed_host="www.s.test",
    )
    assert _gate(run, _existing("same")) == (False, None)


# --- closeout tests ---------------------------------------------------------

async def test_initial_run_publishes_version_one(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1]
    assert rows[0].rendered_text == "one"
    assert rows[0].trigger == "initial"
    assert rows[0].generator_version == GENERATOR_VERSION
    check = (await checks(engine, site_id))[-1]
    assert check.outcome == "changed"
    assert check.detail["publish_reason"] == "initial"
    assert check.detail["pages_added"] == len(site_pages())
    assert check.version_id == rows[0].id


async def test_identical_render_does_not_publish(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())
    await backdate(engine, site_id)
    await close_run(engine, site_id, make_run(text="same"), started_at=utcnow())

    assert [v.number for v in await versions(engine, site_id)] == [1]
    last = (await checks(engine, site_id))[-1]
    assert last.outcome == "unchanged"
    assert "publish_reason" not in last.detail
    assert last.version_id is None


async def test_changed_render_publishes_version_two(engine):
    site_id = await new_site(engine)
    await close_run(engine, site_id, make_run(text="one"), started_at=utcnow())
    await backdate(engine, site_id)
    await close_run(engine, site_id, make_run(text="two"), started_at=utcnow())

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].rendered_text == "two"
    assert rows[1].trigger == "scheduled"
    assert (await checks(engine, site_id))[-1].detail["publish_reason"] == "rendered_text"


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
    async with AsyncSession(engine) as session:
        async with session.begin():
            v1 = (await session.execute(select(Version).where(Version.site_id == site_id))).scalar_one()
            v1.generator_version = "gen-0"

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

    async def parked_replace(session, sid, run):
        holding.set()
        await let_go.wait()
        await real_replace(session, sid, run)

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
