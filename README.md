# llms.txt platform

Generates a curated, spec conformant llms.txt for a website, with change
detection that recrawls on a schedule and publishes a new version only when the
rendered file actually changes. The
project is growing into a platform: a monorepo with a FastAPI service and a
shared pipeline that crawls a site and renders its llms.txt, run both from the
command line and as a background queue task.

Right now the API serves a health endpoint and three site endpoints (submit a
URL, read a site's state, fetch its current llms.txt), the pipeline runs from the
command line through `crawl-preview`, and the same pipeline runs as a queue task
that stores each crawl as an immutable version in the database.

## Layout

- `apps/api` : FastAPI service, database wiring, and the shared `llmstxt_core`
  package: the SSRF hardened fetcher (`fetch`), crawl discovery (`discover`),
  extraction, classification (`classify`), assembly, linting, and the
  `pipeline` module that ties them together.
- `apps/web` : Next.js frontend, talking to the API through a typed client
  generated from the committed OpenAPI schema.
- `docker/` : the container stack (Postgres, migrations, API, worker, web).

## Setup

Install the workspace for local development:

    uv sync --all-packages

## Running the stack

One command builds the images and brings up every service, waiting until the
database and API report healthy and the worker has started. The `--build` flag
rebuilds after you change source; drop it on a fresh clone if you prefer:

    docker compose -f docker/compose.yml up -d --build --wait

The stack has five services:

- `postgres` : Postgres 18 on host port 5434, holding the platform's `llmstxt`
  database.
- `migrate` : a one-shot job that installs the queue schema on a fresh database
  and runs `alembic upgrade head`. It is safe to run again: the queue-schema
  step is skipped once the tables exist, so a re-run is a clean no-op.
- `api` : the FastAPI service on host port 8000, health endpoint at
  `/api/health`.
- `worker` : the queue worker. It runs generation jobs and three periodic tasks:
  every fifteen minutes a scheduler defers every site whose recheck has come due,
  every ten minutes a sweep requeues jobs whose worker died mid-run, and nightly
  a cleanup deletes old finished jobs so the queue table does not grow without
  bound.
- `web` : the Next.js frontend on host port 3000. It reaches the API through a
  same-origin `/api/*` proxy. In production Caddy owns that same-origin route,
  sending `/api/*` straight to the API container, so the web app's own proxy
  never carries production API traffic. This dev stack also publishes the API on
  localhost:8000 for direct use.

The API and worker wait for `migrate` to finish before they start, and `web`
waits for the API to report healthy.

The published ports above bind to `127.0.0.1` only. A container port published
on `0.0.0.0` is reachable from the internet even behind a host firewall, since
Docker writes its own iptables rules, so the dev conveniences stay on loopback.

## Deployment

Production layers a second compose file over the base one. The overlay adds a
Caddy reverse proxy as the only public service and points the database at a real
password. Caddy owns ports 80 and 443 (plus 443/udp for HTTP/3) and terminates
TLS, fetching and renewing certificates automatically for `llmstxt.host`. It
routes `/api/*` to the API and everything else to the web app, and redirects
`www.llmstxt.host` to the bare domain. The application services keep their
loopback publishing from the base file, so nothing but Caddy is exposed.

Work through the prerequisites first, then start the stack. On a clean host,
top to bottom:

1. Create a `.env` file next to the compose files with `POSTGRES_PASSWORD`. The
   overlay reads it from there and refuses to start without it. That password is
   the Postgres superuser password and the credential in every service's
   `DATABASE_URL`:

        POSTGRES_PASSWORD=<a long random secret>

   Generate a URL-safe value, since it is embedded in a `DATABASE_URL`
   connection string and URL-reserved characters would break parsing:

        openssl rand -hex 32

   The password takes effect only on the first initialization of an empty
   database volume. Changing it later requires resetting the volume or altering
   the role in place.

2. Point the domain's A records at the host. Both the apex `llmstxt.host` and
   `www.llmstxt.host` need a record: each gets its own certificate, and the www
   redirect needs one too.

3. Make ports 80 and 443 reachable from the internet. If they are closed, ACME
   certificate issuance fails and Caddy retries it in a loop.

With those in place, build the images and bring up the stack:

    docker compose -f docker/compose.yml -f docker/compose.prod.yml up -d --build --wait

## API service

The service exposes a health endpoint at `/api/health`. Its tests exercise the
routes and need the stack's Postgres running on host port 5434:

    cd apps/api && uv run pytest

The OpenAPI schema is committed at `apps/api/openapi.json`. Regenerate it after
changing any route:

    cd apps/api && uv run export-openapi

### Site endpoints

Submit a URL to start tracking it. The service runs a quick probe through the
crawler that reads only headers, resolving the real host the site lands on after
any redirect, then queues the first generation:

    curl -X POST https://llmstxt.host/api/sites \
      -H 'content-type: application/json' \
      -d '{"url": "https://example.com"}'

    {"host": "example.com", "action": "created"}

A `201` means a new site was created and its first run queued (the response
carries a `Location` header pointing at the site resource). A `202` requeues a
site whose earlier initial run failed, and a `200` means the site is already
tracked (`tracked`) or its initial run is already under way (`in_progress`).
Rejections return a JSON body of `{"reason", "message"}`: `422` for a bad URL or
an origin that refuses (`4xx`), `502` for an unreachable origin, `504` for a
probe that ran out of time, `429` when the service is at capacity, and `503`
when the queue is briefly unavailable (the row is still created and picked up on
the next scheduler tick).

Three things worth knowing about submit:

- Submitting a URL submits its host. The path, query, and fragment you send are
  discarded before the probe, and the probe's own landing path (after any
  redirect) is what the crawl starts from.
- The capacity limits are soft admission guards, not hard ceilings. Concurrent
  submits can overshoot them by a small bounded amount.
- `CHECK_INTERVAL_S` sets the recheck cadence stamped on a site when it is first
  created. Changing it later does not rewrite the interval on sites that already
  exist.

Read a site's state, including a coarse `generation_state` (`queued`, `running`,
`ready`, `failed`, or `pending`), its current version metadata, and its last
check:

    curl https://llmstxt.host/api/sites/example.com

Fetch the current rendered file as `text/plain` (a `404` until the first version
exists):

    curl https://llmstxt.host/api/sites/example.com/llms.txt

Poll live progress while a generation runs. The `state` mirrors the queue and
the last check (`queued`, `running`, `succeeded`, `degraded`, or `failed`), while
`phase` and `counters` show where a running crawl is:

    curl https://llmstxt.host/api/sites/example.com/progress

    {
      "state": "running",
      "phase": "crawling",
      "counters": {"discovered": 42, "fetched": 18, "described": 0, "page_cap": 100},
      "outcome": {"reason": null, "degraded_reason": null},
      "version_ready": true,
      "updated_at": "2026-07-18T12:00:00Z"
    }

Polling contract: call once a second while `state` is `queued` or `running`, and
stop once it reaches a terminal `succeeded`, `degraded`, or `failed`. The `phase`,
`counters.page_cap`, and `updated_at` fields are `null` and the count fields are
`0` whenever the run has no fresh progress to show (claimed but not yet reporting,
or between runs). `version_ready` is the one boolean that decides whether a
rendered file exists to show, independent of the current run's state.

### Configuration

All settings are read from the environment with the defaults below:

| Variable | Default | Meaning |
| --- | --- | --- |
| `DATABASE_URL` | local dev Postgres | Postgres connection string, shared by the API, the worker, and migrations. |
| `CHECK_INTERVAL_S` | `86400` | Seconds between rechecks, stamped on a site at creation time. |
| `MAX_TRACKED_SITES` | `10000` | Soft cap on how many sites may be tracked. New submits over the cap get `429`. |
| `MAX_PENDING_JOBS` | `100` | Soft cap on queued and running generation jobs. New submits over the cap get `429`. |
| `PROBE_DEADLINE_S` | `10` | Time budget for a single probe at submit time. |
| `PROBE_CONCURRENCY` | `10` | How many submit probes may run at once. A full slate returns `429`. |
| `PROGRESS_STALE_AFTER_S` | `600` | How long a progress row stays fresh enough to display before a running job shows counts withheld. |
| `PAGE_CAP` | `100` | Maximum pages a crawl keeps for one site. |
| `WORKER_CONCURRENCY` | `5` | How many generation jobs one worker process runs at once. |

## Monitoring and scaling

A tracked site is rechecked on its own interval. Every fifteen minutes the
scheduler wakes, counts the sites whose `next_check_at` has passed, and queues a
fresh full recrawl for each, most overdue first. A recheck runs the same
pipeline the first generation did: crawl, classify, render, lint, then a publish
gate that writes a new immutable version only when the rendered file actually
changed (or the generator itself was upgraded). An unchanged site refreshes its
stored inventory and records a check, but mints no new version, so version
history stays honest about what changed.

The scheduler is also the recovery path. A site is due the moment it is created,
so if the submit request could not queue its first run (a brief queue outage
returns `503`), the next tick picks the row up and runs it. The same holds for a
worker that dies mid-run: a separate sweep requeues the stalled job.

Backpressure lives on the queue side. Each tick only defers up to the room left
under `MAX_PENDING_JOBS`, skipping sites that already have a job in flight, so a
backlog degrades freshness (checks slip a tick) rather than growing the queue
without bound. The scheduler logs the overdue backlog, how many it deferred, and
how full the queue is on every tick, which is the operator's window until the UI
grows one.

Throughput scales two ways, and the effective crawl concurrency is the product
of both. `WORKER_CONCURRENCY` sets how many jobs one worker process runs at once
on its event loop (page extraction runs on a thread, so the loop keeps serving
the other jobs while it parses). Running more worker replicas multiplies that: procrastinate hands each
job to exactly one worker through `FOR UPDATE SKIP LOCKED`, so replicas share the
one queue with no coordination. Add them with compose:

    docker compose -f docker/compose.yml up -d --scale worker=3

## CLI generator preview

`crawl-preview` runs the whole generation pipeline against a live site and
prints the resulting llms.txt to stdout, with counters and diagnostics on
stderr. It never touches the database, so it doubles as a quick probe of what
the platform would ship for a site. It calls no model: entry names and notes
come straight from each page's extracted metadata.

    cd apps/api && uv run crawl-preview https://example.com

`--max-pages N` caps the crawl, and `--json` prints the full result (outcome,
discovery mode, manifest, lint report, counters) as JSON instead of the file
body.

The exit code says how the run ended: 0 for a rendered file (including a
degraded one from a partial crawl or from a page cut at the fetch size cap),
3 when robots.txt disallows the crawl, 4
when the site is unreachable, 5 when it returned no usable HTML, 6 when the
crawl budget expired before any page was kept, and 7 when the rendered output
failed validation. argparse keeps its own 2 for usage errors.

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

## Tests

The API suite runs from the repo root:

    (cd apps/api && uv run pytest)

On pushes to main and on every pull request, GitHub Actions runs the suite against a
Postgres service and adds a type check, a lint pass, an OpenAPI drift check, a
web build, and a smoke test that boots the full stack and probes the health
endpoint through the web proxy.
