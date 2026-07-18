from types import SimpleNamespace

import procrastinate.exceptions
import procrastinate.jobs
import psycopg
import pytest
import sqlalchemy.exc
from procrastinate.testing import InMemoryConnector

from api import tasks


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


async def test_retention_deletes_terminal_states():
    kwargs_seen = {}

    class FakeManager:
        async def delete_old_jobs(self, **kwargs):
            kwargs_seen.update(kwargs)

    context = SimpleNamespace(app=SimpleNamespace(job_manager=FakeManager()))
    await tasks.app.tasks["api.tasks.remove_old_jobs"].func(context, timestamp=0)
    assert kwargs_seen["nb_hours"] == 72
    assert kwargs_seen["include_failed"] is True
    assert kwargs_seen["include_cancelled"] is True
    assert kwargs_seen["include_aborted"] is True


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
        assert await tasks.defer_run_pipeline(app, 7) is False
