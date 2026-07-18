import base64
import os
import pathlib
from datetime import timedelta

import httpx
import psycopg
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.orm import Page, Site, Version, utcnow
from llmstxt_core.fetch import CrawlLimits, Fetcher

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

# The page cap every corpus fixture is captured and replayed with. One value,
# shared with tools/capture_corpus.py, or a capture and its replay would
# disagree on which pages the recording holds.
CORPUS_PAGE_CAP = 25


def host_only(host_header: str) -> str:
    # Drop a trailing :port. An IPv6 literal wraps its colons in brackets, so
    # cutting at the first colon would corrupt it.
    if host_header.startswith("["):
        return host_header[: host_header.index("]") + 1]
    return host_header.split(":")[0]


def replay_response(record: dict) -> httpx.Response:
    # The fetcher streams bodies with aiter_raw, which refuses a materialized
    # body, so every response goes out as a fresh single chunk stream.
    if "body_b64" in record:
        body = base64.b64decode(record["body_b64"])
    else:
        body = record["body"].encode("utf-8")

    async def chunks():
        yield body

    return httpx.Response(record["status"], headers=record["headers"], content=chunks())


class CorpusReplay:
    """Strict playback of a recorded crawl, keyed on the Host header plus the
    path because wire requests carry IP literals in the URL. A request the
    recording never saw raises, and so does fetching a URL more times than it
    was recorded, so a request order regression cannot hide behind a synthetic
    404 or a repeated last response."""

    def __init__(self, records: list[dict]) -> None:
        self._queues: dict[str, list[dict]] = {}
        for record in records:
            self._queues.setdefault(record["host"] + record["path"], []).append(record)
        self._served: dict[str, int] = {}

    def _handler(self, request: httpx.Request) -> httpx.Response:
        key = host_only(request.headers["host"]) + request.url.raw_path.decode()
        queue = self._queues.get(key)
        if queue is None:
            raise AssertionError(f"request not in the recording: {key}")
        index = self._served.get(key, 0)
        if index >= len(queue):
            raise AssertionError(f"{key} fetched more times than the {len(queue)} recorded")
        self._served[key] = index + 1
        return replay_response(queue[index])

    def fetcher(self, limits: CrawlLimits) -> Fetcher:
        async def resolver(host: str, port: int) -> list[str]:
            return ["203.0.113.1"]

        return Fetcher(
            limits, resolver=resolver, address_policy=lambda ip: True, transport=httpx.MockTransport(self._handler)
        )

    def assert_consumed(self) -> None:
        leftover = [key for key, queue in self._queues.items() if self._served.get(key, 0) < len(queue)]
        assert not leftover, f"recorded exchanges never replayed: {leftover}"

TEST_DB_URL = os.environ.get(
    "API_TEST_DATABASE_URL", "postgresql://llmstxt:llmstxt@localhost:5434/llmstxt_test"
)
ADMIN_DB_URL = os.environ.get(
    "API_ADMIN_DATABASE_URL", "postgresql://llmstxt:llmstxt@localhost:5434/llmstxt"
)
# SQLAlchemy needs the psycopg driver named in the URL, the raw libpq form the
# rest of the tooling passes around does not.
PSYCOPG_TEST_DB_URL = TEST_DB_URL.replace("postgresql://", "postgresql+psycopg://", 1)


def ensure_test_db() -> None:
    name = TEST_DB_URL.rsplit("/", 1)[1]
    with psycopg.connect(ADMIN_DB_URL, autocommit=True) as conn:
        try:
            conn.execute(f'CREATE DATABASE "{name}"')
        except psycopg.errors.DuplicateDatabase:
            pass


def reset_to_bare_schema() -> None:
    # Start every migration test from an empty schema, so the run proves the
    # migration builds every table from nothing rather than leaning on a table
    # a previous test left behind.
    ensure_test_db()
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        conn.execute("drop schema public cascade")
        conn.execute("create schema public")


async def backdate(engine, site_id):
    # Simulate a due site: a run only closes out when next_check_at has passed,
    # so pull it into the past between two closeouts.
    async with AsyncSession(engine) as session:
        async with session.begin():
            site = await session.get(Site, site_id)
            site.next_check_at = utcnow() - timedelta(days=2)


async def versions(engine, site_id):
    async with AsyncSession(engine) as session:
        return list(
            (
                await session.execute(
                    select(Version).where(Version.site_id == site_id).order_by(Version.number)
                )
            ).scalars()
        )


async def pages(engine, site_id):
    async with AsyncSession(engine) as session:
        return list(
            (
                await session.execute(
                    select(Page).where(Page.site_id == site_id).order_by(Page.url)
                )
            ).scalars()
        )
