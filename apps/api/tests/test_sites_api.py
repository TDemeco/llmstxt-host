import asyncio
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
import pytest
from procrastinate.testing import InMemoryConnector
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api import sites, tasks
from api.orm import Check, Site, Version, utcnow
from llmstxt_core.fetch import FetchFailure, ProbeResult

FINAL = "https://site.test/en"


# --- stub fetcher over the probe seam ---------------------------------------

class StubFetcher:
    """Answers probe from a fixed value, so submit tests never touch the wire.
    The value is a ProbeResult, a FetchFailure, or a callable taking the URL."""

    def __init__(self, answer):
        self._answer = answer
        self.probed: list[str] = []

    async def probe(self, url):
        self.probed.append(url)
        answer = self._answer
        return answer(url) if callable(answer) else answer

    async def aclose(self):
        pass


def ok_probe(final=FINAL, status=200):
    return ProbeResult(final_url=final, status=status)


@asynccontextmanager
async def api_client(engine, *, probe=None, permits=10):
    from api.main import app

    probe = probe if probe is not None else ok_probe()
    with tasks.app.replace_connector(InMemoryConnector()):
        app.state.probe_semaphore = asyncio.Semaphore(permits)
        app.dependency_overrides[sites.get_engine_dep] = lambda: engine
        app.dependency_overrides[sites.get_fetcher_factory] = lambda: (lambda: StubFetcher(probe))
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                yield client
        finally:
            app.dependency_overrides.clear()


# --- db helpers -------------------------------------------------------------

async def seed_site(engine, *, host="site.test", root_url=FINAL, interval=86400):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host=host, root_url=root_url, check_interval_s=interval)
            session.add(site)
        return site.id


async def add_version(engine, site_id, *, number=1, text="v1 body", degraded_reason=None):
    async with AsyncSession(engine) as session:
        async with session.begin():
            session.add(
                Version(
                    site_id=site_id,
                    number=number,
                    rendered_text=text,
                    render_manifest={},
                    trigger="initial",
                    generator_version="g1",
                    degraded_reason=degraded_reason,
                )
            )


async def add_check(engine, site_id, *, outcome="failed", reason="internal"):
    async with AsyncSession(engine) as session:
        async with session.begin():
            session.add(
                Check(
                    site_id=site_id,
                    started_at=utcnow(),
                    finished_at=utcnow(),
                    trigger="initial",
                    outcome=outcome,
                    reason=reason,
                    detail={},
                )
            )


async def add_enhanced_version(
    engine, site_id, *, number=1, state="full", reasons=None, degraded=None,
    pipeline_version="pipe-1",
):
    # A published version plus the check that published it, linked by version_id,
    # so the API can read enhancement provenance and its source crawl time.
    detail = {} if reasons is None else {"reasons": reasons, "provider": "openrouter"}
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            version = Version(
                site_id=site_id, number=number, rendered_text="body", render_manifest={},
                trigger="initial", generator_version="g1", pipeline_version=pipeline_version,
                enhancement_state=state, enhancement_detail=detail, degraded_reason=degraded,
            )
            session.add(version)
            await session.flush()
            check = Check(
                site_id=site_id, started_at=utcnow(), finished_at=utcnow(), trigger="initial",
                outcome="changed", reason=None, detail={}, version_id=version.id,
            )
            session.add(check)
        return version.created_at, check.started_at


async def site_by_host(engine, host):
    async with AsyncSession(engine) as session:
        return (await session.execute(select(Site).where(Site.host == host))).scalar_one_or_none()


async def site_count(engine):
    async with AsyncSession(engine) as session:
        return (await session.execute(select(func.count()).select_from(Site))).scalar_one()


# --- submit: happy paths ----------------------------------------------------

async def test_submit_creates_site_and_defers_a_real_job(engine):
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": "https://site.test/docs?ref=x"})
        assert response.status_code == 201
        assert response.json() == {"host": "site.test", "action": "created"}

        site = await site_by_host(engine, "site.test")
        assert site is not None
        # The user path and query were discarded and the probe's landing path kept.
        assert site.root_url == FINAL
        assert response.headers["location"] == "/api/sites/site.test"

        # The connector is only the in-memory one inside this block.
        jobs = list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site.id}"))
    assert len(jobs) == 1
    assert jobs[0].task_name == "run_pipeline"
    assert jobs[0].lock == f"site:{site.id}"
    assert jobs[0].queueing_lock == f"site:{site.id}"


async def test_submit_created_even_when_defer_reports_race_lost(engine, monkeypatch):
    # A scheduler tick claiming the job between commit and defer returns False,
    # which is still a successful create, not a 503.
    async def lost_race(app, site_id):
        return False

    monkeypatch.setattr(tasks, "defer_run_pipeline", lost_race)
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
    assert response.status_code == 201
    assert response.json()["action"] == "created"


async def test_resubmit_established_site_is_tracked_and_defers_nothing(engine, monkeypatch):
    site_id = await seed_site(engine)
    await add_version(engine, site_id)
    calls = []
    monkeypatch.setattr(tasks, "defer_run_pipeline", lambda *a: calls.append(a))
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
    assert response.status_code == 200
    assert response.json() == {"host": "site.test", "action": "tracked"}
    assert calls == []


async def test_resubmit_zero_version_site_requeues(engine):
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
        assert response.status_code == 202
        assert response.json() == {"host": "site.test", "action": "requeued"}
        assert len(list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site_id}"))) == 1


async def test_resubmit_zero_version_in_progress_collapses_to_200(engine):
    await seed_site(engine)
    async with api_client(engine) as client:
        # A first submit queues the initial, a second finds it already queued.
        first = await client.post("/api/sites", json={"url": "site.test"})
        assert first.status_code == 202
        second = await client.post("/api/sites", json={"url": "site.test"})
    assert second.status_code == 200
    assert second.json() == {"host": "site.test", "action": "in_progress"}


# --- submit: probe failure mapping ------------------------------------------

@pytest.mark.parametrize(
    "url,reason,status",
    [
        ("https://", "invalid_url", 422),
        ("http://user:pass@site.test/", "userinfo", 422),
        ("http://site.test:8080/", "forbidden_port", 422),
    ],
)
async def test_pre_probe_validation_rejections(engine, url, reason, status):
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": url})
    assert response.status_code == status
    assert response.json()["reason"] == reason


@pytest.mark.parametrize(
    "url,reason",
    [
        ("mailto:foo@example.com", "unsupported_scheme"),
        ("ftp:example.com", "unsupported_scheme"),
        ("ftp://example.com", "unsupported_scheme"),
        ("example.com:8080/docs", "forbidden_port"),
        ("example.com:443/docs", None),
        ("https://example.com", None),
        ("example.com", None),
    ],
)
async def test_scheme_and_port_classification(engine, url, reason):
    # A dotted label before a colon is a host with a port, not a scheme, so
    # "example.com:443" defaults to https and its default port drops on rebuild.
    # A real scheme is only mailto:/ftp:-style names or an explicit "scheme://".
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": url})
    if reason is None:
        assert response.status_code == 201
        assert response.json()["action"] == "created"
    else:
        assert response.status_code == 422
        assert response.json()["reason"] == reason


# --- submit: request body validation ----------------------------------------
# FastAPI's own body errors would return a {"detail": [...]} shape, so the app
# folds them into the same ApiError contract every other rejection uses.

async def _assert_api_error(response):
    assert response.status_code == 422
    body = response.json()
    assert set(body) == {"reason", "message"}
    assert body["reason"] == "invalid_url"


async def test_empty_body_returns_api_error(engine):
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={})
    await _assert_api_error(response)


async def test_non_json_body_returns_api_error(engine):
    async with api_client(engine) as client:
        response = await client.post(
            "/api/sites", content="not json at all", headers={"content-type": "application/json"}
        )
    await _assert_api_error(response)


async def test_url_wrong_type_returns_api_error(engine):
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": 123})
    await _assert_api_error(response)


@pytest.mark.parametrize(
    "answer,reason,status",
    [
        (FetchFailure(url=FINAL, kind="blocked", detail=""), "blocked_address", 422),
        (FetchFailure(url=FINAL, kind="transport", detail=""), "upstream_unreachable", 502),
        (FetchFailure(url=FINAL, kind="redirect", detail=""), "upstream_unreachable", 502),
        (FetchFailure(url=FINAL, kind="deadline", detail=""), "probe_timeout", 504),
        (FetchFailure(url=FINAL, kind="attempt_cap", detail=""), "probe_timeout", 504),
        (ProbeResult(final_url=FINAL, status=404), "root_error", 422),
        (ProbeResult(final_url=FINAL, status=403), "root_error", 422),
        (ProbeResult(final_url=FINAL, status=500), "upstream_unreachable", 502),
        (ProbeResult(final_url=FINAL, status=503), "upstream_unreachable", 502),
    ],
)
async def test_probe_failure_mapping(engine, answer, reason, status):
    async with api_client(engine, probe=answer) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
    assert response.status_code == status
    assert response.json()["reason"] == reason
    # A rejected probe never lands a row.
    assert await site_count(engine) == 0


# --- submit: capacity -------------------------------------------------------

async def test_tracked_cap_rejects_new_site(engine, monkeypatch):
    monkeypatch.setenv("MAX_TRACKED_SITES", "1")
    await seed_site(engine, host="taken.test")
    async with api_client(engine, probe=ok_probe(final="https://fresh.test/")) as client:
        response = await client.post("/api/sites", json={"url": "fresh.test"})
    assert response.status_code == 429
    assert response.json()["reason"] == "at_capacity"
    assert await site_by_host(engine, "fresh.test") is None


async def test_pending_cap_rejects_new_site(engine, monkeypatch):
    monkeypatch.setenv("MAX_PENDING_JOBS", "1")
    async with api_client(engine, probe=ok_probe(final="https://fresh.test/")) as client:
        # Fill the one pending slot with an unrelated queued job.
        await tasks.defer_run_pipeline(tasks.app, 999)
        response = await client.post("/api/sites", json={"url": "fresh.test"})
    assert response.status_code == 429
    assert response.json()["reason"] == "at_capacity"


async def test_pending_cap_rejects_zero_version_requeue(engine, monkeypatch):
    # The cap guards every new defer, so a requeue of a site already admitted
    # is turned away once the pending queue is full, not only a fresh insert.
    monkeypatch.setenv("MAX_PENDING_JOBS", "1")
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        await tasks.defer_run_pipeline(tasks.app, 999)
        response = await client.post("/api/sites", json={"url": "site.test"})
        # The rejected requeue never queued a job for the site.
        site_jobs = list(
            await tasks.app.job_manager.list_jobs_async(task="run_pipeline", lock=f"site:{site_id}")
        )
    assert response.status_code == 429
    assert response.json()["reason"] == "at_capacity"
    assert site_jobs == []


async def test_zero_version_requeue_in_progress_at_full_cap(engine, monkeypatch):
    # This site's own job already fills the single pending slot. A resubmit is
    # in_progress, not 429: the cap guards new work, and no new job is enqueued.
    monkeypatch.setenv("MAX_PENDING_JOBS", "1")
    await seed_site(engine)
    async with api_client(engine) as client:
        first = await client.post("/api/sites", json={"url": "site.test"})
        assert first.status_code == 202
        second = await client.post("/api/sites", json={"url": "site.test"})
    assert second.status_code == 200
    assert second.json() == {"host": "site.test", "action": "in_progress"}


async def test_semaphore_full_rejects_submit(engine):
    async with api_client(engine, permits=0) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
    assert response.status_code == 429
    assert response.json()["reason"] == "at_capacity"


async def test_probe_factory_failure_releases_semaphore(engine):
    # If the fetcher factory raises after the permit is acquired, the permit must
    # still come back or the next submit would be wedged behind a lost slot.
    from api.main import app

    def boom_factory():
        raise RuntimeError("factory down")

    with tasks.app.replace_connector(InMemoryConnector()):
        semaphore = asyncio.Semaphore(1)
        app.state.probe_semaphore = semaphore
        app.dependency_overrides[sites.get_engine_dep] = lambda: engine
        app.dependency_overrides[sites.get_fetcher_factory] = lambda: boom_factory
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                with pytest.raises(RuntimeError):
                    await client.post("/api/sites", json={"url": "site.test"})
        finally:
            app.dependency_overrides.clear()
    assert not semaphore.locked()


async def test_established_site_reads_through_at_cap(engine, monkeypatch):
    monkeypatch.setenv("MAX_TRACKED_SITES", "1")
    site_id = await seed_site(engine)
    await add_version(engine, site_id)
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
    assert response.status_code == 200
    assert response.json()["action"] == "tracked"


# --- submit: queue unavailable ----------------------------------------------

async def test_defer_failure_leaves_a_recoverable_row(engine, monkeypatch):
    async def boom(app, site_id):
        raise RuntimeError("queue down")

    monkeypatch.setattr(tasks, "defer_run_pipeline", boom)
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
    assert response.status_code == 503
    assert response.json()["reason"] == "queue_unavailable"

    site = await site_by_host(engine, "site.test")
    assert site is not None
    # Due now by construction, so the scheduler heals it on its next tick.
    assert site.next_check_at <= utcnow()


# --- check_interval_s threading ---------------------------------------------

async def test_submit_threads_configured_check_interval(engine, monkeypatch):
    monkeypatch.setenv("CHECK_INTERVAL_S", "1234")
    async with api_client(engine) as client:
        response = await client.post("/api/sites", json={"url": "site.test"})
    assert response.status_code == 201
    site = await site_by_host(engine, "site.test")
    assert site.check_interval_s == 1234


# --- GET site: generation_state across all five states ----------------------

async def test_generation_state_pending(engine):
    await seed_site(engine)
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test")
    assert response.status_code == 200
    assert response.json()["generation_state"] == "pending"


async def test_generation_state_queued(engine):
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        await tasks.defer_run_pipeline(tasks.app, site_id)
        response = await client.get("/api/sites/site.test")
    assert response.json()["generation_state"] == "queued"


async def test_generation_state_running(engine):
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        await tasks.defer_run_pipeline(tasks.app, site_id)
        worker = await tasks.app.job_manager.register_worker()
        await tasks.app.job_manager.fetch_job(queues=None, worker_id=worker)
        response = await client.get("/api/sites/site.test")
    assert response.json()["generation_state"] == "running"


async def test_generation_state_ready(engine):
    site_id = await seed_site(engine)
    await add_version(engine, site_id)
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test")
    assert response.json()["generation_state"] == "ready"


async def test_generation_state_failed(engine):
    site_id = await seed_site(engine)
    await add_check(engine, site_id, outcome="failed", reason="no_html")
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test")
    assert response.json()["generation_state"] == "failed"


# --- GET site: shapes -------------------------------------------------------

async def test_get_site_shape_with_version_and_check(engine):
    site_id = await seed_site(engine, interval=3600)
    await add_version(engine, site_id, degraded_reason="truncated_content")
    await add_check(engine, site_id, outcome="changed", reason="truncated_content")
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test")
    body = response.json()
    assert body["host"] == "site.test"
    assert body["root_url"] == FINAL
    assert body["status"] == "active"
    assert body["check_interval_s"] == 3600
    assert body["current_version"]["number"] == 1
    assert body["current_version"]["degraded_reason"] == "truncated_content"
    assert body["last_check"]["outcome"] == "changed"
    assert body["last_check"]["reason"] == "truncated_content"


# --- GET site: enhancement and update provenance ----------------------------

async def test_site_reports_enhancement_and_current_update(engine):
    site_id = await seed_site(engine)
    created_at, crawl_started = await add_enhanced_version(
        engine, site_id, state="full", reasons=["truncated_content"], pipeline_version="pipe-1",
    )
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/site.test")).json()

    enh = body["enhancement"]
    assert enh["state"] == "full"
    assert enh["degraded_reasons"] == ["truncated_content"]
    assert enh["pipeline_version"] == "pipe-1"
    assert datetime.fromisoformat(enh["generated_at"]) == created_at
    # Source crawl time is the publishing check's start, never the version's own
    # creation time.
    assert datetime.fromisoformat(enh["source_crawl_started_at"]) == crawl_started
    # The endpoint always serves a current file with nothing pending.
    assert body["update"] == {
        "state": "current", "pending_since": None, "next_retry_at": None, "reason": None,
    }


async def test_migrated_version_falls_back_to_primary_reason(engine):
    site_id = await seed_site(engine)
    # A version from before enhancement carries an empty detail and only its
    # single primary degradation reason.
    await add_enhanced_version(engine, site_id, state="none", reasons=None, degraded="truncated_content")
    async with api_client(engine) as client:
        enh = (await client.get("/api/sites/site.test")).json()["enhancement"]
    assert enh["state"] == "none"
    assert enh["degraded_reasons"] == ["truncated_content"]


async def test_site_without_version_has_null_enhancement(engine):
    await seed_site(engine)
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/site.test")).json()
    assert body["enhancement"] is None
    assert body["update"]["state"] == "current"


async def test_enhancement_response_omits_operational_fields(engine):
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id, state="partial", reasons=["budget_hit", "llm_failed"])
    async with api_client(engine) as client:
        raw = (await client.get("/api/sites/site.test")).text
    for banned in ("provider", "openrouter", "input_tokens", "reserved_tokens", "cost_micros", "prompt"):
        assert banned not in raw


async def test_get_site_unknown_host_404(engine):
    async with api_client(engine) as client:
        response = await client.get("/api/sites/nope.test")
    assert response.status_code == 404
    assert response.json()["reason"] == "not_found"


# --- GET llms.txt -----------------------------------------------------------

async def test_llms_txt_returns_plain_text(engine):
    site_id = await seed_site(engine)
    await add_version(engine, site_id, text="# site.test\n\nbody")
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test/llms.txt")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.text == "# site.test\n\nbody"


async def test_llms_txt_404_before_first_version(engine):
    await seed_site(engine)
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test/llms.txt")
    assert response.status_code == 404
    assert response.json()["reason"] == "not_found"


# --- lifespan builds the probe semaphore ------------------------------------

async def test_lifespan_builds_probe_semaphore(monkeypatch):
    monkeypatch.setenv("PROBE_CONCURRENCY", "3")
    from api.main import app, lifespan

    with tasks.app.replace_connector(InMemoryConnector()):
        async with lifespan(app):
            semaphore = app.state.probe_semaphore
    assert isinstance(semaphore, asyncio.Semaphore)
    assert semaphore._value == 3
