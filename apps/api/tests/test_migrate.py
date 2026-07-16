import psycopg
from support import TEST_DB_URL, ensure_test_db

from api.migrate import main, queue_schema_missing


def test_migrate_is_rerunnable(monkeypatch):
    ensure_test_db()
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    main()
    assert not queue_schema_missing(TEST_DB_URL)
    main()
    with psycopg.connect(TEST_DB_URL) as conn:
        row = conn.execute("select to_regclass('public.procrastinate_jobs')").fetchone()
    assert row[0] is not None
