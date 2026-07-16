import os
import pathlib

import psycopg

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

TEST_DB_URL = os.environ.get(
    "POC_TEST_DATABASE_URL", "postgresql://poc:poc@localhost:5434/poc_test"
)
ADMIN_DB_URL = os.environ.get(
    "POC_DATABASE_URL", "postgresql://poc:poc@localhost:5434/poc"
)


def ensure_test_db() -> None:
    name = TEST_DB_URL.rsplit("/", 1)[1]
    with psycopg.connect(ADMIN_DB_URL, autocommit=True) as conn:
        try:
            conn.execute(f'CREATE DATABASE "{name}"')
        except psycopg.errors.DuplicateDatabase:
            pass
