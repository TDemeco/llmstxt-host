"""The durable description checkpoint.

A model description is expensive, so once one is validated it is written here
immediately, in its own short transaction, even if the generation that produced
it later fails. The key is the page URL plus the inputs that shaped the
description, so a page that has not changed reuses its paid description on the
next run and a page that changed misses and pays once. Writes are idempotent:
two overlapping job replays may both insert, but only one row wins and both read
it back.
"""
from dataclasses import dataclass
from typing import Sequence

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api.orm import DescriptionCache


@dataclass(frozen=True)
class DescriptionCacheKey:
    url: str
    generation_input_hash: str
    pipeline_version: str
    model: str


@dataclass(frozen=True)
class DescriptionCacheEntry:
    key: DescriptionCacheKey
    description: str


_KEY_COLUMNS = (
    DescriptionCache.url,
    DescriptionCache.generation_input_hash,
    DescriptionCache.pipeline_version,
    DescriptionCache.model,
)


def _tuple(key: DescriptionCacheKey) -> tuple[str, str, str, str]:
    return (key.url, key.generation_input_hash, key.pipeline_version, key.model)


async def read_description_cache(
    engine: AsyncEngine, keys: Sequence[DescriptionCacheKey]
) -> dict[DescriptionCacheKey, str]:
    if not keys:
        return {}
    async with AsyncSession(engine) as session:
        rows = (
            await session.execute(
                select(DescriptionCache).where(tuple_(*_KEY_COLUMNS).in_([_tuple(k) for k in keys]))
            )
        ).scalars()
        return {
            DescriptionCacheKey(row.url, row.generation_input_hash, row.pipeline_version, row.model): row.description
            for row in rows
        }


async def write_description_batch(
    engine: AsyncEngine, entries: Sequence[DescriptionCacheEntry]
) -> dict[DescriptionCacheKey, str]:
    """Insert each entry, skipping any key that already exists, then return the
    stored description for every requested key. The returned value is always the
    winning row, so a losing concurrent writer still learns the truth."""
    if not entries:
        return {}
    values = [
        {
            "url": entry.key.url,
            "generation_input_hash": entry.key.generation_input_hash,
            "pipeline_version": entry.key.pipeline_version,
            "model": entry.key.model,
            "description": entry.description,
        }
        for entry in entries
    ]
    async with AsyncSession(engine) as session:
        async with session.begin():
            await session.execute(
                insert(DescriptionCache)
                .values(values)
                .on_conflict_do_nothing(index_elements=list(_KEY_COLUMNS))
            )
    return await read_description_cache(engine, [entry.key for entry in entries])
