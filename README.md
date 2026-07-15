# llms.txt generator

Generates a curated llms.txt for a website, with change detection that
regenerates only when output-relevant inputs change. Right now this is an
end-to-end spike driven from a CLI. Rechecks are manual with `poc check`, and
scheduling them comes next.

## Quickstart

    cd poc
    uv sync
    docker compose up -d
    cp .env.example .env    # add your API key
    set -a; . .env; set +a
    uv run poc init-db
    uv run poc generate https://example.com --direct
    uv run poc check example.com --direct
    uv run poc show example.com

Queued mode runs the same work through a worker. Drop `--direct` so the command
enqueues a job, then start a worker in a second terminal. The worker needs the
same environment, so source `.env` there too:

    set -a; . .env; set +a
    uv run procrastinate --app poc.tasks.app worker

## Tests

    uv run pytest
