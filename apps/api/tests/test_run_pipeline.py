import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from support import backdate, pages, versions
from test_discover import routed_fetcher

from api import tasks
from api.orm import Check, JobProgress, Site, utcnow

ROOT = "https://site.test/"


# --- mock site over the fetcher transport seam ------------------------------

def html(title, links=""):
    body = (
        f"<html><head><title>{title}</title>"
        '<meta name="description" content="A clear description of this page, long enough to survive curation.">'
        f"</head><body><main><h1>{title}</h1>"
        "<p>This page carries several sentences of real content so extraction keeps it. "
        "The crawler renders it into an llms.txt entry with a title and a note.</p>"
        f"{links}</main></body></html>"
    )
    return httpx.Response(200, text=body, headers={"content-type": "text/html"})


def link(href):
    return f'<a href="{href}">more</a>'


def two_page_site():
    return {
        "site.test/": html("Home", link("/docs/intro")),
        "site.test/docs/intro": html("Intro Guide"),
    }


def use_site(monkeypatch, engine, routes):
    # run_pipeline builds its own engine and fetcher. Point the engine at the
    # test database and swap the fetcher for one driven by a mock transport
    # over the given routes.
    monkeypatch.setattr(tasks, "get_engine", lambda: engine)
    monkeypatch.setattr(tasks, "Fetcher", lambda limits: routed_fetcher(routes, limits))


class _FakeJob:
    def __init__(self, job_id):
        self.id = job_id


class _FakeContext:
    # The worker hands run_pipeline a JobContext. The task only reads the job id
    # off it, so a job carrying that id is all a direct call needs.
    def __init__(self, job_id):
        self.job = _FakeJob(job_id)


async def run_task(site_id, job_id=1):
    await tasks.run_pipeline.func(_FakeContext(job_id), site_id)


# --- db helpers -------------------------------------------------------------

async def new_site(engine, *, host="site.test", root_url=ROOT):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host=host, root_url=root_url)
            session.add(site)
        return site.id


async def last_check(engine, site_id):
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(Check).where(Check.site_id == site_id).order_by(Check.id.desc()).limit(1)
            )
        ).scalar_one()


async def progress_row(engine, site_id):
    async with AsyncSession(engine) as session:
        return (
            await session.execute(
                select(JobProgress).where(JobProgress.site_id == site_id)
            )
        ).scalar_one_or_none()


# --- tests ------------------------------------------------------------------

async def test_full_run_lands_version_one_with_pages(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())
    site_id = await new_site(engine)

    await run_task(site_id)

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1]
    assert rows[0].trigger == "initial"
    assert rows[0].rendered_text
    urls = {p.url for p in await pages(engine, site_id)}
    assert urls == {ROOT, "https://site.test/docs/intro"}
    assert (await last_check(engine, site_id)).outcome == "changed"


async def test_identical_recheck_publishes_nothing_but_refreshes_inventory(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())
    site_id = await new_site(engine)
    await run_task(site_id)
    first_seen = {p.url: p.last_seen_at for p in await pages(engine, site_id)}

    await backdate(engine, site_id)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1]
    later = {p.url: p.last_seen_at for p in await pages(engine, site_id)}
    assert all(later[url] > first_seen[url] for url in first_seen)
    assert (await last_check(engine, site_id)).outcome == "unchanged"


async def test_mutated_page_lands_version_two(engine, monkeypatch):
    routes = two_page_site()
    use_site(monkeypatch, engine, routes)
    site_id = await new_site(engine)
    await run_task(site_id)

    # Change the home title so the rendered file differs and the gate publishes.
    routes["site.test/"] = html("A Whole New Home", link("/docs/intro"))
    await backdate(engine, site_id)
    await run_task(site_id)

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].trigger == "scheduled"
    assert rows[1].rendered_text != rows[0].rendered_text


async def test_identity_drift_fails_and_preserves_state(engine, monkeypatch):
    routes = two_page_site()
    use_site(monkeypatch, engine, routes)
    site_id = await new_site(engine)
    await run_task(site_id)
    before = {(p.url, p.content_hash) for p in await pages(engine, site_id)}

    # The root now redirects to an unrelated host. The crawler adopts it, so the
    # run must fail on drift rather than publish that host's content.
    routes["site.test/"] = httpx.Response(301, headers={"location": "https://evil.test/"})
    routes["evil.test/"] = html("Impostor")
    await backdate(engine, site_id)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert {(p.url, p.content_hash) for p in await pages(engine, site_id)} == before
    check = await last_check(engine, site_id)
    assert check.outcome == "failed"
    assert check.reason == "identity_drift"
    assert check.detail["observed_host"] == "evil.test"
    row = await progress_row(engine, site_id)
    assert row is not None
    assert row.phase == "failed"


async def test_drift_within_registrable_domain_publishes(engine, monkeypatch):
    routes = two_page_site()
    use_site(monkeypatch, engine, routes)
    site_id = await new_site(engine)
    await run_task(site_id)

    # The owner moves the site onto app.site.test, the same registrable domain.
    # The crawl is trusted rather than failed for drift, so the run completes,
    # publishes a new version, and records the host it landed on.
    routes["site.test/"] = httpx.Response(301, headers={"location": "https://app.site.test/"})
    routes["app.site.test/"] = html("Home", link("/docs/intro"))
    routes["app.site.test/docs/intro"] = html("Intro Guide")
    await backdate(engine, site_id)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1, 2]
    check = await last_check(engine, site_id)
    assert check.outcome == "changed"
    assert check.detail["observed_host"] == "app.site.test"


async def test_crash_records_failed_internal(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())

    async def boom(*args, **kwargs):
        raise RuntimeError("crawl exploded")

    monkeypatch.setattr(tasks, "crawl", boom)
    site_id = await new_site(engine)

    await run_task(site_id)

    assert await versions(engine, site_id) == []
    check = await last_check(engine, site_id)
    assert check.outcome == "failed"
    assert check.reason == "internal"
    async with AsyncSession(engine) as session:
        site = await session.get(Site, site_id)
    assert site.next_check_at > utcnow()
    row = await progress_row(engine, site_id)
    assert row is not None
    assert row.phase == "failed"


async def test_pre_superseded_skips_the_crawl(engine, monkeypatch):
    use_site(monkeypatch, engine, two_page_site())
    site_id = await new_site(engine)
    await run_task(site_id)

    # A follower claims the job while next_check_at still sits in the future. A
    # version exists, so it must return without crawling.
    async def explode(*args, **kwargs):
        raise AssertionError("crawl ran for a superseded job")

    monkeypatch.setattr(tasks, "crawl", explode)
    await run_task(site_id)

    assert [v.number for v in await versions(engine, site_id)] == [1]


async def test_submit_then_run_then_recheck_end_to_end(engine, monkeypatch):
    # The whole slice in one test: submit lands a row and queues the first run,
    # the run publishes version 1, an unchanged recheck publishes nothing, and a
    # mutated recheck publishes version 2.
    from test_sites_api import api_client, ok_probe

    routes = two_page_site()
    async with api_client(engine, probe=ok_probe(final=ROOT)) as client:
        response = await client.post("/api/sites", json={"url": "https://site.test"})
        assert response.status_code == 201

    # The worker would fetch the queued job and run it. Run it inline over the
    # mock transport instead, which is all the task needs given the site id.
    use_site(monkeypatch, engine, routes)
    async with AsyncSession(engine) as session:
        site_id = (
            await session.execute(select(Site.id).where(Site.host == "site.test"))
        ).scalar_one()

    await run_task(site_id)
    assert [v.number for v in await versions(engine, site_id)] == [1]

    await backdate(engine, site_id)
    await run_task(site_id)
    assert [v.number for v in await versions(engine, site_id)] == [1]
    assert (await last_check(engine, site_id)).outcome == "unchanged"

    routes["site.test/"] = html("A Whole New Home", link("/docs/intro"))
    await backdate(engine, site_id)
    await run_task(site_id)

    rows = await versions(engine, site_id)
    assert [v.number for v in rows] == [1, 2]
    assert rows[1].rendered_text != rows[0].rendered_text

    # job_progress phase differs from check.outcome: a clean publish with no
    # reason lands here as succeeded, not degraded.
    row = await progress_row(engine, site_id)
    assert row is not None
    assert row.phase == "succeeded"
