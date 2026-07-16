import asyncio
import pathlib

import procrastinate
import psycopg
from alembic import command
from alembic.config import Config

from api.config import Settings

API_DIR = pathlib.Path(__file__).parents[2]


def queue_schema_missing(conninfo: str) -> bool:
    with psycopg.connect(conninfo) as conn:
        row = conn.execute("select to_regclass('public.procrastinate_jobs')").fetchone()
        # A scalar select always returns exactly one row.
        assert row is not None
        return row[0] is None


async def _apply_queue_schema(conninfo: str) -> None:
    # Build a fresh app instead of reusing tasks.app: that one's connector
    # captured the database URL at import time, which could be a different
    # database than the one being migrated here.
    migration_app = procrastinate.App(
        connector=procrastinate.PsycopgConnector(conninfo=conninfo)
    )
    async with migration_app.open_async():
        await migration_app.schema_manager.apply_schema_async()


def main() -> None:
    settings = Settings()
    # The queue library's schema command only works on an empty database,
    # so it runs once. Version upgrades ship their own migration scripts.
    if queue_schema_missing(settings.database_url):
        asyncio.run(_apply_queue_schema(settings.database_url))
    command.upgrade(Config(str(API_DIR / "alembic.ini")), "head")
