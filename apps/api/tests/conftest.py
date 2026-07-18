import asyncio
import os

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from support import (
    FIXTURES,
    PSYCOPG_TEST_DB_URL,
    TEST_DB_URL,
    reset_to_bare_schema,
)

os.environ.setdefault("DATABASE_URL", TEST_DB_URL)


@pytest.fixture
def fixture_html():
    def load(name: str) -> str:
        return (FIXTURES / name).read_text()

    return load


@pytest.fixture
async def engine(monkeypatch):
    # Async closeout suites share one bare-schema engine. A test module that
    # needs a different shape (a sync engine, say) defines its own `engine`
    # fixture, which shadows this one.
    from api.migrate import main

    reset_to_bare_schema()
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    # migrate spins its own event loop for the queue schema, so it runs off this
    # test's loop in a worker thread.
    await asyncio.to_thread(main)
    eng = create_async_engine(PSYCOPG_TEST_DB_URL)
    yield eng
    await eng.dispose()


@pytest.fixture(autouse=True)
async def reset_engine_cache():
    # The test transport never runs lifespan events, so nothing disposes
    # the cached engine. Dispose before dropping the cache reference or
    # pooled connections leak between tests.
    yield
    from api import db

    if db.get_engine.cache_info().currsize:
        await db.get_engine().dispose()
    db.get_engine.cache_clear()
