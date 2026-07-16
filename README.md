# llms.txt platform

Generates a curated llms.txt for a website, with change detection that
regenerates only when output-relevant inputs change. The project is growing
into a platform: a monorepo with a FastAPI service, and the original
end-to-end generator living on as a CLI until the service absorbs its work.

Right now the API serves a health endpoint, and the full generation flow
still runs through the CLI under `poc/`.

## Layout

- `apps/api` : FastAPI service, database wiring, and the shared `llmstxt_core`
  package (extraction, linting, assembly).
- `poc` : the CLI generator. Depends on the api project for `llmstxt_core` and
  keeps its own database so its data never mixes with the platform's.
- `docker/` : the local Postgres service and its seed scripts.

## Setup

Install everything in the workspace and start Postgres:

    uv sync --all-packages
    docker compose -f docker/compose.yml up -d --wait

Postgres listens on host port 5434. The compose seed creates two databases: the
platform's `llmstxt` and the CLI's `poc`.

## API service

The service exposes a health endpoint at `/api/health`. Its tests exercise the
routes:

    cd apps/api && uv run pytest

The OpenAPI schema is committed at `apps/api/openapi.json`. Regenerate it after
changing any route:

    cd apps/api && uv run export-openapi

## CLI generator

The CLI uses its own `poc` database and reads its configuration from a `.env`
file. Copy the example and add your API key:

    cp .env.example .env
    set -a; . .env; set +a

    cd poc
    uv run poc init-db
    uv run poc generate https://example.com --direct
    uv run poc check example.com --direct
    uv run poc show example.com

Queued mode runs the same work through a worker. Drop `--direct` so the command
enqueues a job, then start a worker in a second terminal with the same
environment:

    set -a; . .env; set +a
    uv run procrastinate --app poc.tasks.app worker

## Tests

Each app runs its own suite. Run each from the repo root:

    (cd apps/api && uv run pytest)
    (cd poc && uv run pytest)
