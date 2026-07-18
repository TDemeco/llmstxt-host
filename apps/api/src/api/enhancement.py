"""Composition of the describe tier: cache, batching, and fallback.

This is where the pure describe module, the durable cache, and the model runner
meet. It decides the final description and its source for every page that ships,
reusing cached model text, running the misses in bounded batches, caching each
success the moment it validates, and falling back to the extracted description
whenever the model is unavailable. It owns no wire and no budget logic. The
runner does. It stays here so the later synthesis path can share it unchanged.
"""
from dataclasses import dataclass
from typing import Iterator, Literal, Protocol, Sequence

from sqlalchemy.ext.asyncio import AsyncEngine

from api.config import Settings
from api.description_cache import (
    DescriptionCacheEntry,
    DescriptionCacheKey,
    read_description_cache,
    write_description_batch,
)
from api.llm_runner import ModelOperation, ModelResult, ModelSuccess
from llmstxt_core.classify import ClassifyResult
from llmstxt_core.describe import (
    DescribeInput,
    ParsedDescriptions,
    build_describe_request,
    collapse_whitespace,
    parse_descriptions,
    select_describe_inputs,
)
from llmstxt_core.discover import CrawlResult
from llmstxt_core.pipeline import PIPELINE_VERSION

Source = Literal["extracted", "llm"]


class DescribeRunner(Protocol):
    async def run(
        self, *, site_id: int, job_id: int, operation: ModelOperation[ParsedDescriptions]
    ) -> ModelResult[ParsedDescriptions]: ...


@dataclass(frozen=True)
class DescriptionPass:
    descriptions: dict[str, str]
    sources: dict[str, Source]
    needed_count: int
    cache_hits: int
    generated_count: int
    fallback_urls: frozenset[str]
    reasons: tuple[Literal["budget_hit", "llm_failed"], ...]


def _batches(items: Sequence[DescribeInput], size: int) -> Iterator[list[DescribeInput]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def _operation(
    settings: Settings, batch: Sequence[DescribeInput], batch_urls: Sequence[str], max_items: int
) -> ModelOperation[ParsedDescriptions]:
    request = build_describe_request(
        batch,
        model=settings.llm_describe_model,
        max_items=max_items,
        reasoning_effort=settings.llm_describe_reasoning_effort,
    )
    return ModelOperation(
        tier="describe",
        purpose="page_descriptions",
        request=request,
        parse=lambda text: parse_descriptions(text, batch_urls),
        max_output_tokens=settings.llm_describe_output_tokens,
        input_cost_micros_per_million=settings.llm_describe_input_micros_per_million,
        output_cost_micros_per_million=settings.llm_describe_output_micros_per_million,
    )


async def describe_pages(
    *,
    engine: AsyncEngine,
    runner: DescribeRunner,
    settings: Settings,
    crawl_result: CrawlResult,
    classify_result: ClassifyResult,
    site_id: int,
    job_id: int,
    batch_size: int,
) -> DescriptionPass:
    """Resolve a final description for every surviving page.

    Pages whose extracted description already passed the quality gate keep it.
    The rest are looked up in the cache, and the misses run through the model in
    stable batches. A budget stop or a provider wide failure falls back the
    current and all remaining batches. An isolated bad batch falls back only
    itself and the run continues.
    """
    model = settings.llm_describe_model
    decisions = classify_result.decisions
    survivors = [
        page for page in crawl_result.pages if decisions[page.url].disposition in ("keep", "optional")
    ]

    inputs = select_describe_inputs(
        crawl_result, classify_result, text_chars=settings.llm_describe_text_chars
    )
    keys = {
        item.url: DescriptionCacheKey(item.url, item.generation_input_hash, PIPELINE_VERSION, model)
        for item in inputs
    }
    input_urls = set(keys)

    descriptions: dict[str, str] = {}
    sources: dict[str, Source] = {}
    fallback_urls: set[str] = set()
    reasons: list[Literal["budget_hit", "llm_failed"]] = []
    cache_hits = 0
    generated_count = 0

    # A page that never needed the model reports its own extracted description.
    for page in survivors:
        if page.url not in input_urls:
            descriptions[page.url] = collapse_whitespace(page.extract.meta_description)
            sources[page.url] = "extracted"

    def fall_back(item: DescribeInput) -> None:
        descriptions[item.url] = item.meta_description
        sources[item.url] = "extracted"
        fallback_urls.add(item.url)

    cached = await read_description_cache(engine, list(keys.values())) if inputs else {}
    misses: list[DescribeInput] = []
    for item in inputs:
        stored = cached.get(keys[item.url])
        if stored is not None:
            descriptions[item.url] = stored
            sources[item.url] = "llm"
            cache_hits += 1
        else:
            misses.append(item)

    stop = False
    for batch in _batches(misses, batch_size):
        if stop:
            for item in batch:
                fall_back(item)
            continue
        batch_urls = [item.url for item in batch]
        result = await runner.run(
            site_id=site_id,
            job_id=job_id,
            operation=_operation(settings, batch, batch_urls, batch_size),
        )
        if isinstance(result, ModelSuccess):
            valid = result.value.valid
            entries = [DescriptionCacheEntry(keys[url], text) for url, text in valid.items()]
            # The cache write returns the winning row for every key, so a losing
            # racer adopts the winner instead of publishing its own parse. The
            # shipped file and the cache then agree, and a later cache hit reads
            # back the same text.
            winners = await write_description_batch(engine, entries) if entries else {}
            generated_count += len(valid)
            # A batch that came back with fewer descriptions than it asked for
            # leaves some pages on the extracted fallback. Record why, once, so
            # persistence can explain the partial result.
            if len(valid) < len(batch) and "llm_failed" not in reasons:
                reasons.append("llm_failed")
            for item in batch:
                if item.url in valid:
                    descriptions[item.url] = winners[keys[item.url]]
                    sources[item.url] = "llm"
                else:
                    fall_back(item)
            continue
        if result.reason not in reasons:
            reasons.append(result.reason)
        # A budget stop or a provider wide failure ends model work for this run.
        # An isolated failure only loses its own batch.
        if result.reason == "budget_hit" or result.halt_job:
            stop = True
        for item in batch:
            fall_back(item)

    return DescriptionPass(
        descriptions=descriptions,
        sources=sources,
        needed_count=len(inputs),
        cache_hits=cache_hits,
        generated_count=generated_count,
        fallback_urls=frozenset(fallback_urls),
        reasons=tuple(reasons),
    )
