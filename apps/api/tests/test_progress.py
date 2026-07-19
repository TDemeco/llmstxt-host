import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from support import PSYCOPG_TEST_DB_URL

from api.orm import JobProgress, Site
from api.progress import PROGRESS_FLUSH_EVERY, ProgressWriter
from api.store import CloseoutResult
from llmstxt_core.progress import ProgressSnapshot

ROOT = "https://p.test/"


async def new_site(engine, *, host="p.test"):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host=host, root_url=ROOT)
            session.add(site)
        return site.id


async def read_row(engine, job_id):
    async with AsyncSession(engine) as session:
        return await session.get(JobProgress, job_id)


async def all_rows(engine, job_id):
    async with AsyncSession(engine) as session:
        return list(
            (
                await session.execute(
                    select(JobProgress).where(JobProgress.job_id == job_id)
                )
            ).scalars()
        )


def snap(phase, *, discovered=0, fetched=0, described=0):
    return ProgressSnapshot(
        phase=phase, discovered=discovered, fetched=fetched, described=described
    )


async def test_begin_upserts_queued_row_with_zeroed_counters(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=101, site_id=site_id, page_cap=25)

    await writer.begin()

    row = await read_row(engine, 101)
    assert row is not None
    assert row.phase == "queued"
    assert (row.discovered, row.fetched, row.described) == (0, 0, 0)
    assert row.page_cap == 25
    assert row.detail == {}
    assert row.site_id == site_id


async def test_reclaim_leaves_one_row_and_advances_started_at(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=202, site_id=site_id, page_cap=25)

    await writer.begin()
    first = await read_row(engine, 202)
    first_started = first.started_at
    # A separate transaction stamps started_at off the database clock, so give it
    # room to advance before the reclaim writes the same job id again.
    await asyncio.sleep(0.05)
    await writer.begin()

    rows = await all_rows(engine, 202)
    assert len(rows) == 1
    reclaimed = rows[0]
    assert reclaimed.phase == "queued"
    assert reclaimed.started_at > first_started


async def test_reclaim_with_new_page_cap_resets_the_denominator(engine):
    site_id = await new_site(engine)

    await ProgressWriter(engine, job_id=303, site_id=site_id, page_cap=25).begin()
    assert (await read_row(engine, 303)).page_cap == 25

    # A retry of the same job id under a larger cap must resize the bar, not keep
    # the old attempt's denominator.
    await ProgressWriter(engine, job_id=303, site_id=site_id, page_cap=250).begin()
    assert (await read_row(engine, 303)).page_cap == 250


async def test_on_progress_throttles_to_the_flush_window(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=404, site_id=site_id, page_cap=100)
    await writer.begin()

    # The phase change flush records fetched 1, then the next flush only lands
    # once progress has advanced by the window, so the row jumps to 6 and the
    # snapshots in between never each write their own row.
    await writer.on_progress(snap("crawling", discovered=6, fetched=1))
    assert (await read_row(engine, 404)).fetched == 1

    # The next few snapshots stay under the window, so the stored row must still
    # hold the first flush's value. A throttle that flushed every snapshot would
    # already show these here, which the single final assertion could not catch.
    for fetched in range(2, 6):
        await writer.on_progress(snap("crawling", discovered=6, fetched=fetched))
        assert (await read_row(engine, 404)).fetched == 1

    await writer.on_progress(snap("crawling", discovered=6, fetched=6))

    row = await read_row(engine, 404)
    assert row.phase == "crawling"
    assert row.fetched == 6


async def test_mid_run_writes_preserve_started_at(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=111, site_id=site_id, page_cap=100)

    await writer.begin()
    started = (await read_row(engine, 111)).started_at

    # A flushing progress write and a mark both rewrite the row. started_at
    # belongs to begin alone, so neither may move it.
    await writer.on_progress(snap("crawling", discovered=6, fetched=6))
    assert (await read_row(engine, 111)).started_at == started

    await writer.mark("assembling")
    assert (await read_row(engine, 111)).started_at == started


async def test_mark_flushes_a_tail_below_the_throttle(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=505, site_id=site_id, page_cap=100)
    await writer.begin()

    for fetched in range(1, 4):
        await writer.on_progress(snap("crawling", discovered=3, fetched=fetched))
    await writer.mark("assembling")

    row = await read_row(engine, 505)
    assert row.phase == "assembling"
    assert row.fetched == 3


async def test_described_advances_the_row_with_fetched_held(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=606, site_id=site_id, page_cap=100)
    await writer.begin()

    # fetched sits at its final value while the describe pass ticks described.
    # The throttle counts fetched plus described, so described alone still flushes.
    await writer.on_progress(snap("describing", discovered=10, fetched=10, described=1))
    assert (await read_row(engine, 606)).described == 1

    # described ticks under the window keep the stored row at the first flush, so
    # a throttle that wrote every snapshot would surface here rather than only at
    # the end.
    for described in range(2, PROGRESS_FLUSH_EVERY + 1):
        await writer.on_progress(
            snap("describing", discovered=10, fetched=10, described=described)
        )
        assert (await read_row(engine, 606)).described == 1

    await writer.on_progress(
        snap("describing", discovered=10, fetched=10, described=PROGRESS_FLUSH_EVERY + 1)
    )

    row = await read_row(engine, 606)
    assert row.phase == "describing"
    assert row.fetched == 10
    assert row.described == PROGRESS_FLUSH_EVERY + 1


async def _seed_counters(writer):
    # Drive one flushing snapshot so a terminal write has real counters to carry.
    await writer.begin()
    await writer.on_progress(snap("crawling", discovered=8, fetched=7, described=0))


async def test_terminal_succeeded_keeps_counters(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=701, site_id=site_id, page_cap=100)
    await _seed_counters(writer)

    await writer.terminal(CloseoutResult("committed", "changed", None))

    row = await read_row(engine, 701)
    assert row.phase == "succeeded"
    assert row.detail == {}
    assert row.fetched == 7


async def test_terminal_degraded_carries_the_reason(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=702, site_id=site_id, page_cap=100)
    await _seed_counters(writer)

    await writer.terminal(CloseoutResult("committed", "changed", "truncated_content"))

    row = await read_row(engine, 702)
    assert row.phase == "degraded"
    assert row.detail == {"degraded_reason": "truncated_content"}
    assert row.fetched == 7


async def test_terminal_any_reason_degrades(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=703, site_id=site_id, page_cap=100)
    await _seed_counters(writer)

    # A reason the writer has no explicit mapping for still lands as degraded.
    await writer.terminal(CloseoutResult("committed", "unchanged", "budget_hit"))

    row = await read_row(engine, 703)
    assert row.phase == "degraded"
    assert row.detail == {"degraded_reason": "budget_hit"}


async def test_terminal_failed_carries_the_reason(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=704, site_id=site_id, page_cap=100)
    await _seed_counters(writer)

    await writer.terminal(CloseoutResult("committed", "failed", "render_invalid"))

    row = await read_row(engine, 704)
    assert row.phase == "failed"
    assert row.detail == {"reason": "render_invalid"}
    assert row.fetched == 7


async def test_terminal_superseded_deletes_the_row(engine):
    site_id = await new_site(engine)
    writer = ProgressWriter(engine, job_id=705, site_id=site_id, page_cap=100)
    await _seed_counters(writer)
    assert await read_row(engine, 705) is not None

    await writer.terminal(CloseoutResult("superseded"))

    assert await read_row(engine, 705) is None


def _fields(row):
    return (
        row.phase, row.discovered, row.fetched, row.described,
        row.page_cap, row.site_id, row.detail,
    )


async def test_interleaved_writers_never_leave_a_torn_row(engine):
    site_a = await new_site(engine)
    site_b = await new_site(engine, host="q.test")
    job_id = 808
    # Two attempts of one reclaimed job id. page_cap and site_id both differ, so
    # any assertion names which attempt owns the stored row and a site_id dropped
    # from the conflict update set would surface here.
    w1 = ProgressWriter(engine, job_id=job_id, site_id=site_a, page_cap=100)
    w2 = ProgressWriter(engine, job_id=job_id, site_id=site_b, page_cap=200)

    await w1.begin()
    assert _fields(await read_row(engine, job_id)) == ("queued", 0, 0, 0, 100, site_a, {})

    await w2.begin()
    assert _fields(await read_row(engine, job_id)) == ("queued", 0, 0, 0, 200, site_b, {})

    await w1.on_progress(snap("crawling", discovered=10, fetched=8))
    assert _fields(await read_row(engine, job_id)) == ("crawling", 10, 8, 0, 100, site_a, {})

    await w2.on_progress(snap("describing", discovered=20, fetched=15, described=7))
    assert _fields(await read_row(engine, job_id)) == ("describing", 20, 15, 7, 200, site_b, {})

    await w1.mark("assembling")
    assert _fields(await read_row(engine, job_id)) == ("assembling", 10, 8, 0, 100, site_a, {})

    await w2.terminal(CloseoutResult("committed", "changed", None))
    assert _fields(await read_row(engine, job_id)) == ("succeeded", 20, 15, 7, 200, site_b, {})

    assert len(await all_rows(engine, job_id)) == 1


async def test_write_failure_never_raises():
    # A bad engine points at a database that does not exist, so every write
    # inside the writer fails and gets swallowed instead of failing the job.
    bad_url = PSYCOPG_TEST_DB_URL.rsplit("/", 1)[0] + "/llmstxt_test_absent"
    bad_engine = create_async_engine(bad_url)
    try:
        writer = ProgressWriter(bad_engine, job_id=909, site_id=1, page_cap=100)
        await writer.begin()
        await writer.on_progress(snap("crawling", discovered=1, fetched=1))
        await writer.mark("assembling")
        await writer.terminal(CloseoutResult("committed", "changed", None))
        await writer.terminal(CloseoutResult("superseded"))
    finally:
        await bad_engine.dispose()
