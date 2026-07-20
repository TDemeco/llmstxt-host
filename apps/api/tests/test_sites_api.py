import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from procrastinate.testing import InMemoryConnector
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from support import backdate
from test_store import _seed_full_version, make_run

from api import sites, tasks
from api.orm import Check, JobProgress, Site, Version, utcnow
from api.sites import _derive_progress
from api.store import close_run
from llmstxt_core.fetch import FetchFailure, ProbeResult

FINAL = "https://site.test/en"
HOST = "site.test"

# Fixed markers for the pending update tests. Both are tz aware UTC so the API
# serializes them the same way the closeout wrote them.
SINCE = datetime(2026, 1, 1, 9, 0, 0, tzinfo=timezone.utc)
RETRY = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)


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

async def seed_site(engine, *, host="site.test", root_url=FINAL, interval=86400, next_check_at=None):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host=host, root_url=root_url, check_interval_s=interval)
            if next_check_at is not None:
                site.next_check_at = next_check_at
            session.add(site)
        return site.id


async def add_version(engine, site_id, *, number=1, text="v1 body", degraded_reason=None, thin_share=None):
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
                    thin_share=thin_share,
                )
            )


async def add_check(engine, site_id, *, outcome="failed", reason="internal", started_at=None, detail=None):
    started = started_at if started_at is not None else utcnow()
    async with AsyncSession(engine) as session:
        async with session.begin():
            session.add(
                Check(
                    site_id=site_id,
                    started_at=started,
                    finished_at=utcnow(),
                    trigger="initial",
                    outcome=outcome,
                    reason=reason,
                    detail=detail or {},
                )
            )


def _min_manifest() -> dict:
    return {"site_name": "s", "summary": "", "sections": []}


async def seed_version(engine, host, *, number, text, trigger="scheduled",
                       degraded_reason=None, manifest=None, change_summary=None) -> int:
    # Insert one version for an existing site, keyed by host so the tests read
    # the way the endpoints do, and return its id so a publishing check can point
    # at it. Stores a full manifest, since the detail endpoint reads site_name
    # and summary out of it (the existing add_version stores {} and would raise).
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site_id = (
                await session.execute(select(Site.id).where(Site.host == host))
            ).scalar_one()
            version = Version(
                site_id=site_id, number=number, rendered_text=text,
                render_manifest=manifest if manifest is not None else _min_manifest(),
                trigger=trigger, generator_version="g1", degraded_reason=degraded_reason,
                change_summary=change_summary,
            )
            session.add(version)
            await session.flush()
            return version.id


async def add_publishing_check(engine, host, version_id, *, detail) -> None:
    # The one check that published a version carries its id. The timeline joins
    # on this, so its detail is where the change counts live.
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site_id = (
                await session.execute(select(Site.id).where(Site.host == host))
            ).scalar_one()
            session.add(Check(
                site_id=site_id, started_at=utcnow(), finished_at=utcnow(),
                trigger="scheduled", outcome="changed", reason=None,
                detail=detail, version_id=version_id,
            ))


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
    # A version predating the thin_share column surfaces as null, not zero.
    assert body["current_version"]["thin_share"] is None
    assert body["last_check"]["outcome"] == "changed"
    assert body["last_check"]["reason"] == "truncated_content"


async def test_get_site_surfaces_thin_share(engine):
    site_id = await seed_site(engine)
    await add_version(engine, site_id, thin_share=0.25)
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/site.test")).json()
    assert body["current_version"]["thin_share"] == 0.25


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


async def test_pending_update_reports_marker_schedule_and_reason(engine):
    # Seed the next check in the future so the retry time survives: an idle
    # pending site reports next_check_at only while it is still ahead.
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    await add_enhanced_version(engine, site_id)
    await add_check(
        engine, site_id, outcome="update_pending",
        detail={"pending_since": SINCE.isoformat(), "pending_reason": "llm_failed",
                "next_retry_at": RETRY.isoformat(), "enhancement_result": "unavailable",
                "job_id": 7, "forced_fallback_evaluated": True, "generation_changed": True},
    )
    async with api_client(engine) as client:
        body = (await client.get(f"/api/sites/{HOST}")).json()
    assert body["update"]["state"] == "pending"
    assert body["update"]["pending_since"] == SINCE.isoformat().replace("+00:00", "Z")
    assert body["update"]["next_retry_at"] == body["next_check_at"]
    assert body["update"]["reason"] == "llm_failed"
    # The artifact stays served and ready while its replacement waits.
    assert body["generation_state"] == "ready"


async def test_failed_check_during_episode_still_reports_pending(engine):
    # A partial crawl mid episode copies the marker, so the API keeps saying
    # pending rather than flapping back to current.
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    await add_check(
        engine, site_id, outcome="failed", reason="partial_crawl",
        detail={"pending_since": SINCE.isoformat(), "pending_reason": "budget_hit"},
    )
    async with api_client(engine) as client:
        body = (await client.get(f"/api/sites/{HOST}")).json()
    assert body["update"]["state"] == "pending"
    assert body["update"]["reason"] == "budget_hit"


async def test_no_marker_means_current_with_null_fields(engine):
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    async with api_client(engine) as client:
        body = (await client.get(f"/api/sites/{HOST}")).json()
    assert body["update"] == {
        "state": "current", "pending_since": None,
        "next_retry_at": None, "reason": None,
    }


async def test_pending_with_an_active_retry_job_reports_null_next_retry(engine):
    # Once the retry is queued or running, next_check_at still holds the old due
    # time until that job's closeout. Serving it would show a retry time in the
    # past, so the field goes null while a job is active.
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    await add_check(engine, site_id, outcome="update_pending",
                    detail={"pending_since": SINCE.isoformat(), "pending_reason": "llm_failed"})
    async with api_client(engine) as client:
        # The in-memory queue only exists inside this block, so the retry is
        # deferred here the same way the generation state tests fake queue state.
        await tasks.defer_run_pipeline(tasks.app, site_id)
        body = (await client.get(f"/api/sites/{HOST}")).json()
    assert body["update"]["state"] == "pending"
    assert body["update"]["next_retry_at"] is None


async def test_pending_idle_with_past_due_time_reports_null_next_retry(engine):
    # The scheduler can leave a due site unqueued when the job cap is full, so a
    # pending site sits past its next check with no active job. A past due time is
    # not a real next attempt, so the field goes null even while the site is idle.
    site_id = await seed_site(engine, next_check_at=utcnow() - timedelta(hours=2))
    await add_enhanced_version(engine, site_id)
    await add_check(engine, site_id, outcome="update_pending",
                    detail={"pending_since": SINCE.isoformat(), "pending_reason": "llm_failed"})
    async with api_client(engine) as client:
        body = (await client.get(f"/api/sites/{HOST}")).json()
    assert body["update"]["state"] == "pending"
    assert body["generation_state"] == "ready"
    assert body["update"]["next_retry_at"] is None


@pytest.mark.parametrize("bad_since", ["not-a-timestamp", 12345])
async def test_unparseable_pending_since_reads_as_current(engine, bad_since):
    # A hand edited or backfilled row can hold a pending_since that is not a valid
    # ISO string, or not a string at all. The database is a boundary, so the page
    # treats it as no marker rather than crashing on the parse.
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    await add_check(engine, site_id, outcome="update_pending",
                    detail={"pending_since": bad_since, "pending_reason": "llm_failed"})
    async with api_client(engine) as client:
        response = await client.get(f"/api/sites/{HOST}")
    assert response.status_code == 200
    assert response.json()["update"]["state"] == "current"


async def test_nonstring_pending_reason_reads_as_null(engine):
    # A non string pending_reason must not fail response validation. The marker
    # still holds, but the reason drops to null rather than taking down the page.
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    await add_check(engine, site_id, outcome="update_pending",
                    detail={"pending_since": SINCE.isoformat(), "pending_reason": 123})
    async with api_client(engine) as client:
        response = await client.get(f"/api/sites/{HOST}")
    assert response.status_code == 200
    body = response.json()
    assert body["update"]["state"] == "pending"
    assert body["update"]["reason"] is None


async def test_get_site_schedule_comes_from_the_post_queue_read(engine, monkeypatch):
    # A retry can close out in the gap between the site read and the queue read:
    # it commits a fresh pending check and a future next_check_at, then leaves the
    # queue. Reading the queue before the Site row, and re-reading that row after,
    # keeps every schedule field from the snapshot taken after the queue read
    # rather than a copy frozen before the retry landed.
    site_id = await seed_site(engine, next_check_at=utcnow() - timedelta(hours=1))
    await add_enhanced_version(engine, site_id)
    await add_check(engine, site_id, outcome="update_pending",
                    detail={"pending_since": SINCE.isoformat(), "pending_reason": "llm_failed"})

    new_retry = utcnow() + timedelta(hours=1)

    async def finishing_retry(queried_site_id):
        # Stand in for the retry closing out between the two reads: advance the
        # schedule and record a fresh pending check, then report no active job.
        async with AsyncSession(engine, expire_on_commit=False) as session:
            async with session.begin():
                site = (
                    await session.execute(select(Site).where(Site.id == queried_site_id))
                ).scalar_one()
                site.next_check_at = new_retry
                session.add(Check(
                    site_id=queried_site_id, started_at=utcnow(), finished_at=utcnow(),
                    trigger="scheduled", outcome="update_pending", reason=None,
                    detail={"pending_since": SINCE.isoformat(), "pending_reason": "llm_failed",
                            "next_retry_at": new_retry.isoformat()},
                ))
        return False, None

    monkeypatch.setattr(sites, "_job_states", finishing_retry)
    async with api_client(engine) as client:
        body = (await client.get(f"/api/sites/{HOST}")).json()

    # The future retry surfaces instead of the stale past due time, so the field
    # is present and equals the top level schedule the post queue read produced.
    assert body["update"]["state"] == "pending"
    assert body["update"]["next_retry_at"] is not None
    assert body["update"]["next_retry_at"] == body["next_check_at"]
    assert datetime.fromisoformat(body["next_check_at"]) == new_retry


async def test_get_site_last_check_orders_by_id_not_finished_at(engine):
    # A backward clock step can give a newer recovery check an earlier finished_at
    # than the pending check it supersedes. Ordering last_check by id matches the
    # closeout's newest check read, so a cleared episode is not resurrected by a
    # stale timestamp.
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    later = utcnow()
    earlier = later - timedelta(minutes=1)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            # The pending check finished at the later wall clock time but was
            # recorded first, so it holds the lower id.
            session.add(Check(
                site_id=site_id, started_at=earlier, finished_at=later,
                trigger="scheduled", outcome="update_pending", reason=None,
                detail={"pending_since": SINCE.isoformat(), "pending_reason": "llm_failed"},
            ))
            await session.flush()
            # The recovery check was recorded after it, so it takes the higher id
            # even though the clock stepped back and its finished_at reads earlier.
            session.add(Check(
                site_id=site_id, started_at=earlier, finished_at=earlier,
                trigger="scheduled", outcome="unchanged", reason=None, detail={},
            ))
    async with api_client(engine) as client:
        body = (await client.get(f"/api/sites/{HOST}")).json()
    # The higher id recovery check is newest, so the marker is gone and the
    # banner clears.
    assert body["update"]["state"] == "current"
    assert body["last_check"]["outcome"] == "unchanged"


async def test_pending_responses_omit_operational_fields(engine):
    # Drive a real update_pending closeout so the served detail is exactly what
    # the writer records, not a hand picked safe subset. The site response echoes
    # the newest check's detail verbatim, so a provider, model, token, or cost
    # internal that ever slipped into that write would surface here.
    site_id = await seed_site(engine)
    await _seed_full_version(engine, site_id)
    await backdate(engine, site_id)
    await close_run(
        engine, site_id,
        make_run(text="brand new deterministic", state="none", degraded="llm_failed",
                 generation_changed=True),
        started_at=utcnow(),
    )
    async with api_client(engine) as client:
        site_resp = await client.get(f"/api/sites/{HOST}")
        progress_raw = (await client.get(f"/api/sites/{HOST}/progress")).text
    assert site_resp.json()["update"]["state"] == "pending"
    site_raw = site_resp.text
    for banned in ("provider", "model", "token", "cost"):
        assert banned not in site_raw
        assert banned not in progress_raw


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


# --- GET llms.txt: caching, ETag, and provenance ----------------------------

async def test_current_file_carries_cache_etag_and_provenance(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=3, text="# Example\n")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/llms.txt")
    assert res.status_code == 200
    assert res.text == "# Example\n"
    assert res.headers["cache-control"] == "public, max-age=3600"
    assert res.headers["etag"] == '"3"'
    assert res.headers["llms-txt-provenance"] == (
        'unofficial; generator="llmstxt.host"; removal="https://llmstxt.host/removal"'
    )


async def test_current_file_conditional_get_returns_304_with_headers(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=3, text="# Example\n")
    async with api_client(engine) as client:
        res = await client.get(
            "/api/sites/example.com/llms.txt", headers={"If-None-Match": '"3"'}
        )
    assert res.status_code == 304
    assert res.text == ""
    assert res.headers["etag"] == '"3"'
    assert res.headers["cache-control"] == "public, max-age=3600"
    assert res.headers["llms-txt-provenance"].startswith("unofficial;")


async def test_current_file_stale_etag_returns_the_body(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=3, text="# Example\n")
    async with api_client(engine) as client:
        res = await client.get(
            "/api/sites/example.com/llms.txt", headers={"If-None-Match": '"2"'}
        )
    assert res.status_code == 200
    assert res.text == "# Example\n"


async def test_current_file_conditional_get_variant_validators(engine):
    # Proxying caches send more than a single strong tag: a wildcard, the weak
    # form, and a list of several tags joined by commas all have to hit the
    # 304 path.
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=3, text="# Example\n")
    for header in ('*', 'W/"3"', '"1", "3"'):
        async with api_client(engine) as client:
            res = await client.get(
                "/api/sites/example.com/llms.txt", headers={"If-None-Match": header}
            )
        assert res.status_code == 304, header


async def test_current_file_declares_text_plain_utf8(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=3, text="# Example\n")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/llms.txt")
    assert res.headers["content-type"] == "text/plain; charset=utf-8"


async def test_current_file_404_is_still_json(engine):
    await seed_site(engine, host="bare.example")  # tracked, no version
    async with api_client(engine) as client:
        res = await client.get("/api/sites/bare.example/llms.txt")
    assert res.status_code == 404
    assert res.json()["reason"] == "not_found"


# --- check now: force a recheck ---------------------------------------------

async def test_defer_passes_manual_trigger(monkeypatch):
    seen = []

    async def fake_defer(app, site_id, *, trigger=None):
        seen.append((app, site_id, trigger))
        return True

    monkeypatch.setattr(tasks, "defer_run_pipeline", fake_defer)
    assert await sites._defer(7, trigger="manual") is True
    assert seen == [(tasks.app, 7, "manual")]


async def test_check_now_unknown_host_404(engine):
    async with api_client(engine) as client:
        response = await client.post("/api/sites/nope.test/check")
    assert response.status_code == 404
    assert response.json()["reason"] == "not_found"


async def test_check_now_backdates_and_requeues(engine):
    # A site not due yet, with no run in flight and no recent check. Forcing a
    # check backdates it to now and queues a fresh run.
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")
        assert response.status_code == 202
        assert response.json() == {"host": "site.test", "action": "requeued"}
        jobs = list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert len(jobs) == 1
    assert jobs[0].task_name == "run_pipeline"
    assert jobs[0].task_kwargs == {"site_id": site_id, "trigger": "manual"}
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at <= utcnow()


async def test_check_now_commits_the_backdate_before_deferring(engine, monkeypatch):
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    seen = []

    async def observe_defer(deferred_site_id, trigger=None):
        site = await site_by_host(engine, "site.test")
        seen.append((deferred_site_id, trigger, site.next_check_at <= utcnow()))
        return True

    monkeypatch.setattr(sites, "_defer", observe_defer)
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")

    assert response.status_code == 202
    assert seen == [(site_id, "manual", True)]


async def test_check_now_doing_job_is_in_progress_without_backdate(engine):
    # A run already doing means the recheck is under way, so the call reports it
    # and leaves the future schedule untouched.
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    async with api_client(engine) as client:
        await start_doing(site_id)
        response = await client.post("/api/sites/site.test/check")
        jobs = list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert response.status_code == 202
    assert response.json() == {"host": "site.test", "action": "in_progress"}
    # Only the running job exists, no second one was queued.
    assert len(jobs) == 1
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at > utcnow()


async def test_check_now_todo_job_is_in_progress_without_backdate(engine):
    # A run already queued short circuits the same way a running one does.
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    async with api_client(engine) as client:
        await tasks.defer_run_pipeline(tasks.app, site_id)
        response = await client.post("/api/sites/site.test/check")
    assert response.status_code == 202
    assert response.json()["action"] == "in_progress"
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at > utcnow()


async def test_check_now_backdate_defeats_superseded_guard(engine):
    # The point of the backdate: a site with a live version and a future schedule
    # would be swallowed by the superseded guard. After the backdate the guard
    # lets the run through instead of bowing out.
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    await add_version(engine, site_id)
    before = await site_by_host(engine, "site.test")
    # Control: as seeded, the pre run guard would discard the run.
    assert await tasks._pre_superseded(engine, before) is True
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")
    assert response.status_code == 202
    assert response.json()["action"] == "requeued"
    after = await site_by_host(engine, "site.test")
    assert after.next_check_at <= utcnow()
    # The deferred run now proceeds.
    assert await tasks._pre_superseded(engine, after) is False


async def test_check_now_cooldown_rejects_recent_check(engine):
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    await add_check(engine, site_id, outcome="changed", reason=None, started_at=utcnow())
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")
        jobs = list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert response.status_code == 429
    assert response.json()["reason"] == "check_cooldown"
    retry_after = int(response.headers["retry-after"])
    assert 0 < retry_after <= 900
    # Refused before any backdate or enqueue.
    assert jobs == []
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at > utcnow()


async def test_check_now_after_cooldown_window_requeues(engine):
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    # The last check started well past the cooldown window, so a fresh run is fine.
    await add_check(
        engine, site_id, outcome="changed", reason=None,
        started_at=utcnow() - timedelta(seconds=1000),
    )
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")
        jobs = list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert response.status_code == 202
    assert response.json()["action"] == "requeued"
    assert len(jobs) == 1


async def test_check_now_at_capacity_when_it_would_enqueue(engine, monkeypatch):
    monkeypatch.setenv("MAX_PENDING_JOBS", "1")
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    async with api_client(engine) as client:
        # Fill the one pending slot with an unrelated job.
        await tasks.defer_run_pipeline(tasks.app, 999)
        response = await client.post("/api/sites/site.test/check")
        jobs = list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert response.status_code == 429
    assert response.json()["reason"] == "at_capacity"
    assert jobs == []
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at > utcnow()


async def test_check_now_running_recheck_never_at_capacity(engine, monkeypatch):
    # This site's own run fills the single pending slot. Forcing a check reports
    # in_progress, never at_capacity, because no new work would be admitted.
    monkeypatch.setenv("MAX_PENDING_JOBS", "1")
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        await start_doing(site_id)
        response = await client.post("/api/sites/site.test/check")
    assert response.status_code == 202
    assert response.json()["action"] == "in_progress"


async def test_check_now_queued_twin_at_full_cap_is_in_progress(engine, monkeypatch):
    # A twin that fills the last pending slot after the fast path check must read
    # as in_progress, not at_capacity: the site already has the requested run
    # queued. The single loop cannot interleave a real enqueue, so drive the
    # observable outcome instead: make the fast path miss and the second check
    # under the lock catch, with the queue at its cap. Without that second check
    # the call would reach the cap branch and answer 429, so this pins the fix.
    monkeypatch.setenv("MAX_PENDING_JOBS", "1")
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    calls = {"n": 0}

    async def flaky(_site_id):
        # First call is the top fast path, the second is under the lock.
        calls["n"] += 1
        return calls["n"] >= 2

    monkeypatch.setattr(sites, "_site_has_active_job", flaky)
    async with api_client(engine) as client:
        # The site's own run fills the one pending slot, so the cap is full.
        await tasks.defer_run_pipeline(tasks.app, site_id)
        response = await client.post("/api/sites/site.test/check")
    assert response.status_code == 202
    assert response.json()["action"] == "in_progress"
    # In_progress, so no backdate happened.
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at > utcnow()


async def test_check_now_under_lock_active_job_short_circuits(engine, monkeypatch):
    # The second check under the lock is the safety net for a run that slips in
    # after the fast path check at the top. A versionless site whose racing run
    # is still doing must not get a second crawl backdated inside the cooldown
    # window. The single loop cannot reproduce the true interleaving, so test the
    # observable outcome: make the fast path miss and the check under the lock
    # catch, then assert in_progress with no backdate and no defer. Without that
    # second check the call would backdate and requeue here.
    site_id = await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))
    calls = {"n": 0}

    async def flaky(_site_id):
        # First call is the top fast path, the second is under the lock.
        calls["n"] += 1
        return calls["n"] >= 2

    monkeypatch.setattr(sites, "_site_has_active_job", flaky)
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")
        # The short circuit returns before any defer, so no job was queued.
        jobs = list(await tasks.app.job_manager.list_jobs_async(lock=f"site:{site_id}"))
    assert response.status_code == 202
    assert response.json()["action"] == "in_progress"
    assert jobs == []
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at > utcnow()


async def test_check_now_defer_race_lost_reports_in_progress(engine, monkeypatch):
    # A twin enqueued between the backdate commit and the defer makes defer report
    # False. The call is in_progress, and the backdate still committed first.
    await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))

    async def lost_race(app, site_id, *, trigger=None):
        assert trigger == "manual"
        return False

    monkeypatch.setattr(tasks, "defer_run_pipeline", lost_race)
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")
    assert response.status_code == 202
    assert response.json()["action"] == "in_progress"
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at <= utcnow()


async def test_check_now_defer_failure_returns_503_and_leaves_due_row(engine, monkeypatch):
    await seed_site(engine, next_check_at=utcnow() + timedelta(hours=1))

    async def boom(app, site_id, *, trigger=None):
        assert trigger == "manual"
        raise RuntimeError("queue down")

    monkeypatch.setattr(tasks, "defer_run_pipeline", boom)
    async with api_client(engine) as client:
        response = await client.post("/api/sites/site.test/check")
    assert response.status_code == 503
    assert response.json()["reason"] == "queue_unavailable"
    # The backdate committed, so the scheduler heals the due site on its next tick.
    site = await site_by_host(engine, "site.test")
    assert site.next_check_at <= utcnow()


# --- lifespan builds the probe semaphore and the limiter --------------------

async def test_lifespan_builds_probe_semaphore(monkeypatch):
    monkeypatch.setenv("PROBE_CONCURRENCY", "3")
    from api.main import app, lifespan

    with tasks.app.replace_connector(InMemoryConnector()):
        async with lifespan(app):
            semaphore = app.state.probe_semaphore
    assert isinstance(semaphore, asyncio.Semaphore)
    assert semaphore._value == 3


async def test_lifespan_builds_rate_limiter(monkeypatch):
    from api.main import app, lifespan
    from api.ratelimit import FixedWindowCounter, MissingHeaderSignal

    with tasks.app.replace_connector(InMemoryConnector()):
        async with lifespan(app):
            counter = app.state.rate_limit_counter
            skips = app.state.rate_limit_skips
    assert isinstance(counter, FixedWindowCounter)
    assert isinstance(skips, MissingHeaderSignal)


# --- rate limiting on the real app ------------------------------------------

async def test_rate_limiter_mounted_ahead_of_the_router(engine, monkeypatch):
    # A real counter with a limit of one, so the second submit is refused by the
    # middleware before it can reach the endpoint, probe, or touch the database.
    from api.main import app
    from api.ratelimit import FixedWindowCounter, MissingHeaderSignal

    counter = FixedWindowCounter(limit=1, window_s=3600, max_keys=100, clock=lambda: 0.0)
    monkeypatch.setattr(app.state, "rate_limit_counter", counter, raising=False)
    monkeypatch.setattr(app.state, "rate_limit_skips", MissingHeaderSignal(), raising=False)
    async with api_client(engine) as client:
        header = {"Llms-Txt-Client-Ip": "203.0.113.7"}
        first = await client.post("/api/sites", json={"url": "site.test"}, headers=header)
        second = await client.post("/api/sites", json={"url": "site.test"}, headers=header)
    assert first.status_code == 201
    assert second.status_code == 429
    assert second.json()["reason"] == "rate_limited"
    assert second.headers["retry-after"] == "3600"
    # The refused request never reached the endpoint, so no second row appeared.
    assert await site_count(engine) == 1


async def test_health_exposes_rate_limit_skip_totals(monkeypatch):
    # FastAPI strips any field the response model does not declare, so this would
    # fail if HealthStatus did not carry the skip totals.
    from support import ensure_test_db

    from api.main import app
    from api.ratelimit import MissingHeaderSignal

    ensure_test_db()
    signal = MissingHeaderSignal()
    signal.absent = 3
    signal.malformed = 1
    monkeypatch.setattr(app.state, "rate_limit_skips", signal, raising=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        body = (await client.get("/api/health")).json()
    assert body["status"] == "ok"
    assert body["rate_limit_skips"] == {"absent": 3, "malformed": 1}


# ===========================================================================
# Progress endpoint and derivation
# ===========================================================================

# A fixed clock for the pure derivation tests. The stale bound and the clock are
# arguments to _derive_progress, so no database or wall clock is involved.
_NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
_STALE_S = 600


def make_row(*, job_id=1, phase="crawling", discovered=5, fetched=3, described=2,
             page_cap=25, updated_at=_NOW):
    return JobProgress(
        job_id=job_id, site_id=1, phase=phase, discovered=discovered,
        fetched=fetched, described=described, page_cap=page_cap,
        detail={}, updated_at=updated_at,
    )


def make_check(*, outcome="failed", reason="internal"):
    return Check(
        site_id=1, started_at=_NOW, finished_at=_NOW, trigger="initial",
        outcome=outcome, reason=reason, detail={},
    )


def assert_withheld(result):
    assert result.phase is None
    assert result.counters.discovered == 0
    assert result.counters.fetched == 0
    assert result.counters.described == 0
    assert result.counters.page_cap is None
    assert result.updated_at is None


def derive(**kwargs):
    args = dict(
        row=None, last_check=None, has_todo=False, doing_id=None,
        version_ready=False,
    )
    args.update(kwargs)
    return _derive_progress(**args, stale_after_s=_STALE_S, now=_NOW)


# --- queue and progress helpers (used inside an api_client block) ------------

async def start_doing(site_id):
    # Defer a run and pull it into doing, returning the queue job id so a
    # progress row can be seeded against the job that would have written it.
    await tasks.defer_run_pipeline(tasks.app, site_id)
    worker = await tasks.app.job_manager.register_worker()
    job = await tasks.app.job_manager.fetch_job(queues=None, worker_id=worker)
    return job.id


async def defer_twin(site_id):
    # A second todo behind a running job. defer_run_pipeline refuses this once a
    # doing job exists, so configure and defer the twin directly.
    lock = f"site:{site_id}"
    await tasks.run_pipeline.configure(lock=lock, queueing_lock=lock).defer_async(site_id=site_id)


async def add_progress(engine, site_id, job_id, *, phase="crawling", discovered=5,
                       fetched=3, described=2, page_cap=25, updated_at=None):
    async with AsyncSession(engine) as session:
        async with session.begin():
            row = JobProgress(
                job_id=job_id, site_id=site_id, phase=phase, discovered=discovered,
                fetched=fetched, described=described, page_cap=page_cap, detail={},
            )
            if updated_at is not None:
                row.updated_at = updated_at
            session.add(row)


# --- pure derivation: rule 1, a doing job -----------------------------------

def test_derive_running_with_fresh_matching_row():
    result = derive(
        row=make_row(job_id=7, phase="describing", discovered=10, fetched=8, described=4),
        doing_id=7,
    )
    assert result.state == "running"
    assert result.phase == "describing"
    assert result.counters.discovered == 10
    assert result.counters.fetched == 8
    assert result.counters.described == 4
    assert result.counters.page_cap == 25
    assert result.updated_at == _NOW


def test_derive_running_no_row_withheld():
    result = derive(row=None, doing_id=7)
    assert result.state == "running"
    assert_withheld(result)


def test_derive_running_stale_row_withheld():
    stale = make_row(job_id=7, updated_at=_NOW - timedelta(seconds=_STALE_S + 1))
    result = derive(row=stale, doing_id=7)
    assert result.state == "running"
    assert_withheld(result)


def test_derive_running_row_at_stale_boundary_shown():
    # The bound is inclusive: a row exactly at the edge is still fresh.
    edge = make_row(job_id=7, updated_at=_NOW - timedelta(seconds=_STALE_S))
    result = derive(row=edge, doing_id=7)
    assert result.state == "running"
    assert result.phase == "crawling"


def test_derive_running_mismatched_job_withheld():
    result = derive(row=make_row(job_id=1), doing_id=7)
    assert result.state == "running"
    assert_withheld(result)


def test_derive_running_terminal_phase_row_withheld():
    # The row can hold a terminal phase the queue and checks own, so it never
    # surfaces as a live phase here.
    result = derive(row=make_row(job_id=7, phase="succeeded"), doing_id=7)
    assert result.state == "running"
    assert_withheld(result)


def test_derive_doing_outranks_todo_twin():
    # Rule 1 beats rule 2: a site with a running job and a queued twin reports
    # running, the deliberate divergence from _generation_state.
    result = derive(row=None, doing_id=7, has_todo=True)
    assert result.state == "running"


# --- pure derivation: rule 2, a queued job ----------------------------------

def test_derive_todo_over_old_failed_check_is_queued():
    result = derive(has_todo=True, last_check=make_check(outcome="failed", reason="internal"))
    assert result.state == "queued"
    assert_withheld(result)


# --- pure derivation: rule 3, terminal checks -------------------------------

@pytest.mark.parametrize("outcome", ["changed", "unchanged"])
def test_derive_terminal_no_reason_is_succeeded(outcome):
    result = derive(last_check=make_check(outcome=outcome, reason=None))
    assert result.state == "succeeded"
    assert result.outcome.reason is None
    assert result.outcome.degraded_reason is None
    assert_withheld(result)


@pytest.mark.parametrize("outcome", ["changed", "unchanged"])
def test_derive_terminal_with_reason_is_degraded(outcome):
    result = derive(last_check=make_check(outcome=outcome, reason="truncated_content"))
    assert result.state == "degraded"
    assert result.outcome.degraded_reason == "truncated_content"
    assert result.outcome.reason is None


def test_derive_terminal_failed_carries_reason():
    result = derive(last_check=make_check(outcome="failed", reason="identity_drift"))
    assert result.state == "failed"
    assert result.outcome.reason == "identity_drift"
    assert result.outcome.degraded_reason is None


@pytest.mark.parametrize(
    "reason", ["budget_hit", "llm_failed", "partial_crawl", "truncated_content"]
)
def test_derive_any_degraded_reason_maps_to_degraded(reason):
    # Enhancement reasons map the same way the deterministic ones do: any
    # reason present on a changed or unchanged check is degraded.
    result = derive(last_check=make_check(outcome="changed", reason=reason))
    assert result.state == "degraded"
    assert result.outcome.degraded_reason == reason


# --- pure derivation: rule 4, nothing yet -----------------------------------

def test_derive_no_job_no_check_is_queued():
    result = derive()
    assert result.state == "queued"
    assert_withheld(result)


def test_derive_version_ready_passes_through():
    assert derive(version_ready=True).version_ready is True
    assert derive(version_ready=False).version_ready is False


# --- route wiring -----------------------------------------------------------

async def test_progress_route_running_with_row(engine):
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        job_id = await start_doing(site_id)
        await add_progress(engine, site_id, job_id, phase="crawling",
                           discovered=7, fetched=4, described=1, page_cap=25)
        response = await client.get("/api/sites/site.test/progress")
    body = response.json()
    assert response.status_code == 200
    assert body["state"] == "running"
    assert body["phase"] == "crawling"
    assert body["counters"] == {"discovered": 7, "fetched": 4, "described": 1, "page_cap": 25}
    assert body["updated_at"] is not None


async def test_progress_route_doing_outranks_todo_twin(engine):
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        await start_doing(site_id)
        await defer_twin(site_id)
        response = await client.get("/api/sites/site.test/progress")
    assert response.json()["state"] == "running"


async def test_progress_route_resubmit_todo_over_old_failed(engine):
    # A zero version site with a queued retry over an old failed check reports
    # queued, not the stale failed terminal.
    site_id = await seed_site(engine)
    await add_check(engine, site_id, outcome="failed", reason="internal")
    async with api_client(engine) as client:
        await tasks.defer_run_pipeline(tasks.app, site_id)
        response = await client.get("/api/sites/site.test/progress")
    assert response.json()["state"] == "queued"


async def test_progress_route_terminal_succeeded(engine):
    site_id = await seed_site(engine)
    await add_version(engine, site_id)
    await add_check(engine, site_id, outcome="changed", reason=None)
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test/progress")
    body = response.json()
    assert body["state"] == "succeeded"
    assert body["version_ready"] is True


async def test_progress_route_degraded_initial_partial_crawl(engine):
    # A zero version site whose first publish flagged degraded is a changed check
    # with reason partial_crawl, so the endpoint reports degraded.
    site_id = await seed_site(engine)
    await add_check(engine, site_id, outcome="changed", reason="partial_crawl")
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test/progress")
    body = response.json()
    assert body["state"] == "degraded"
    assert body["outcome"]["degraded_reason"] == "partial_crawl"


async def test_progress_route_update_pending_maps_to_succeeded(engine):
    # A pending update is a terminal success for the run that produced it: the
    # newest check has no degraded reason, so the progress view reports succeeded
    # with the served file still ready.
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    await add_check(engine, site_id, outcome="update_pending", reason=None,
                    detail={"pending_since": SINCE.isoformat(), "pending_reason": "llm_failed"})
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/site.test/progress")).json()
    assert body["state"] == "succeeded"
    assert body["version_ready"] is True


async def test_progress_route_update_pending_with_reason_is_degraded(engine):
    # A pending update whose check carries a degraded reason maps to degraded,
    # the same as any other reason bearing terminal check.
    site_id = await seed_site(engine)
    await add_enhanced_version(engine, site_id)
    await add_check(engine, site_id, outcome="update_pending", reason="partial_crawl",
                    detail={"pending_since": SINCE.isoformat(), "pending_reason": "budget_hit"})
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/site.test/progress")).json()
    assert body["state"] == "degraded"
    assert body["outcome"]["degraded_reason"] == "partial_crawl"
    assert body["version_ready"] is True


async def test_progress_route_superseded_falls_through_to_check(engine):
    # Looks like the terminal succeeded test, but covers a different production
    # path: a superseded run deleted its row, so with no row the newest check of
    # the winning run owns the terminal state.
    site_id = await seed_site(engine)
    await add_version(engine, site_id)
    await add_check(engine, site_id, outcome="unchanged", reason=None)
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test/progress")
    assert response.json()["state"] == "succeeded"


async def test_progress_route_finishing_race_reports_running(engine):
    # The retry is still doing while an old failed check sits in the table. The
    # queue read comes first, so the endpoint reports running and the client
    # keeps polling instead of stranding on the stale terminal.
    site_id = await seed_site(engine)
    await add_check(engine, site_id, outcome="failed", reason="internal")
    async with api_client(engine) as client:
        await start_doing(site_id)
        response = await client.get("/api/sites/site.test/progress")
    assert response.json()["state"] == "running"


async def test_progress_route_rule4_no_job_no_check_queued(engine):
    await seed_site(engine)
    async with api_client(engine) as client:
        response = await client.get("/api/sites/site.test/progress")
    body = response.json()
    assert body["state"] == "queued"
    assert body["version_ready"] is False


async def test_progress_route_unknown_host_404(engine):
    async with api_client(engine) as client:
        response = await client.get("/api/sites/nope.test/progress")
    assert response.status_code == 404
    assert response.json()["reason"] == "not_found"


async def test_progress_route_host_canonicalization(engine):
    await seed_site(engine, host="site.test")
    async with api_client(engine) as client:
        mixed = await client.get("/api/sites/SITE.test/progress")
        dotted = await client.get("/api/sites/site.test./progress")
    assert mixed.status_code == 200
    assert dotted.status_code == 200


async def test_progress_route_withheld_fields_serialize_as_null(engine):
    site_id = await seed_site(engine)
    async with api_client(engine) as client:
        await tasks.defer_run_pipeline(tasks.app, site_id)
        response = await client.get("/api/sites/site.test/progress")
    body = response.json()
    assert body["phase"] is None
    assert body["updated_at"] is None
    assert body["counters"]["page_cap"] is None
    assert body["counters"]["discovered"] == 0
    assert body["counters"]["fetched"] == 0
    assert body["counters"]["described"] == 0


# ===========================================================================
# Version timeline
# ===========================================================================

FULL_CHANGE_SUMMARY = {
    "schema": 1,
    "entries_added": {
        "count": 2,
        "urls": ["https://example.com/a", "https://example.com/b"],
    },
    "entries_removed": {"count": 1, "urls": ["https://example.com/c"]},
    "entries_renamed": {"count": 1, "urls": ["https://example.com/d"]},
    "notes_changed": {"count": 1, "urls": ["https://example.com/e"]},
    "optional_flips": {"count": 1, "urls": ["https://example.com/f"]},
    "entries_moved": {"count": 1, "urls": ["https://example.com/g"]},
    "sections_added": ["Guides"],
    "sections_removed": ["Legacy"],
    "sections_renamed": [["Old docs", "Documentation"]],
    "summary_reworded": True,
    "site_name_changed": True,
    "deployment_change": True,
    "enhancement": "improved",
}


async def test_timeline_serializes_fully_typed_change_summary(engine):
    await seed_site(engine, host="example.com")
    await seed_version(
        engine,
        "example.com",
        number=1,
        text="a\n",
        change_summary=FULL_CHANGE_SUMMARY,
    )

    async with api_client(engine) as client:
        item = (await client.get("/api/sites/example.com/versions")).json()["versions"][0]

    assert item["change_summary"] == FULL_CHANGE_SUMMARY
    assert "schema_version" not in item["change_summary"]


async def test_version_endpoints_serialize_null_change_summary(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")

    async with api_client(engine) as client:
        timeline = (await client.get("/api/sites/example.com/versions")).json()["versions"][0]
        detail = (await client.get("/api/sites/example.com/versions/1")).json()

    assert timeline["change_summary"] is None
    assert detail["change_summary"] is None


async def test_change_summary_accepts_future_schema_and_drops_unknown_keys(engine):
    stored = {
        "schema": 2,
        "entries_added": {
            "count": 1,
            "urls": ["https://example.com/a"],
            "future_nested": "ignored",
        },
        "sections_added": ["Guides"],
        "future_top_level": {"ignored": True},
    }
    await seed_site(engine, host="example.com")
    await seed_version(
        engine,
        "example.com",
        number=1,
        text="a\n",
        change_summary=stored,
    )

    async with api_client(engine) as client:
        summary = (await client.get("/api/sites/example.com/versions/1")).json()[
            "change_summary"
        ]

    assert summary["schema"] == 2
    assert summary["entries_added"] == {
        "count": 1,
        "urls": ["https://example.com/a"],
    }
    assert summary["sections_added"] == ["Guides"]
    assert "schema_version" not in summary
    assert "future_top_level" not in summary
    assert "future_nested" not in summary["entries_added"]
    assert summary["entries_removed"] is None
    assert summary["enhancement"] is None


@pytest.mark.parametrize(
    "counted",
    [
        {"count": 0, "urls": ["https://example.com/a"]},
        {"count": 1, "urls": []},
        {"count": 2, "urls": ["https://example.com/a"]},
        {
            "count": 21,
            "urls": [f"https://example.com/{index}" for index in range(19)],
        },
        {
            "count": 21,
            "urls": [f"https://example.com/{index}" for index in range(21)],
        },
    ],
)
def test_change_summary_rejects_invalid_counted_url_samples(counted):
    with pytest.raises(ValidationError):
        sites.ChangeSummary.model_validate({"schema": 1, "entries_added": counted})


@pytest.mark.parametrize(
    "change_summary",
    [
        {"schema": "2"},
        {"schema": 1, "deployment_change": "false"},
        {"schema": 1, "summary_reworded": 1},
        {
            "schema": 1,
            "entries_added": {
                "count": "1",
                "urls": ["https://example.com/a"],
            },
        },
    ],
)
async def test_change_summary_rejects_coercible_known_types_at_endpoint(
    engine, change_summary
):
    await seed_site(engine, host="example.com")
    await seed_version(
        engine,
        "example.com",
        number=1,
        text="a\n",
        change_summary=change_summary,
    )

    async with api_client(engine) as client:
        with pytest.raises(ValidationError):
            await client.get("/api/sites/example.com/versions/1")


async def test_timeline_newest_first_with_current_marked(engine):
    await seed_site(engine, host="example.com")
    v1 = await seed_version(engine, "example.com", number=1, text="a\n", trigger="initial")
    await add_publishing_check(engine, "example.com", v1, detail={"pages_added": 5, "pages_removed": 0})
    v2 = await seed_version(engine, "example.com", number=2, text="ab\n")
    await add_publishing_check(
        engine, "example.com", v2,
        detail={"pages_added": 2, "pages_removed": 1, "rendered_bytes_delta": 12},
    )
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions")
    assert res.status_code == 200
    body = res.json()["versions"]
    assert [v["number"] for v in body] == [2, 1]
    assert body[0]["is_current"] is True and body[1]["is_current"] is False
    assert body[0]["change"] == {"pages_added": 2, "pages_removed": 1, "rendered_bytes_delta": 12}
    # Version 1's publishing check carries no rendered_bytes_delta, so it is null.
    assert body[1]["change"] == {"pages_added": 5, "pages_removed": 0, "rendered_bytes_delta": None}


async def test_timeline_change_is_null_when_no_publishing_check(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")  # no publishing check
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions")).json()["versions"]
    assert body[0]["change"] is None


async def test_timeline_empty_for_tracked_site_with_no_version(engine):
    await seed_site(engine, host="bare.example")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/bare.example/versions")
    assert res.status_code == 200
    assert res.json() == {"versions": []}


async def test_timeline_404_for_unknown_host(engine):
    async with api_client(engine) as client:
        res = await client.get("/api/sites/nope.example/versions")
    assert res.status_code == 404 and res.json()["reason"] == "not_found"


async def test_timeline_canonicalizes_host(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/Example.com./versions")
    assert res.status_code == 200 and res.json()["versions"][0]["number"] == 1


async def test_timeline_projects_trigger_generator_and_degraded_reason(engine):
    # Without this a swapped or dropped field mapping (trigger vs
    # generator_version, or degraded_reason never projected) passes every other
    # timeline test while the UI degraded marker silently breaks.
    await seed_site(engine, host="example.com")
    await seed_version(
        engine, "example.com", number=1, text="a\n",
        trigger="initial", degraded_reason="partial_crawl",
    )
    async with api_client(engine) as client:
        item = (await client.get("/api/sites/example.com/versions")).json()["versions"][0]
    assert item["trigger"] == "initial"
    assert item["generator_version"] == "g1"  # seed_version sets g1
    assert item["degraded_reason"] == "partial_crawl"


# ===========================================================================
# Version detail
# ===========================================================================

async def test_version_detail_reads_change_summary_without_a_check_join(engine):
    await seed_site(engine, host="example.com")
    await seed_version(
        engine,
        "example.com",
        number=1,
        text="a\n",
        change_summary=FULL_CHANGE_SUMMARY,
    )

    async with api_client(engine) as client:
        detail = (await client.get("/api/sites/example.com/versions/1")).json()

    assert detail["change_summary"] == FULL_CHANGE_SUMMARY


async def test_version_detail_maps_manifest_to_sections(engine):
    manifest = {
        "site_name": "Example Docs",
        "summary": "A summary.",
        "sections": [
            {"name": "Documentation", "entries": [
                {"url": "https://x/a", "name": "A", "note": "note a", "optional": False},
                {"url": "https://x/b", "name": "B", "note": None, "optional": True},
            ]},
        ],
    }
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="# Example Docs\n", manifest=manifest)
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions/1")).json()
    assert body["number"] == 1 and body["is_current"] is True
    assert body["site_name"] == "Example Docs" and body["summary"] == "A summary."
    section = body["sections"][0]
    assert section["name"] == "Documentation"
    assert section["entries"][0] == {"url": "https://x/a", "name": "A", "note": "note a", "optional": False}
    assert section["entries"][1] == {"url": "https://x/b", "name": "B", "note": None, "optional": True}


async def test_version_detail_is_current_false_for_older(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")
    await seed_version(engine, "example.com", number=2, text="b\n")
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions/1")).json()
    assert body["is_current"] is False


async def test_version_detail_404_unknown_number(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/9")
    assert res.status_code == 404 and res.json()["reason"] == "not_found"


async def test_version_detail_404_unknown_host(engine):
    async with api_client(engine) as client:
        res = await client.get("/api/sites/nope.example/versions/1")
    assert res.status_code == 404 and res.json()["reason"] == "not_found"


# ===========================================================================
# Version file
# ===========================================================================

async def test_version_file_serves_exact_bytes_immutably(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=2, text="# v2 body\n")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/2/llms.txt")
    assert res.status_code == 200 and res.text == "# v2 body\n"
    assert res.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert res.headers["etag"] == '"2"'
    assert res.headers["llms-txt-provenance"].startswith("unofficial;")


async def test_version_file_conditional_get(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=2, text="# v2 body\n")
    async with api_client(engine) as client:
        res = await client.get(
            "/api/sites/example.com/versions/2/llms.txt", headers={"If-None-Match": '"2"'}
        )
    assert res.status_code == 304
    assert res.headers["llms-txt-provenance"].startswith("unofficial;")


async def test_version_file_404_unknown_number_is_json(engine):
    await seed_site(engine, host="example.com")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/9/llms.txt")
    assert res.status_code == 404 and res.json()["reason"] == "not_found"


# ===========================================================================
# Version diff
# ===========================================================================

async def test_diff_between_two_versions_shows_the_change(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="line one\nline two\n")
    await seed_version(engine, "example.com", number=2, text="line one\nline two changed\n")
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions/2/diff")).json()
    assert body["number"] == 2 and body["previous_number"] == 1
    assert body["previous_created_at"] is not None
    assert "-line two" in body["diff"] and "+line two changed" in body["diff"]


async def test_diff_of_version_one_is_empty_with_null_predecessor(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="only\n")
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions/1/diff")).json()
    assert body["previous_number"] is None
    assert body["previous_created_at"] is None
    assert body["diff"] == ""


async def test_diff_predecessor_is_highest_below_not_number_minus_one(engine):
    # The predecessor is looked up as the highest number below N, not computed as
    # N - 1, so a history with a gap still diffs against the real prior version.
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")
    await seed_version(engine, "example.com", number=3, text="c\n")
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions/3/diff")).json()
    assert body["previous_number"] == 1


async def test_diff_is_empty_when_bytes_are_identical(engine):
    # Two consecutive versions can share byte-identical text (a generator or
    # pipeline bump, or a provenance improvement, mints a new number without a
    # byte change). The diff is then empty but the predecessor is still set,
    # which the UI must tell apart from the version one case.
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="same\n")
    await seed_version(engine, "example.com", number=2, text="same\n")
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions/2/diff")).json()
    assert body["previous_number"] == 2 - 1
    assert body["diff"] == ""


async def test_diff_carries_version_labels(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")
    await seed_version(engine, "example.com", number=2, text="b\n")
    async with api_client(engine) as client:
        body = (await client.get("/api/sites/example.com/versions/2/diff")).json()
    assert "--- version 1" in body["diff"] and "+++ version 2" in body["diff"]


async def test_diff_is_immutably_cached(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=1, text="a\n")
    await seed_version(engine, "example.com", number=2, text="b\n")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/2/diff")
    assert res.headers["cache-control"] == "public, max-age=31536000, immutable"


async def test_diff_404_unknown_number_and_host(engine):
    await seed_site(engine, host="example.com")
    async with api_client(engine) as client:
        assert (await client.get("/api/sites/example.com/versions/9/diff")).status_code == 404
        assert (await client.get("/api/sites/nope.example/versions/1/diff")).status_code == 404


async def test_pretty_route_serves_current_bytes(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=4, text="# Example\n")
    async with api_client(engine) as client:
        res = await client.get("/example.com/llms.txt")
    assert res.status_code == 200 and res.text == "# Example\n"
    assert res.headers["cache-control"] == "public, max-age=3600"
    assert res.headers["etag"] == '"4"'
    assert res.headers["llms-txt-provenance"].startswith("unofficial;")


async def test_pretty_route_conditional_get(engine):
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=4, text="# Example\n")
    async with api_client(engine) as client:
        res = await client.get("/example.com/llms.txt", headers={"If-None-Match": '"4"'})
    assert res.status_code == 304
    assert res.headers["llms-txt-provenance"].startswith("unofficial;")


async def test_pretty_route_404_is_plain_text_not_json(engine):
    await seed_site(engine, host="bare.example")  # tracked, zero versions
    async with api_client(engine) as client:
        res = await client.get("/bare.example/llms.txt")
    assert res.status_code == 404
    assert res.headers["content-type"].startswith("text/plain")
    assert res.headers["cache-control"] == "no-store"
    assert "bare.example" in res.text


async def test_pretty_route_404_for_untracked_host_is_plain_text(engine):
    async with api_client(engine) as client:
        res = await client.get("/never.example/llms.txt")
    assert res.status_code == 404
    assert res.headers["content-type"].startswith("text/plain")


async def test_api_llms_txt_route_still_wins_over_pretty(engine):
    # The /api current route must not be shadowed by the root pretty route.
    await seed_site(engine, host="example.com")
    await seed_version(engine, "example.com", number=4, text="# Example\n")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/llms.txt")
    assert res.status_code == 200 and res.text == "# Example\n"


async def test_current_file_404_sets_no_store(engine):
    await seed_site(engine, host="bare.example")  # tracked, no version
    async with api_client(engine) as client:
        res = await client.get("/api/sites/bare.example/llms.txt")
    assert res.status_code == 404
    assert res.headers["cache-control"] == "no-store"


async def test_version_file_404_sets_no_store(engine):
    await seed_site(engine, host="example.com")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/9/llms.txt")
    assert res.status_code == 404
    assert res.headers["cache-control"] == "no-store"


async def test_timeline_404_sets_no_store(engine):
    # The list changes without any row changing, so a miss must not be cached
    # either, or a proxy would keep serving it after the site is tracked.
    async with api_client(engine) as client:
        res = await client.get("/api/sites/nope.example/versions")
    assert res.status_code == 404
    assert res.headers["cache-control"] == "no-store"


async def test_version_detail_404_sets_no_store(engine):
    await seed_site(engine, host="example.com")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/9")
    assert res.status_code == 404
    assert res.headers["cache-control"] == "no-store"


async def test_version_diff_404_sets_no_store(engine):
    await seed_site(engine, host="example.com")
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/9/diff")
    assert res.status_code == 404
    assert res.headers["cache-control"] == "no-store"


async def test_versions_non_numeric_number_is_api_error_422(engine):
    # The global request validation handler folds a {number} that isn't an
    # integer into the ApiError shape, so the numbered routes answer 422 with
    # a reason field rather than FastAPI's default validation body.
    async with api_client(engine) as client:
        res = await client.get("/api/sites/example.com/versions/not-a-number")
    assert res.status_code == 422
    assert "reason" in res.json()
