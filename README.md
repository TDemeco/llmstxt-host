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
- `apps/web` : Next.js frontend, talking to the API through a typed client
  generated from the committed OpenAPI schema.
- `poc` : the CLI generator. Depends on the api project for `llmstxt_core` and
  keeps its own database so its data never mixes with the platform's.
- `docker/` : the container stack (Postgres, migrations, API, worker, web) and
  the seed scripts.

## Setup

Install the workspace for local development:

    uv sync --all-packages

## Running the stack

One command builds the images and brings up every service, waiting until the
database and API report healthy and the worker has started. The `--build` flag
rebuilds after you change source; drop it on a fresh clone if you prefer:

    docker compose -f docker/compose.yml up -d --build --wait

The stack has five services:

- `postgres` : Postgres 18 on host port 5434. The seed creates two databases,
  the platform's `llmstxt` and the CLI's `poc`.
- `migrate` : a one-shot job that installs the queue schema on a fresh database
  and runs `alembic upgrade head`. It is safe to run again: the queue-schema
  step is skipped once the tables exist, so a re-run is a clean no-op.
- `api` : the FastAPI service on host port 8000, health endpoint at
  `/api/health`.
- `worker` : the queue worker. It runs two periodic maintenance tasks: every ten
  minutes it requeues jobs whose worker died mid-run, and nightly it deletes old
  finished jobs so the queue table does not grow without bound.
- `web` : the Next.js frontend on host port 3000. It reaches the API through a
  same-origin `/api/*` proxy, so the browser never talks to the API directly.

The API and worker wait for `migrate` to finish before they start, and `web`
waits for the API to report healthy.

## API service

The service exposes a health endpoint at `/api/health`. Its tests exercise the
routes and need the stack's Postgres running on host port 5434:

    cd apps/api && uv run pytest

The OpenAPI schema is committed at `apps/api/openapi.json`. Regenerate it after
changing any route:

    cd apps/api && uv run export-openapi

## Web app

The frontend lives in `apps/web`. For local development, bring up just the API
and its dependencies (compose pulls in `migrate` and `postgres`), then start the
dev server:

    docker compose -f docker/compose.yml up -d --wait api
    cd apps/web
    pnpm install
    pnpm dev

It serves on http://localhost:3000 and shows the API health status. The browser
fetches `/api/health`, which a dev proxy forwards to the API. The proxy target
defaults to http://localhost:8000; override it with the `API_ORIGIN` environment
variable.

The typed client is generated from the API's OpenAPI schema, not written by
hand. Regenerate it after any route change:

    (cd apps/web && pnpm generate:client)

That reads `apps/api/openapi.json` and rewrites `src/lib/api/schema.d.ts`. Run
`uv run export-openapi` first if the schema itself changed, then commit the
schema and the generated types together so the checked-in client matches the
API.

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

On pushes to main and on every pull request, GitHub Actions runs both suites against a
Postgres service and adds a type check, a lint pass, an OpenAPI drift check, a
web build, and a smoke test that boots the full stack and probes the health
endpoint through the web proxy.
