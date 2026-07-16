from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from api.config import Settings


@lru_cache
def get_engine() -> AsyncEngine:
    return create_async_engine(Settings().sqlalchemy_database_url)
