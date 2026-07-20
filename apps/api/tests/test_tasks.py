from datetime import timedelta
from types import SimpleNamespace

import procrastinate.exceptions
import procrastinate.jobs
import psycopg
import pytest
import sqlalchemy.exc
from procrastinate.testing import InMemoryConnector
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api import tasks
from api.orm import JobProgress, Site, utcnow


def test_run_pipeline_only_retries_transient_db_errors():
    strategy = tasks.run_pipeline.retry_strategy
    assert strategy.max_attempts == 1
    assert strategy.retry_exceptions == (
        sqlalchemy.exc.OperationalError,
        sqlalchemy.exc.InterfaceError,
    )


def test_maintenance_tasks_registered():
    for name in ("api.tasks.retry_stalled_jobs", "api.tasks.remove_old_jobs"):
        assert name in tasks.app.tasks


def test_maintenance_tasks_are_periodic():
    crons = {
        periodic.task.name: periodic.cron
        for periodic in tasks.app.periodic_registry.periodic_tasks.values()
    }
    assert crons["api.tasks.retry_stalled_jobs"] == "*/10 * * * *"
    assert crons["api.tasks.remove_old_jobs"] == "30 3 * * *"


def test_maintenance_tasks_hold_queueing_locks():
    assert (
        tasks.app.tasks["api.tasks.retry_stalled_jobs"].queueing_lock
        == "retry_stalled_jobs"
    )
    assert (
        tasks.app.tasks["api.tasks.remove_old_jobs"].queueing_lock == "remove_old_jobs"
    )


async def test_stalled_sweep_retries_every_stalled_job():
    stalled = [object(), object()]
    retried = []

    class FakeManager:
        async def get_stalled_jobs(self):
            return stalled

        async def retry_job(self, job):
            retried.append(job)

    context = SimpleNamespace(app=SimpleNamespace(job_manager=FakeManager()))
    await tasks.app.tasks["api.tasks.retry_stalled_jobs"].func(context, timestamp=0)
    assert retried == stalled


async def test_retention_deletes_terminal_states(monkeypatch):
    kwargs_seen = {}

    class FakeManager:
        async def delete_old_jobs(self, **kwargs):
            kwargs_seen.update(kwargs)

    # This test owns the queue path only. The progress sweep runs against a real
    # database and has its own test, so stub it out here.
    async def no_sweep(engine):
        return None

    monkeypatch.setattr(tasks, "_sweep_progress", no_sweep)
    context = SimpleNamespace(app=SimpleNamespace(job_manager=FakeManager()))
    await tasks.app.tasks["api.tasks.remove_old_jobs"].func(context, timestamp=0)
    assert kwargs_seen["nb_hours"] == 72
    assert kwargs_seen["include_failed"] is True
    assert kwargs_seen["include_cancelled"] is True
    assert kwargs_seen["include_aborted"] is True


async def test_sweep_progress_deletes_only_rows_past_the_window(engine):
    # One stale row and one fresh one under the same site. The stale row is
    # stamped 100 hours back, past the 72 hour window, so the sweep takes it and
    # leaves the fresh one.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host="sweep.test", root_url="https://sweep.test/", next_check_at=utcnow())
            session.add(site)
        async with session.begin():
            session.add_all(
                [
                    JobProgress(
                        job_id=1,
                        site_id=site.id,
                        phase="succeeded",
                        page_cap=25,
                        updated_at=utcnow() - timedelta(hours=100),
                    ),
                    JobProgress(job_id=2, site_id=site.id, phase="crawling", page_cap=25),
                ]
            )

    await tasks._sweep_progress(engine)

    async with AsyncSession(engine) as session:
        remaining = list((await session.execute(select(JobProgress.job_id))).scalars())
    assert remaining == [2]


@pytest.mark.parametrize(
    "boom",
    [
        psycopg.errors.UniqueViolation(),
        RuntimeError("worker exploded"),
    ],
    ids=["psycopg-unique-violation", "generic-failure"],
)
async def test_stalled_sweep_survives_one_bad_job(boom):
    stalled = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    retried = []

    class FakeManager:
        async def get_stalled_jobs(self):
            return stalled

        async def retry_job(self, job):
            if job.id == 1:
                raise boom
            retried.append(job)

    context = SimpleNamespace(app=SimpleNamespace(job_manager=FakeManager()))
    await tasks.app.tasks["api.tasks.retry_stalled_jobs"].func(context, timestamp=0)
    assert retried == [stalled[1]]


async def test_stalled_sweep_finishes_wedged_job_as_failed():
    # The wedge: a corpse holds the execution lock while a queued twin holds the
    # queueing lock, so retry_job collides on the unique index. The sweep fails
    # the corpse to free the twin, then rolls on to the next stalled job.
    stalled = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    retried = []
    finished = []

    class FakeManager:
        async def get_stalled_jobs(self):
            return stalled

        async def retry_job(self, job):
            if job.id == 1:
                raise procrastinate.exceptions.UniqueViolation(
                    constraint_name="procrastinate_jobs_queueing_lock_idx",
                    queueing_lock="site:1",
                )
            retried.append(job)

        async def finish_job(self, job, status, delete_job):
            finished.append((job, status, delete_job))

    context = SimpleNamespace(app=SimpleNamespace(job_manager=FakeManager()))
    await tasks.app.tasks["api.tasks.retry_stalled_jobs"].func(context, timestamp=0)
    assert finished == [(stalled[0], procrastinate.jobs.Status.FAILED, False)]
    assert retried == [stalled[1]]


async def test_stalled_sweep_survives_a_finish_job_failure():
    # The fallback itself can blow up: failing the wedged corpse raises. The
    # sweep logs it and still processes the next stalled job instead of aborting.
    stalled = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    retried = []

    class FakeManager:
        async def get_stalled_jobs(self):
            return stalled

        async def retry_job(self, job):
            if job.id == 1:
                raise procrastinate.exceptions.UniqueViolation(
                    constraint_name="procrastinate_jobs_queueing_lock_idx",
                    queueing_lock="site:1",
                )
            retried.append(job)

        async def finish_job(self, job, status, delete_job):
            raise RuntimeError("finish exploded")

    context = SimpleNamespace(app=SimpleNamespace(job_manager=FakeManager()))
    await tasks.app.tasks["api.tasks.retry_stalled_jobs"].func(context, timestamp=0)
    assert retried == [stalled[1]]


async def test_defer_sets_both_locks_on_the_job_row():
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        assert await tasks.defer_run_pipeline(app, 7) is True
        rows = list(await app.job_manager.list_jobs_async(lock="site:7"))
        assert len(rows) == 1
        assert rows[0].task_name == "run_pipeline"
        assert rows[0].lock == "site:7"
        assert rows[0].queueing_lock == "site:7"
        assert rows[0].task_kwargs == {"site_id": 7}


async def test_defer_records_manual_trigger_on_the_job_row():
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        assert await tasks.defer_run_pipeline(app, 7, trigger="manual") is True
        rows = list(await app.job_manager.list_jobs_async(lock="site:7"))
        assert len(rows) == 1
        assert rows[0].lock == "site:7"
        assert rows[0].queueing_lock == "site:7"
        assert rows[0].task_kwargs == {"site_id": 7, "trigger": "manual"}


async def test_defer_returns_false_on_queued_duplicate():
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        assert await tasks.defer_run_pipeline(app, 7) is True
        assert await tasks.defer_run_pipeline(app, 7) is False
        assert len(list(await app.job_manager.list_jobs_async(lock="site:7"))) == 1


async def test_defer_admission_skips_a_running_job():
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        assert await tasks.defer_run_pipeline(app, 7) is True
        # Claiming the job moves it to doing, which frees the queueing lock. The
        # admission check, not the lock, is what keeps a second defer out.
        worker_id = await app.job_manager.register_worker()
        await app.job_manager.fetch_job(queues=None, worker_id=worker_id)
        assert await tasks.defer_run_pipeline(app, 7, trigger="manual") is False
        assert len(list(await app.job_manager.list_jobs_async(lock="site:7"))) == 1


# --- scheduler --------------------------------------------------------------

def test_scheduler_registered_and_periodic():
    assert "api.tasks.schedule_due_sites" in tasks.app.tasks
    crons = {
        periodic.task.name: periodic.cron
        for periodic in tasks.app.periodic_registry.periodic_tasks.values()
    }
    assert crons["api.tasks.schedule_due_sites"] == tasks.SCHEDULER_CRON


def test_scheduler_holds_queueing_lock_and_no_execution_lock():
    # The queueing lock keeps overlapping ticks from stacking, but no execution
    # lock: a worker dying mid-tick must not freeze every later tick.
    task = tasks.app.tasks["api.tasks.schedule_due_sites"]
    assert task.queueing_lock == "schedule_due_sites"
    assert task.lock is None


class SchedulerManager:
    """Stands in for the job manager the tick reads active jobs from. Jobs only
    need a lock, which is all busy_locks looks at."""

    def __init__(self, todo=(), doing=()):
        self._by_status = {"todo": list(todo), "doing": list(doing)}

    async def list_jobs_async(self, task=None, status=None, lock=None):
        return list(self._by_status.get(status, []))


def _active(*site_ids, status="doing"):
    jobs = [SimpleNamespace(lock=f"site:{site_id}") for site_id in site_ids]
    return SchedulerManager(**{status: jobs})


async def _seed_site(engine, host, *, due=True, overdue_by_s=3600):
    # A due site sits overdue_by_s into the past, so ordering tests rank several
    # due sites by how far back their next check fell. A not-due site sits ahead.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            when = (
                utcnow() - timedelta(seconds=overdue_by_s)
                if due
                else utcnow() + timedelta(days=1)
            )
            site = Site(host=host, root_url=f"https://{host}/", next_check_at=when)
            session.add(site)
        return site.id


async def _run_tick(app_or_manager, monkeypatch, engine):
    monkeypatch.setattr(tasks, "get_engine", lambda: engine)
    context = SimpleNamespace(app=SimpleNamespace(job_manager=app_or_manager))
    await tasks.app.tasks["api.tasks.schedule_due_sites"].func(context, timestamp=0)


def _record_defers(deferred, *, fail_on=None):
    # Stands in for defer_run_pipeline and records every site the tick queued.
    # With fail_on set it raises for that one site, to prove the tick survives a
    # single failing defer and carries on with the rest.
    async def fake_defer(app, site_id):
        if site_id == fail_on:
            raise RuntimeError("queue hiccup")
        deferred.append(site_id)
        return True

    return fake_defer


async def test_scheduler_defers_a_due_site(engine, monkeypatch):
    site_id = await _seed_site(engine, "due.test")
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        monkeypatch.setattr(tasks, "get_engine", lambda: engine)
        await tasks.schedule_due_sites.func(SimpleNamespace(app=app), timestamp=0)
        rows = list(await app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert [row.task_name for row in rows] == ["run_pipeline"]


async def test_scheduler_skips_a_not_due_site(engine, monkeypatch):
    site_id = await _seed_site(engine, "later.test", due=False)
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        monkeypatch.setattr(tasks, "get_engine", lambda: engine)
        await tasks.schedule_due_sites.func(SimpleNamespace(app=app), timestamp=0)
        assert not list(await app.job_manager.list_jobs_async(lock=f"site:{site_id}"))


async def test_scheduler_recovers_a_site_whose_submit_defer_failed(engine, monkeypatch):
    # The submit committed the row but its defer failed, so the site is due now
    # with no versions and no job rows. The tick is the only path that heals it.
    site_id = await _seed_site(engine, "orphan.test")
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        assert not list(await app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
        monkeypatch.setattr(tasks, "get_engine", lambda: engine)
        await tasks.schedule_due_sites.func(SimpleNamespace(app=app), timestamp=0)
        rows = list(await app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert len(rows) == 1
    assert rows[0].queueing_lock == f"site:{site_id}"


async def test_two_ticks_against_a_due_site_yield_one_job(engine, monkeypatch):
    site_id = await _seed_site(engine, "due.test")
    with tasks.app.replace_connector(InMemoryConnector()) as app:
        monkeypatch.setattr(tasks, "get_engine", lambda: engine)
        await tasks.schedule_due_sites.func(SimpleNamespace(app=app), timestamp=0)
        # The first tick's job now sits in todo, so the second tick sees the site
        # as busy and excludes it, deferring nothing more.
        await tasks.schedule_due_sites.func(SimpleNamespace(app=app), timestamp=0)
        rows = list(await app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert len(rows) == 1


async def test_scheduler_excludes_a_site_with_an_active_job(engine, monkeypatch):
    busy_id = await _seed_site(engine, "busy.test")
    free_id = await _seed_site(engine, "free.test")
    deferred = []
    monkeypatch.setattr(tasks, "defer_run_pipeline", _record_defers(deferred))
    await _run_tick(_active(busy_id), monkeypatch, engine)
    assert deferred == [free_id]


@pytest.mark.parametrize(
    "cap, active_ids, deferred_count",
    [
        (2, (), 2),  # no active jobs, so all of headroom (the cap) is free
        (5, (9998, 9999), 3),  # two jobs already running leave headroom of three
        (1, (999,), 0),  # one running job fills the cap, so headroom is zero
    ],
)
async def test_scheduler_defers_up_to_headroom_most_overdue_first(
    engine, monkeypatch, cap, active_ids, deferred_count
):
    # Four due sites, most overdue first. The tick defers only as many as the
    # room left under the cap allows, always the most overdue of the batch.
    monkeypatch.setenv("MAX_PENDING_JOBS", str(cap))
    site_ids = [
        await _seed_site(engine, f"s{i}.test", overdue_by_s=4000 - i * 1000)
        for i in range(4)
    ]
    deferred = []
    monkeypatch.setattr(tasks, "defer_run_pipeline", _record_defers(deferred))
    await _run_tick(_active(*active_ids), monkeypatch, engine)
    assert deferred == site_ids[:deferred_count]


async def test_scheduler_survives_one_failing_defer(engine, monkeypatch):
    first = await _seed_site(engine, "first.test", overdue_by_s=3000)
    second = await _seed_site(engine, "second.test", overdue_by_s=2000)
    deferred = []
    monkeypatch.setattr(tasks, "defer_run_pipeline", _record_defers(deferred, fail_on=first))
    await _run_tick(SchedulerManager(), monkeypatch, engine)
    assert deferred == [second]
