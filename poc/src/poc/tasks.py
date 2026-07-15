import os

import procrastinate

from . import pipeline
from .config import Settings

def _database_url() -> str:
    try:
        return os.environ["DATABASE_URL"]
    except KeyError:
        raise SystemExit("DATABASE_URL is not set")


# Only DATABASE_URL is read at import. Settings() pulls in the LLM keys once
# a task actually runs, so importing this module (tests, other CLI commands)
# never needs the LLM env vars set.
app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=_database_url())
)


class TransientPipelineError(Exception):
    """Failures worth one automatic retry: infrastructure blips and injected
    probes. Deterministic outcomes (robots denial, invalid render) raise
    PipelineFailure and never retry."""


# max_attempts=1 means one automatic retry (two executions)
RETRY = procrastinate.RetryStrategy(
    max_attempts=1, retry_exceptions={TransientPipelineError}
)


@app.task(name="generate_site", retry=RETRY)
async def generate_site(url: str) -> None:
    report = await pipeline.generate(Settings(), url)
    print(report.to_json(), flush=True)


@app.task(name="check_site", retry=RETRY)
async def check_site(host: str) -> None:
    report = await pipeline.check(Settings(), host)
    print(report.to_json(), flush=True)


@app.task(name="flaky_once", retry=RETRY)
async def flaky_once(marker_path: str) -> None:
    """Retry probe: transient failure on the first attempt, success on the
    retry. Exists only to observe the retry mechanics end to end."""
    import pathlib

    marker = pathlib.Path(marker_path)
    if not marker.is_file():
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("first attempt failed here")
        raise TransientPipelineError("injected transient failure")
    print("second attempt succeeded", flush=True)
