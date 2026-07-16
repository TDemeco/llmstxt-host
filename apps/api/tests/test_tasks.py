from types import SimpleNamespace

from api import tasks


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
