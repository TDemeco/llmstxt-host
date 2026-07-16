import procrastinate
from procrastinate import JobContext

from api.config import Settings

app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=Settings().database_url)
)


@app.periodic(cron="*/10 * * * *")
@app.task(queueing_lock="retry_stalled_jobs", pass_context=True)
async def retry_stalled_jobs(context: JobContext, timestamp: int) -> None:
    """A job whose worker died stays stuck as running forever. Workers
    heartbeat while alive, so a silent heartbeat means the job needs to go
    back in the queue."""
    manager = context.app.job_manager
    for job in await manager.get_stalled_jobs():
        await manager.retry_job(job)


@app.periodic(cron="30 3 * * *")
@app.task(queueing_lock="remove_old_jobs", pass_context=True)
async def remove_old_jobs(context: JobContext, timestamp: int) -> None:
    """Finished jobs are table rows and nothing deletes them by default."""
    await context.app.job_manager.delete_old_jobs(
        nb_hours=72,
        include_failed=True,
        include_cancelled=True,
        include_aborted=True,
    )
