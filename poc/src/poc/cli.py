import asyncio

import sqlalchemy as sa
import typer

from . import db, pipeline
from .config import Settings

app = typer.Typer(no_args_is_help=True)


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
    asyncio.run(run())
    typer.echo("schema ready")


@app.command()
def generate(
    url: str,
    direct: bool = typer.Option(False),
    force: bool = typer.Option(False, help="diagnostic: bypass the unchanged short-circuit"),
) -> None:
    if not direct:
        typer.echo("queued mode arrives with the queue; use --direct for now")
        raise typer.Exit(1)
    _emit(pipeline.generate(Settings(), url, force=force))


@app.command()
def check(
    host: str,
    direct: bool = typer.Option(False),
    force: bool = typer.Option(False, help="diagnostic: bypass the unchanged short-circuit"),
) -> None:
    if not direct:
        typer.echo("queued mode arrives with the queue; use --direct for now")
        raise typer.Exit(1)
    _emit(pipeline.check(Settings(), host, force=force))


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


if __name__ == "__main__":
    app()
