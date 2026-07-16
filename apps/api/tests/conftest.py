import os

import pytest

from support import FIXTURES, TEST_DB_URL

os.environ.setdefault("DATABASE_URL", TEST_DB_URL)


@pytest.fixture
def fixture_html():
    def load(name: str) -> str:
        return (FIXTURES / name).read_text()

    return load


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
