import pathlib

import psycopg
import pytest

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

TEST_DB_URL = "postgresql://poc:poc@localhost:5434/poc_test"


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
