import asyncio

import procrastinate
import sqlalchemy as sa
import typer

from . import db, pipeline
from .config import Settings, site_key

app = typer.Typer(no_args_is_help=True)


def _job_app():
    # Imported lazily: poc.tasks reads DATABASE_URL when it builds the job app,
    # so commands that never touch the queue (--help, --direct) run without it.
    from .tasks import app as job_app

    return job_app


async def _defer(task_name: str, key: str, **kwargs) -> None:
    job_app = _job_app()
    async with job_app.open_async():
        await job_app.configure_task(
            task_name, lock=f"site:{key}", queueing_lock=f"site:{key}"
        ).defer_async(**kwargs)


def _queue(task_name: str, key: str, **kwargs) -> None:
    try:
        asyncio.run(_defer(task_name, key, **kwargs))
        typer.echo("job queued; start a worker with: procrastinate --app poc.tasks.app worker")
    except procrastinate.exceptions.AlreadyEnqueued:
        typer.echo("a job for this site is already queued (queueing lock working as intended)")


def _emit(coro) -> None:
    """Run a pipeline call and print its report. A stopped run prints its slug
    plus whatever counters it gathered, then exits nonzero."""
    try:
        report = asyncio.run(coro)
    except pipeline.PipelineFailure as exc:
        typer.echo(f"failed: {exc.reason}")
        if exc.report is not None:
            typer.echo(exc.report.to_json())
        raise typer.Exit(1)
    typer.echo(report.to_json())


@app.command()
def init_db() -> None:
    async def run():
        eng = db.engine(Settings().database_url)
        await db.create_all(eng)
        job_app = _job_app()
        async with job_app.open_async():
            await job_app.schema_manager.apply_schema_async()
    asyncio.run(run())
    typer.echo("schema ready")


@app.command()
def generate(
    url: str,
    direct: bool = typer.Option(False),
    force: bool = typer.Option(False, help="diagnostic, --direct only: bypass the unchanged short-circuit"),
) -> None:
    if force and not direct:
        raise typer.BadParameter("--force applies only with --direct")
    if direct:
        _emit(pipeline.generate(Settings(), url, force=force))
    else:
        _queue("generate_site", site_key(url), url=url)


@app.command()
def check(
    host: str,
    direct: bool = typer.Option(False),
    force: bool = typer.Option(False, help="diagnostic, --direct only: bypass the unchanged short-circuit"),
) -> None:
    if force and not direct:
        raise typer.BadParameter("--force applies only with --direct")
    if direct:
        _emit(pipeline.check(Settings(), host, force=force))
    else:
        _queue("check_site", site_key(host), host=host)


@app.command()
def show(host: str) -> None:
    async def run() -> str | None:
        eng = db.engine(Settings().database_url)
        async with eng.connect() as conn:
            row = (await conn.execute(
                sa.select(db.versions.c.number, db.versions.c.rendered_text)
                .join(db.sites, db.sites.c.id == db.versions.c.site_id)
                .where(db.sites.c.host == host)
                .order_by(db.versions.c.number.desc()).limit(1)
            )).first()
        return f"=== version {row.number} ===\n{row.rendered_text}" if row else None
    out = asyncio.run(run())
    typer.echo(out or f"no versions for {host}")


@app.command()
def requeue_stalled() -> None:
    """Requeue jobs left in `doing` by a worker that died, through the job
    manager rather than raw SQL."""
    async def run() -> int:
        job_app = _job_app()
        async with job_app.open_async():
            stalled = list(await job_app.job_manager.get_stalled_jobs())
            for job in stalled:
                await job_app.job_manager.retry_job(job)
            return len(stalled)
    count = asyncio.run(run())
    typer.echo(f"requeued {count} stalled job(s)")


if __name__ == "__main__":
    app()
