import asyncio

from api.description_cache import (
    DescriptionCacheEntry,
    DescriptionCacheKey,
    read_description_cache,
    write_description_batch,
)
from api.orm import DescriptionCache
from llmstxt_core.pipeline import PIPELINE_VERSION
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

KEY = DescriptionCacheKey("https://c.test/a", "d" * 64, PIPELINE_VERSION, "model-x")


def entry(description="A useful model description for this page with real detail.", key=KEY):
    return DescriptionCacheEntry(key=key, description=description)


async def test_read_returns_empty_for_unknown_keys(engine):
    assert await read_description_cache(engine, [KEY]) == {}


async def test_empty_inputs_touch_nothing(engine):
    assert await write_description_batch(engine, []) == {}
    assert await read_description_cache(engine, []) == {}


async def test_write_then_read_roundtrips(engine):
    written = await write_description_batch(
        engine, [entry(description="Stored description number one for this page here.")]
    )
    assert written == {KEY: "Stored description number one for this page here."}
    assert await read_description_cache(engine, [KEY]) == written


async def test_conflicting_write_keeps_the_first(engine):
    await write_description_batch(engine, [entry(description="First writer wins this key for good.")])
    second = await write_description_batch(
        engine, [entry(description="Second writer must not overwrite the key.")]
    )
    assert second[KEY] == "First writer wins this key for good."
    rows = await _all_rows(engine)
    assert len(rows) == 1


async def test_batch_write_and_read_multiple_keys(engine):
    other = DescriptionCacheKey("https://c.test/b", "e" * 64, PIPELINE_VERSION, "model-x")
    written = await write_description_batch(
        engine,
        [
            entry(),
            DescriptionCacheEntry(other, "Another page description with enough characters to keep."),
        ],
    )
    assert set(written) == {KEY, other}
    assert await read_description_cache(engine, [KEY, other]) == written


async def test_concurrent_cache_writes_return_one_winner(engine):
    first, second = await asyncio.gather(
        write_description_batch(engine, [entry(description="First valid description for this page here.")]),
        write_description_batch(engine, [entry(description="Second valid description for this page here.")]),
    )
    assert first.keys() == {KEY}
    assert first.keys() == second.keys()
    stored = await read_description_cache(engine, [KEY])
    assert stored[KEY] in {
        "First valid description for this page here.",
        "Second valid description for this page here.",
    }
    rows = await _all_rows(engine)
    assert len(rows) == 1


async def _all_rows(engine):
    async with AsyncSession(engine) as session:
        return list((await session.execute(select(DescriptionCache))).scalars())
