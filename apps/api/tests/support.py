import os
import pathlib

import psycopg

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

TEST_DB_URL = os.environ.get(
    "API_TEST_DATABASE_URL", "postgresql://llmstxt:llmstxt@localhost:5434/llmstxt_test"
)
ADMIN_DB_URL = os.environ.get(
    "API_ADMIN_DATABASE_URL", "postgresql://llmstxt:llmstxt@localhost:5434/llmstxt"
)


def ensure_test_db() -> None:
    name = TEST_DB_URL.rsplit("/", 1)[1]
    with psycopg.connect(ADMIN_DB_URL, autocommit=True) as conn:
        try:
            conn.execute(f'CREATE DATABASE "{name}"')
        except psycopg.errors.DuplicateDatabase:
            pass
