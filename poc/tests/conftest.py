import os
import pathlib

import psycopg
import pytest

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

TEST_DB_URL = "postgresql://poc:poc@localhost:5434/poc_test"

# Modules that build the job app read DATABASE_URL when imported. Point the
# suite default at the test database so collection works without an exported
# environment, and any test that does open the connector lands on poc_test
# rather than the dev database.
os.environ.setdefault("DATABASE_URL", TEST_DB_URL)


def ensure_test_db() -> None:
    """Idempotent: creates poc_test if missing, does nothing if it already exists."""
    with psycopg.connect(
        "postgresql://poc:poc@localhost:5434/poc", autocommit=True
    ) as conn:
        try:
            conn.execute("CREATE DATABASE poc_test")
        except psycopg.errors.DuplicateDatabase:
            pass


@pytest.fixture
def fixture_html():
    def load(name: str) -> str:
        return (FIXTURES / name).read_text()
    return load
