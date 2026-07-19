"""Composition of the describe and synthesize tiers into a render candidate.

This is where the pure describe and synthesize modules, the durable cache, and
the model runner meet. It decides the final description and its source for every
page that ships, reusing cached model text, running the misses in bounded
batches, caching each success the moment it validates, and falling back to the
extracted description whenever the model is unavailable. It then runs one
synthesis over those descriptions and renders a validated enhanced artifact,
reporting `candidate=None` when no valid synthesis exists. It owns no wire and no
budget logic. The runner does.
"""
from dataclasses import dataclass
from typing import Any, Iterator, Literal, Protocol, Sequence, TypeVar

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from api.config import Settings
from api.description_cache import (
    DescriptionCacheEntry,
    DescriptionCacheKey,
    read_description_cache,
    write_description_batch,
)
from api.llm_runner import ModelOperation, ModelResult, ModelSuccess, estimate_reservation
from llmstxt_core.classify import ClassifyResult
from llmstxt_core.describe import (
    DESCRIPTION_MAX_CHARS,
    DescribeInput,
    ParsedDescriptions,
    build_describe_request,
    parse_descriptions,
    select_describe_inputs,
    sentence_note,
)
from llmstxt_core.discover import CrawlResult
from llmstxt_core.models import RenderManifest
from llmstxt_core.pipeline import (
    PIPELINE_VERSION,
    build_synthesized_manifest,
    render_validated,
)
from llmstxt_core.synthesize import (
    SynthesisInput,
    SynthesisResponse,
    build_synthesis_request,
    parse_synthesis,
)

Source = Literal["extracted", "llm"]
EnhancementState = Literal["none", "partial", "full"]
DegradedReason = Literal["partial_crawl", "budget_hit", "llm_failed", "truncated_content"]

_RunnerT = TypeVar("_RunnerT", bound=BaseModel)


class ModelRunner(Protocol):
    async def run(
        self,
        *,
        site_id: int,
        job_id: int,
        operation: ModelOperation[_RunnerT],
        reserve_tokens: int = 0,
        reserve_micros: int = 0,
    ) -> ModelResult[_RunnerT]: ...


@dataclass(frozen=True)
class DescriptionPass:
    descriptions: dict[str, str]
    sources: dict[str, Source]
    needed_urls: frozenset[str]
    cache_hits: int
    generated_count: int
    fallback_urls: frozenset[str]
    reasons: tuple[Literal["budget_hit", "llm_failed"], ...]
    # True only when a provider wide failure halted the run, never on a plain
    # budget stop. Synthesis may still run past a budget stop because the reserve
    # kept room for it, but past a provider halt the call would only fail again.
    provider_halted: bool


@dataclass(frozen=True)
class RenderCandidate:
    text: str
    manifest: RenderManifest
    enhancement_state: EnhancementState
    enhancement_detail: dict[str, Any]
    degraded_reason: DegradedReason | None
    descriptions: dict[str, str]
    description_sources: dict[str, Source]


@dataclass(frozen=True)
class EnhancementResult:
    candidate: RenderCandidate | None
    describe: DescriptionPass
    reasons: tuple[DegradedReason, ...]
    synthesize_attempted: bool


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
    runner: ModelRunner,
    settings: Settings,
    crawl_result: CrawlResult,
    classify_result: ClassifyResult,
    site_id: int,
    job_id: int,
    batch_size: int,
    reserve_tokens: int = 0,
    reserve_micros: int = 0,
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
    # An oversized meta always routes to the model, so a survivor that was not
    # routed is already under the cap and sentence_note returns it whole.
    for page in survivors:
        if page.url not in input_urls:
            descriptions[page.url] = sentence_note(page.extract.meta_description, DESCRIPTION_MAX_CHARS)
            sources[page.url] = "extracted"

    def fall_back(item: DescribeInput) -> None:
        descriptions[item.url] = sentence_note(item.meta_description, DESCRIPTION_MAX_CHARS)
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
    provider_halted = False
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
            reserve_tokens=reserve_tokens,
            reserve_micros=reserve_micros,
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
        # An isolated failure only loses its own batch. Only a provider halt
        # blocks the later synthesis call, so track that cause on its own: a
        # budget stop returns halt_job too, so read the reason to tell them apart.
        if result.reason == "budget_hit" or result.halt_job:
            stop = True
        if result.halt_job and result.reason == "llm_failed":
            provider_halted = True
        for item in batch:
            fall_back(item)

    return DescriptionPass(
        descriptions=descriptions,
        sources=sources,
        needed_urls=frozenset(input_urls),
        cache_hits=cache_hits,
        generated_count=generated_count,
        fallback_urls=frozenset(fallback_urls),
        reasons=tuple(reasons),
        provider_halted=provider_halted,
    )


def enhancement_state(
    *, needed: set[str], fallback: set[str], synthesis_valid: bool
) -> EnhancementState:
    """Derive the published artifact's enhancement state from the three rules.

    No valid synthesis is `none`. With valid synthesis, a run is `partial` when
    a page that needed describe still ships an extracted fallback, and `full`
    otherwise. A page that already passed the deterministic gate never needed
    describe, so keeping its extracted text does not make the artifact partial.
    """
    if not synthesis_valid:
        return "none"
    if needed & fallback:
        return "partial"
    return "full"


# Degradation reasons in publication precedence, worst first. A partial crawl
# outranks the model reasons because missing pages lose more than a degraded or
# missing description does. The synthesis path never surfaces partial_crawl (it
# skips model work entirely), but the builder canonicalizes over the full set so
# an integration that hands it in still lands it in the right slot.
_REASON_ORDER: tuple[DegradedReason, ...] = (
    "partial_crawl",
    "budget_hit",
    "llm_failed",
    "truncated_content",
)


def _ordered_reasons(found: set[DegradedReason]) -> tuple[DegradedReason, ...]:
    return tuple(reason for reason in _REASON_ORDER if reason in found)


def unattempted_enhancement_detail(reason: str) -> dict[str, Any]:
    """The enhancement detail for a run that never dispatched a model call.

    A partial crawl short circuits enhancement, so its version records a single
    reason, no provider, and zero counts. Same shape as the attempted path so a
    reader never has to branch on whether the model ran.
    """
    return {
        "reasons": [reason],
        "provider": None,
        "describe": {
            "model": None,
            "attempted": False,
            "needed": 0,
            "cache_hits": 0,
            "generated": 0,
            "fallback": 0,
        },
        "synthesize": {
            "model": None,
            "attempted": False,
            "succeeded": False,
            "pruned": 0,
            "pruned_urls": [],
        },
    }


def _synthesize_operation(
    settings: Settings,
    crawl_result: CrawlResult,
    classify_result: ClassifyResult,
    descriptions: dict[str, str],
) -> ModelOperation[SynthesisResponse]:
    decisions = classify_result.decisions
    survivors = [
        page for page in crawl_result.pages if decisions[page.url].disposition in ("keep", "optional")
    ]
    eligible = [page.url for page in survivors]
    inputs = [
        SynthesisInput(
            url=page.url,
            title=page.extract.title,
            description=descriptions[page.url],
            bucket=decisions[page.url].bucket,
            score=decisions[page.url].score,
        )
        for page in survivors
    ]
    request = build_synthesis_request(
        crawl_result.root_url,
        inputs,
        model=settings.llm_synthesize_model,
        reasoning_effort=settings.llm_synthesize_reasoning_effort,
    )
    return ModelOperation(
        tier="synthesize",
        purpose="site_synthesis",
        request=request,
        parse=lambda text: parse_synthesis(text, eligible),
        max_output_tokens=settings.llm_synthesize_output_tokens,
        input_cost_micros_per_million=settings.llm_synthesize_input_micros_per_million,
        output_cost_micros_per_million=settings.llm_synthesize_output_micros_per_million,
    )


def build_enhancement_detail(
    *,
    settings: Settings,
    reasons: Sequence[DegradedReason],
    describe: DescriptionPass,
    describe_attempted: bool,
    synthesize_attempted: bool,
    synthesize_succeeded: bool,
    pruned_urls: Sequence[str] = (),
) -> dict[str, Any]:
    """Assemble the enhancement detail that persistence stores on the version.

    One shape covers every outcome so a failed publish and a successful one never
    drift. A tier that never ran reports its model as `None` and its counts as
    zero, and the provider is `None` only when neither tier was attempted. The
    reasons are canonicalized here so an integration that hands them in raw still
    stores them in publication precedence with no repeats. `pruned_urls` records
    the eligible pages the model left out of the outline, empty on every path
    that did not run a successful synthesis.
    """
    return {
        "reasons": list(_ordered_reasons(set(reasons))),
        "provider": settings.llm_provider_name
        if describe_attempted or synthesize_attempted
        else None,
        "describe": {
            "model": settings.llm_describe_model if describe_attempted else None,
            "attempted": describe_attempted,
            "needed": len(describe.needed_urls),
            "cache_hits": describe.cache_hits,
            "generated": describe.generated_count,
            "fallback": len(describe.fallback_urls),
        },
        "synthesize": {
            "model": settings.llm_synthesize_model if synthesize_attempted else None,
            "attempted": synthesize_attempted,
            "succeeded": synthesize_succeeded,
            "pruned": len(pruned_urls),
            "pruned_urls": list(pruned_urls),
        },
    }


async def enhance(
    *,
    engine: AsyncEngine,
    runner: ModelRunner,
    settings: Settings,
    crawl_result: CrawlResult,
    classify_result: ClassifyResult,
    site_id: int,
    job_id: int,
) -> EnhancementResult:
    """Run describe, then one synthesis, into an enhanced render candidate.

    Returns `candidate=None` when there is no valid synthesis, leaving the caller
    to publish deterministic fallback. Successful describe batches are already
    cached by `describe_pages`, so a synthesis miss never wastes that spend.
    """
    decisions = classify_result.decisions
    eligible = [
        page.url
        for page in crawl_result.pages
        if decisions[page.url].disposition in ("keep", "optional")
    ]
    # Reserve budget for the single synthesis call before describe starts
    # spending it. The probe fills every description to the ship cap
    # (DESCRIPTION_MAX_CHARS characters of "x"), so counted in characters the
    # reserve is never below what the real, shorter descriptions will need.
    # Counted in bytes it can still fall short, because a real description can
    # serialize to more bytes than its character count in two ways: a multibyte
    # script (CJK, emoji), or plain ASCII carrying many quotes, backslashes, or
    # control characters that the JSON encoder escapes. Either way, a site under
    # budget pressure can have synthesis refused and fall back to the
    # deterministic file like any other refusal. That residual is bounded, the
    # same shape as the shared daily budget residual the runner already
    # documents.
    placeholder = {url: "x" * DESCRIPTION_MAX_CHARS for url in eligible}
    synth_probe = _synthesize_operation(settings, crawl_result, classify_result, placeholder)
    reserve_tokens, reserve_micros = estimate_reservation(synth_probe)

    describe = await describe_pages(
        engine=engine,
        runner=runner,
        settings=settings,
        crawl_result=crawl_result,
        classify_result=classify_result,
        site_id=site_id,
        job_id=job_id,
        batch_size=settings.llm_describe_batch_size,
        reserve_tokens=reserve_tokens,
        reserve_micros=reserve_micros,
    )
    found: set[DegradedReason] = set()
    found.update(describe.reasons)
    if crawl_result.truncated_pages:
        found.add("truncated_content")

    describe_attempted = bool(describe.needed_urls)
    # The reserve justifies running synthesis past a budget stop, but past a
    # provider halt the call would only fail again, and an empty eligible set has
    # nothing to section, so skip in both those cases.
    synthesize_attempted = bool(eligible) and not describe.provider_halted
    synthesis: SynthesisResponse | None = None
    if synthesize_attempted:
        result = await runner.run(
            site_id=site_id,
            job_id=job_id,
            operation=_synthesize_operation(
                settings, crawl_result, classify_result, describe.descriptions
            ),
        )
        if isinstance(result, ModelSuccess):
            synthesis = result.value
        else:
            found.add(result.reason)

    reasons = _ordered_reasons(found)
    if synthesis is None:
        return EnhancementResult(
            candidate=None,
            describe=describe,
            reasons=reasons,
            synthesize_attempted=synthesize_attempted,
        )

    manifest = build_synthesized_manifest(
        crawl_result, classify_result, describe.descriptions, synthesis
    )
    # A structurally valid synthesis that still renders a bad file is our bug, so
    # this raises rather than quietly dropping to deterministic output.
    text = render_validated(manifest)
    # The eligible pages the model left out of every section. Recorded so a run
    # can be reviewed for excessive pruning without running the model again.
    placed = {url for section in synthesis.sections for url in section.urls}
    pruned_urls = sorted(set(eligible) - placed)
    state = enhancement_state(
        needed=set(describe.needed_urls),
        fallback=set(describe.fallback_urls),
        synthesis_valid=True,
    )
    detail = build_enhancement_detail(
        settings=settings,
        reasons=reasons,
        describe=describe,
        describe_attempted=describe_attempted,
        synthesize_attempted=synthesize_attempted,
        synthesize_succeeded=True,
        pruned_urls=pruned_urls,
    )
    candidate = RenderCandidate(
        text=text,
        manifest=manifest,
        enhancement_state=state,
        enhancement_detail=detail,
        degraded_reason=reasons[0] if reasons else None,
        descriptions=describe.descriptions,
        description_sources=describe.sources,
    )
    return EnhancementResult(
        candidate=candidate,
        describe=describe,
        reasons=reasons,
        synthesize_attempted=synthesize_attempted,
    )
