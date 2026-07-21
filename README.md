# llms.txt platform

Paste a website URL into [llmstxt.host](https://llmstxt.host) to generate a curated, spec conformant `llms.txt`, host it at a stable address, and keep it fresh as the source site changes.

The platform crawls public pages, extracts and curates useful routes, optionally improves descriptions and organization with a bounded model pass, validates the result, and publishes immutable versions only when the rendered file or its generation provenance changes. Visitors can watch a run, inspect the current file, trigger a recheck, browse version history, open pinned historical files, and compare each publication with the one before it.

<a href="https://llmstxt.host/site/www.mkdocs.org">
  <img src="assets/generated-site-mkdocs.png" alt="Generated llms.txt page for www.mkdocs.org with enhanced output and curated sections" width="900">
</a>

Without a configured provider, generation publishes a deterministic file from extracted page data. Crawling, validation, monitoring, hosted files, and version history remain available without model traffic.

## Layout

- `apps/api` : FastAPI service, database wiring, and the shared `llmstxt_core`
  package: the SSRF hardened fetcher (`fetch`), crawl discovery (`discover`),
  extraction, classification (`classify`), assembly, linting, and the
  `pipeline` module that ties them together.
- `apps/web` : Next.js frontend, talking to the API through a typed client
  generated from the committed OpenAPI schema.
- `docker/` : the container stack (Postgres, migrations, API, worker, web).

## Prerequisites

- Python 3.13
- uv
- Node 24
- pnpm 11.13.1
- Docker with the Compose plugin

## Setup

Install the workspace for local development:

    uv sync --all-packages --locked
    (cd apps/web && pnpm install --frozen-lockfile)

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
`ready`, `failed`, or `pending`), its current version metadata, its last check,
an `enhancement` block that reports how the model pass went (see Model
enhancement below), and an `update` block reporting whether the served file is
`current` or held as `pending` (the Model enhancement section below has the
full shape):

    curl https://llmstxt.host/api/sites/example.com

The `pending` in `update.state` is not the `pending` in `generation_state`:
the latter means no version exists yet and the site is waiting on its first
run, while `update.state` marks a hold on a version that already exists and is
still being served.

Fetch the current rendered file as `text/plain` (a `404` until the first version
exists):

    curl https://llmstxt.host/api/sites/example.com/llms.txt

Force a recheck of a tracked site right now, instead of waiting for its next
scheduled interval:

    curl -X POST https://llmstxt.host/api/sites/example.com/check

A `202` means the recheck was accepted: `requeued` when a fresh run was queued,
`in_progress` when a run for the site was already queued or running (nothing new
is enqueued in that case). The response reuses the submit body shape,
`{"host", "action"}`. Rejections return the same `{"reason", "message"}` body:
`404` when no site is tracked under that host, `503` when the queue is briefly
unavailable, and `429` in two cases. `check_cooldown` means the site was checked
too recently, within `CHECK_COOLDOWN_S` seconds of the last check, and the
response carries a `Retry-After` header with the seconds until the window frees
up. `at_capacity` means the pending job cap is full. A recheck that is already
running never reports `at_capacity`, since it enqueues nothing.

The recheck backdates the site so the run is due at once, which is what lets the
forced run through the change detection that would otherwise skip a site not yet
due. The cooldown is the bound that actually caps crawl cost: the per address
rate limit alone would let one caller trigger many rechecks of one site an hour,
so the per site cooldown sits underneath it.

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

Every recheck that changes the file stores a new immutable version, and four
read endpoints project that history:

    curl https://llmstxt.host/api/sites/example.com/versions

- `GET /api/sites/{host}/versions` lists the versions newest first, each with its
  number, creation time, trigger, a typed `change_summary`, and a coarse `change`
  count (pages added, pages removed, and a signed `rendered_bytes_delta`) taken
  from the check that published it. The current version is marked with
  `is_current`. Version one has no `change_summary` or `rendered_bytes_delta`, so
  those fields are `null` there.
- `GET /api/sites/{host}/versions/{number}` returns one version's typed
  `change_summary` and curated structure: the file's own name, summary, and
  sections, each with its entries (`url`, `name`, `note`, `optional`), exactly as
  stored.
- `GET /api/sites/{host}/versions/{number}/llms.txt` serves the exact bytes of a
  pinned version.
- `GET /api/sites/{host}/versions/{number}/diff` returns a plain unified text
  diff of a version against the one before it. Version one, and any version that
  republished byte identical text, returns an empty diff, with a `previous_number`
  that is `null` for the first version and set otherwise so the two cases stay
  distinct.

The two file reads above (the current `/api/sites/{host}/llms.txt` and the file
pinned to one version) carry an `ETag` equal to the version number and honor a
conditional `If-None-Match` request with a `304`. A pinned version and a diff can
never change, so they are cached for a year; the current file is cached for an
hour, since the next recheck can move it. The timeline and the version detail set
`Cache-Control: no-store`, because the list grows and `is_current` moves without
any row changing.

The current file is also served at a stable domain shaped address, so an owner
can proxy it straight from their own site:

    curl https://llmstxt.host/example.com/llms.txt

It answers with the same bytes, `ETag`, one hour cache, and conditional `304` as
the `/api` current route, and a plain text `404` until the first version exists.
Every file response, on all three file routes and on both a `200` and a `304`,
carries an `Llms-Txt-Provenance` header marking the file as unofficial and
naming where to request removal:

    Llms-Txt-Provenance: unofficial; generator="llmstxt.host"; removal="https://llmstxt.host/removal"

### Removal

There is no self serve delete. With no accounts there is nothing to authenticate
a browser request against, so removal is a request a person reviews. An owner
emails `removal@llmstxt.host` from an address at the domain, or places a DNS TXT
record on request, and the page at `/removal` states this.

The order of the operator steps matters, because `description_cache` is keyed by
url and has no `site_id`, so deleting the `sites` row first would cascade the
`pages` and `versions` away and destroy the only record of which urls to purge:

1. Confirm the requester controls the domain out of band: a reply from an address
   at that domain, or a DNS TXT record placed on request.
2. Cancel or drain any queued or running `run_pipeline` job for the site. Those
   are queue rows, not children of `sites`, so the later cascade does not touch
   them.
3. Delete the site's `description_cache` rows by matching the url to the host,
   `DELETE FROM description_cache WHERE url LIKE 'https://{host}/%' OR url LIKE
   'http://{host}/%'`, plus the apex or www sibling if the site had one. A url
   shared with another tracked site loses its cache row here, which only forces
   that other site to re-describe that page on its next run and never loses data.
4. Delete the `sites` row, which cascades `pages`, `versions`, `checks`, and
   `llm_calls`.
5. Verify every route a visitor can reach now returns `404`: `GET /api/sites/{host}`
   and `GET /{host}/llms.txt`.

### Rate limiting

Write requests are limited for each client address: submitting a site and
forcing a recheck are capped at `RATE_LIMIT_PER_HOUR` requests an hour from one
address. Reads are never limited. The limit keys on the address the
reverse proxy reports in an `Llms-Txt-Client-Ip` header that the proxy overwrites
on every request, never on anything the caller can set, so a forged forwarding
header cannot dodge or poison the count. IPv6 callers are keyed on their /64 so
one allocation cannot walk its own prefix past the limit.

Over the limit the service returns `429` with the same `{"reason", "message"}`
body every other rejection uses (`reason` is `rate_limited`) and a `Retry-After`
header giving the seconds until the window frees up.

The counter lives in the API process, so with more than one API replica the limit
becomes per replica. Moving it to a shared store (Postgres) or enforcing it at the
proxy is the path if the API scales out.

### Configuration

All settings are read from the environment with the defaults below:

| Variable | Default | Meaning |
| --- | --- | --- |
| `DATABASE_URL` | local dev Postgres | Postgres connection string, shared by the API, the worker, and migrations. |
| `CHECK_INTERVAL_S` | `86400` | Seconds between rechecks, stamped on a site at creation time. |
| `MAX_TRACKED_SITES` | `10000` | Soft cap on how many sites may be tracked. New submits over the cap get `429`. |
| `MAX_PENDING_JOBS` | `100` | Soft cap on queued and running generation jobs. New submits over the cap get `429`. |
| `RATE_LIMIT_PER_HOUR` | `30` | Write requests allowed from one client address per hour before `429`. |
| `RATE_LIMIT_MAX_KEYS` | `10000` | Hard cap on tracked client addresses. At the cap an unseen address is refused so the map cannot grow without bound. |
| `CHECK_COOLDOWN_S` | `900` | Minimum seconds between forced rechecks of one site (consumed by the recheck endpoint). |
| `PROBE_DEADLINE_S` | `10` | Time budget for a single probe at submit time. |
| `PROBE_CONCURRENCY` | `10` | How many submit probes may run at once. A full slate returns `429`. |
| `PROGRESS_STALE_AFTER_S` | `600` | How long a progress row stays fresh enough to display before a running job shows counts withheld. |
| `PAGE_CAP` | `100` | Maximum pages a crawl keeps for one site. |
| `WORKER_CONCURRENCY` | `5` | How many generation jobs one worker process runs at once. |
| `LLM_UPDATE_PENDING_MAX_HOURS` | `72` | Maximum hours a changed update is held while enhancement keeps failing, before the deterministic file is forced out. Must be positive. |

Model enhancement is off until these are set. It turns on only with a key, both
model identifiers, and all four positive cost rates present; any gap keeps the
stack deterministic. The evaluated default for both tiers is MiniMax-M3.

| Variable | Default | Meaning |
| --- | --- | --- |
| `LLM_PROVIDER_NAME` | `openrouter` | Label for the configured provider, recorded on each call row. |
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` | Base URL of the provider's chat completions endpoint. |
| `LLM_API_KEY` | empty | Provider API key. Empty keeps the stack on the deterministic path. |
| `LLM_DESCRIBE_MODEL` | empty | Model that writes a description for each page. Evaluated default MiniMax-M3. |
| `LLM_SYNTHESIZE_MODEL` | empty | Model that groups pages into sections. Evaluated default MiniMax-M3. |
| `LLM_DESCRIBE_RESPONSE_MODE` | `structured` | `structured` or `prompt_json` for the describe tier (see below). |
| `LLM_SYNTHESIZE_RESPONSE_MODE` | `structured` | `structured` or `prompt_json` for the synthesize tier (see below). |
| `LLM_DESCRIBE_REASONING_EFFORT` | unset | Optional reasoning effort, sent only when set. |
| `LLM_SYNTHESIZE_REASONING_EFFORT` | unset | Optional reasoning effort, sent only when set. |
| `LLM_DESCRIBE_TEXT_CHARS` | `6000` | Page text truncation before it enters a describe prompt. |
| `LLM_DESCRIBE_BATCH_SIZE` | `10` | Pages per describe request (10 is the ceiling). |
| `LLM_DESCRIBE_OUTPUT_TOKENS` | `1200` | Output token ceiling for one describe request. |
| `LLM_SYNTHESIZE_OUTPUT_TOKENS` | `16000` | Output token ceiling for the synthesis request. It echoes every placed URL into sections, so it scales with the page count and is sized to not truncate a large site. |
| `LLM_GENERATION_TOKEN_BUDGET` | `120000` | Hard token cap for one generation, durable across worker retries. |
| `LLM_DAILY_BUDGET_MICROS` | `0` | Soft daily spend ceiling in micros. Zero disables all model traffic. |
| `LLM_DESCRIBE_INPUT_MICROS_PER_MILLION` | `0` | Describe input cost rate. Must be positive to enable model calls. |
| `LLM_DESCRIBE_OUTPUT_MICROS_PER_MILLION` | `0` | Describe output cost rate. Must be positive to enable model calls. |
| `LLM_SYNTHESIZE_INPUT_MICROS_PER_MILLION` | `0` | Synthesis input cost rate. Must be positive to enable model calls. |
| `LLM_SYNTHESIZE_OUTPUT_MICROS_PER_MILLION` | `0` | Synthesis output cost rate. Must be positive to enable model calls. |

Changing any input or output bound needs a pipeline version bump so cached
descriptions built under the old bound are not reused. Reasoning effort is read
from the host environment and is not forwarded by compose, so an unset value
never becomes a stray empty string on the wire.

## Monitoring and scaling

A tracked site is rechecked on its own interval. Every fifteen minutes the
scheduler wakes, counts the sites whose `next_check_at` has passed, and queues a
fresh full recrawl for each, most overdue first. A recheck runs the same
pipeline the first generation did: crawl, classify, optionally enhance with a
model, render, lint, then a publish gate that writes a new immutable version
when the rendered file changed, the generator or pipeline version moved, or the
enhancement improved on what is already published. A recheck whose inputs
changed but whose enhancement fails holds the current version instead of
publishing a downgrade, waiting as a pending update until the model recovers
(see Monitored updates below). A permanent 404, 410, or canonical replacement
of a page is recorded as loss evidence and no longer degrades the crawl's own
outcome. When generation inputs are unchanged and the current version is fully
enhanced, the recheck reuses the stored descriptions and manifest and spends
nothing on the model. An unchanged site refreshes its stored inventory and
records a check, but mints no new version, so version history stays honest
about what changed. Each version after the first stores a semantic summary
of the changes between its rendered manifest and the previous version's
manifest. Versions published by manual checks are labeled in history.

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

## Robustness

The product was exercised end to end against a broad set of real websites:
documentation sites, the sites of client rendered app frameworks, news and
media, marketing and company pages, SaaS product sites, ecommerce, personal
blogs, sites in Japanese, Arabic and Simplified Chinese, government and
institutional sites, huge single page specifications, and deliberately hostile
cases (robots denials, bot protection, non HTML roots, and domains that do not
exist). The gallery on the landing page links a curated subset of these, each
with its live generated file so the output can be read directly.

What holds up: sites that ship readable HTML from the server produce files with
accurate titles, summaries, and real page entries. Redirects are followed and
recorded, both apex to www and http to https. Shift_JIS, Arabic, and Chinese
content decodes and renders correctly in the general case. A huge single page is
truncated to fit and kept, with the truncation recorded on the version. A robots
denial or a non HTML root is refused with an explanation on the site page rather
than failing silently, and a domain that does not resolve is refused at submit
time before any run starts.

The product was exercised against a hand picked corpus spanning the cases above. Most targets produced a published file, while hostile roots were refused with an explanation. The landing page shows six manually inspected outputs chosen to clear a high bar for the public gallery. These results describe that corpus, not the web.

### Known limitations

These are properties of what the crawler can see, not gaps in a given feature,
so each is described by its mechanism:

- Sites that render their content in the browser: the crawler reads the server
  HTML only, so their files are built from what the server sends, often little
  more than titles and links. When most of a version's pages carried little
  extractable text relative to their size, the site page notes it, so the
  reader knows how much text the crawl actually saw. The ratio is about page
  weight, not completeness: a file can be genuinely useful and still carry the
  note when the site wraps its text in heavy markup. Headless rendering
  is the known fix and is deliberately left out.
- Sites behind bot protection or a WAF: when the protection answers with an
  error status, the crawl is reported as failed or refused rather than bypassed.
  Protection that answers with a normal page instead is crawled as ordinary
  content.
- Very large sites: the crawl is bounded by a page cap and a crawl deadline, so
  the file samples the site rather than covering it, and a partial crawl skips
  model enhancement because an incomplete inventory is an unsafe base for a
  synthesized structure. This shows as a degraded reason on the site page.
- Pages that declare a legacy encoding alias (such as `x-sjis`) or no encoding at
  all: the decoder falls back to UTF-8, so such pages can show replacement
  characters in their entries while the rest of the site renders fine.
- Non English sites: page classification leans on English keywords, so these
  sites more often land most entries in the Optional section with less structure
  promotion, though titles, summaries, and descriptions still render correctly.
- The model layer is best effort: when a model call fails or exceeds its token
  budget for a generation, the file still publishes deterministically from the
  extracted content, recorded as a degraded state on the site page rather than a
  blocked publication.

A failure of a whole class would be a bug; these are properties of the input the
crawler can see, and the site page states the specific reason for each site.

## Model enhancement

Every full generation can go one step past the deterministic file. When a
provider is configured, the pipeline asks a model to write a short description
for each page that needs one, then to group the kept pages into named sections.
Both results run through the same llms.txt linter the deterministic path uses,
so a model can make the file richer but never malformed. Nothing a model returns
is trusted as markdown: descriptions are length checked, and a section plan must
reference the exact set of kept URLs or the pipeline discards the model output
and publishes the deterministic file instead.

Each stored version records how its enhancement went, reported by the site read
endpoint under `enhancement.state`:

- `full` : the model wrote the site synthesis and a valid description for every
  page that needed one.
- `partial` : the synthesis is valid, but at least one page that needed a
  description fell back to its extracted metadata.
- `none` : no valid synthesis, so the published file is the deterministic one.

When a run degrades, `enhancement.degraded_reasons` explains why, drawn from
`partial_crawl` (the crawl itself was incomplete), `budget_hit` (a spend or
token ceiling stopped the model), `llm_failed` (the provider could not produce
usable output), and `truncated_content` (a page was cut before the model saw all
of it).

### Monitored updates

On a scheduled recheck, when the crawl inputs changed but the model enhanced
regeneration cannot produce a good file (the provider failed, or the day's
budget is spent), the pipeline does not publish the worse deterministic file
over a better enhanced one. The current version keeps serving instead, and the
update is held, recorded as an `update_pending` outcome on the check.

The site read endpoint's `update` block reports the hold:

- `state` : `pending` for a held update, `current` for the normal case, where
  the served file is the latest the pipeline produced.
- `pending_since` : when the hold opened. Present only while pending.
- `reason` : why the model could not deliver, `llm_failed` or `budget_hit`.
  Present only while pending.
- `next_retry_at` : when the next attempt is scheduled. It reads null while a
  retry is already queued or running, and null when the site is overdue and no
  retry has been scheduled yet.

Each retry re-attempts the model, so a provider that recovers publishes a
fresh enhanced file on the next recheck and clears the hold. Two conditions
force the deterministic file out even without a recovered model:

- A confirmed permanent loss of a page the served file still links (a 404, a
  410, or a canonical tag that replaces the page) publishes the deterministic
  file immediately, because the served file is now wrong.
- A deadline: while the crawl keeps succeeding, the hold is bounded by
  `LLM_UPDATE_PENDING_MAX_HOURS` (default 72). Once such a hold has run past that
  window, the deterministic file built from that crawl publishes and the hold
  ends.

One honest limit is worth stating plainly: that deadline only bounds a hold
whose crawl keeps succeeding while the model is the thing that keeps failing. A
site that cannot be crawled completely, one page erroring transiently on every
retry, holds without bound, and that is deliberate. An incomplete crawl can
neither confirm that a linked page is gone nor produce a file safe to publish,
so there is no deterministic fallback to force out, and the hold waits for a
clean crawl rather than a clock.

### Budgets

Two independent ceilings bound model spend, and both default to off:

- `LLM_GENERATION_TOKEN_BUDGET` is a hard cap on the tokens one generation may
  reserve. It is durable across worker retries of the same job, so a crash and
  requeue cannot spend the budget twice.
- `LLM_DAILY_BUDGET_MICROS` is a soft daily ceiling in micros (millionths of a
  dollar). It is checked without a lock, so concurrent jobs can overshoot it by
  a small bounded amount, a deliberate trade-off to avoid serializing every
  generation. A value of zero disables all provider traffic: the run records a
  skip and publishes the deterministic file.

Spend is estimated from token counts and the four configured rate settings,
which is why every rate must be positive for enhancement to run. Without a rate
there is no safe estimate, so the pipeline stays deterministic rather than risk
unbounded spend.

### Response mode

Some providers accept a JSON schema on the request and then ignore it, answering
`200` without enforcing the shape. For those, set the tier's response mode to
`prompt_json`, which folds the schema into the prompt and starts in the
compatible mode directly rather than spending a retry to discover the provider
does not enforce it. Providers that honor a schema use the default `structured`.
MiniMax-M3 runs in `prompt_json`.

### Choosing models

`scripts/evaluate_models.py` measures candidate models over a fixed, committed
corpus of extracted page inputs before any get wired into a deployment. It runs
the real describe and synthesize schemas through the production client and cost
accounting, refuses to start without an explicit spend cap, and writes machine
metrics (schema success, token and cost totals, a projected cost for 100 pages,
and latency) alongside blind, randomized description and synthesis outputs for a
human to score. It needs the stack's Postgres running, since it uses a throwaway
site and job on the same database.

    cd apps/api && uv run python scripts/evaluate_models.py \
      --describe-model "model-a:prompt_json" --describe-model "model-b" \
      --synthesize-model "model-a:prompt_json" --synthesize-model "model-b" \
      --max-spend-micros 1000000 --output /tmp/model-eval.json

That first pass writes the metrics, a blind scoring template
(`model-eval.scores.json`), and a measurement artifact
(`model-eval.artifact.json`) next to the output. Fill in the template, then rank
the pairs against the quality and cost gates without spending again:

    cd apps/api && uv run python scripts/evaluate_models.py \
      --scores /tmp/model-eval.scores.json \
      --artifact /tmp/model-eval.artifact.json \
      --output /tmp/model-eval-final.json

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
and its dependencies (Compose pulls in `migrate` and `postgres`), then start the
dev server from the repository root:

    docker compose -p llmstxt-readme-web -f docker/compose.yml up -d --wait api
    (cd apps/web && pnpm install --frozen-lockfile)
    (cd apps/web && pnpm dev)

It serves on http://localhost:3000. The web app submits sites, follows live crawl progress, renders the hosted current file, lets a visitor request a manual recheck, shows monitored update holds, and exposes immutable version history with pinned files, semantic summaries, curated sections, and text diffs. Browser requests use the same-origin `/api/*` path, which the Next development rewrite forwards to the API. The proxy target defaults to http://localhost:8000 and can be changed with `API_ORIGIN`.

After stopping the dev server, tear down only this stack:

    docker compose -p llmstxt-readme-web -f docker/compose.yml down -v

The typed client is generated from the API's OpenAPI schema, not written by
hand. Regenerate it after any route change:

    (cd apps/web && pnpm generate:client)

That reads `apps/api/openapi.json` and rewrites `src/lib/api/schema.d.ts`. Run
`uv run export-openapi` first if the schema itself changed, then commit the
schema and the generated types together so the checked-in client matches the
API.

## End to end check

One Playwright test drives a real browser through the whole generate flow:
submit a URL, watch the crawl step advance, then read the finished file. It runs
against an overlay stack that replays a small recorded crawl of a fictional site
from disk, so the run is deterministic and never touches the network. The
overlay mounts the recording into the api and worker and sets `FETCHER_REPLAY_DIR`
on both, which switches the submit probe and the crawl over to reading their
bytes from the recording. The switch is off by default, so dev and prod always
fetch the live internet.

Boot the overlay stack, install the browser once, and run the test from the
repository root:

    (cd apps/web && pnpm install --frozen-lockfile)
    (cd apps/web && pnpm exec playwright install --with-deps chromium)
    docker compose -p llmstxt-readme-e2e -f docker/compose.yml -f docker/compose.e2e.yml up -d --build --wait
    (cd apps/web && pnpm e2e)

It drives http://localhost:3000 by default; point it elsewhere with the
`E2E_BASE_URL` environment variable. Tear down only this stack:

    docker compose -p llmstxt-readme-e2e -f docker/compose.yml -f docker/compose.e2e.yml down -v

## Local verification

Install the locked dependencies first, then run the repository gates below. The Python, OpenAPI drift, web, and smoke groups mirror CI. Lock and Compose checks are additional local checks.

### Python

    docker compose -p llmstxt-readme-python -f docker/compose.yml up -d --wait postgres
    uv run ruff check .
    (cd apps/api && uv run mypy)
    (cd apps/api && uv run pytest)
    docker compose -p llmstxt-readme-python -f docker/compose.yml down -v

### OpenAPI and generated client drift

    (cd apps/api && uv run export-openapi)
    (cd apps/web && pnpm generate:client)
    git ls-files --error-unmatch apps/api/openapi.json apps/web/src/lib/api/schema.d.ts > /dev/null
    git diff --exit-code -- apps/api/openapi.json apps/web/src/lib/api/schema.d.ts

### Web

    (cd apps/web && pnpm lint)
    (cd apps/web && pnpm typecheck)
    (cd apps/web && pnpm test)
    (cd apps/web && pnpm build)

### Lock and Compose configuration

    uv lock --check
    docker compose -f docker/compose.yml config --quiet
    POSTGRES_PASSWORD=validation-only docker compose -f docker/compose.yml -f docker/compose.prod.yml config --quiet
    docker compose -f docker/compose.yml -f docker/compose.e2e.yml config --quiet

### Smoke

    (cd apps/web && pnpm exec playwright install --with-deps chromium)
    docker compose -p llmstxt-readme-e2e -f docker/compose.yml -f docker/compose.e2e.yml up -d --build --wait
    curl -fsS http://localhost:3000/api/health | grep '"ok"'
    (cd apps/web && pnpm e2e)
    docker compose -p llmstxt-readme-e2e -f docker/compose.yml -f docker/compose.e2e.yml down -v

The inline validation value is used only for Compose interpolation and is never written to a file.
