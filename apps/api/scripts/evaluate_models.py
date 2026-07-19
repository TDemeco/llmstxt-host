"""Bounded model selection harness for the describe and synthesize tiers.

Two passes. The measurement pass runs each candidate over a fixed recorded
corpus through the production client, runner, schemas, and cost accounting, then
writes machine metrics, a blind score template the owner fills in by hand, and a
complete artifact of every measured output. The scoring pass reads that artifact
plus the filled template and reports which candidate pairs clear every launch
gate. It never dispatches a call and never picks a default on its own.

Secrets never touch disk or this file. Each candidate reads its endpoint, key,
and per million rates from environment variables named after the model, so one
run can compare candidates that live on different providers.

    # measure
    uv run --project apps/api python apps/api/scripts/evaluate_models.py \
        --describe-model MiniMax-M3:prompt_json --describe-model glm-5.2:prompt_json \
        --synthesize-model MiniMax-M3:prompt_json --synthesize-model glm-5.2:prompt_json \
        --max-spend-micros 1000000 --output /tmp/llmstxt-model-eval.json

    # score, after filling the blind template
    uv run --project apps/api python apps/api/scripts/evaluate_models.py \
        --scores /tmp/llmstxt-model-eval.scores.json \
        --artifact /tmp/llmstxt-model-eval.artifact.json \
        --output /tmp/llmstxt-model-eval.final.json

For a model spec MODEL[:MODE], the environment supplies EVAL_<SLUG>_BASE_URL,
EVAL_<SLUG>_API_KEY, EVAL_<SLUG>_INPUT_MICROS, and EVAL_<SLUG>_OUTPUT_MICROS,
where SLUG is the model id uppercased with every run of non alphanumeric
characters folded to a single underscore.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api.config import Settings
from api.enhancement import describe_pages
from api.llm_runner import LLMRunner, ModelOperation, ModelResult, ModelSuccess, _rate_cost
from api.orm import DescriptionCache, LlmCall, Site
from llmstxt_core.classify import ClassifyResult, PageDecision
from llmstxt_core.describe import collapse_whitespace
from llmstxt_core.discover import CrawledPage, CrawlResult
from llmstxt_core.extract import PageExtract
from llmstxt_core.llm import LLMClient, ResponseMode
from llmstxt_core.pipeline import RenderInvalid, build_manifest, build_synthesized_manifest, render, render_validated
from llmstxt_core.synthesize import SynthesisInput, build_synthesis_request, parse_synthesis

# The launch gate ceilings from the design. Cost is a whole generation total
# across both tiers. Latency is the median latency of one model tier, measured
# on the live VPS.
GATE_MAX_COST = Decimal("0.20")
GATE_MAX_MEDIAN_LATENCY_MS = 30_000

# The canonical 100 page generation the cost gate projects against: describe
# batches plus one synthesize call, in (input, output) tokens.
DESCRIBE_CANONICAL_TOKENS = (45_000, 10_000)
SYNTHESIZE_CANONICAL_TOKENS = (8_000, 2_000)

# A fixed default so the blind label assignment is identical across the artifact
# run and the later scored run, which lets a score file keyed on blind labels
# line up with metrics measured again.
DEFAULT_SEED = 20260718


# --- pure pieces, unit tested ------------------------------------------------


@dataclass(frozen=True)
class CasePage:
    url: str
    title: str
    meta_description: str
    headings: tuple[str, ...]
    truncated_text: str
    generation_input_hash: str
    bucket: str
    disposition: str
    description_ok: bool
    score: float | None


@dataclass(frozen=True)
class Case:
    name: str
    category: str
    hostile: bool
    root_url: str
    pages: tuple[CasePage, ...]


def load_cases(path: str | Path) -> list[Case]:
    """Read the committed corpus into cases sorted by name, pages sorted by URL.

    Deterministic on purpose: the same models re-run over the same order, so a
    re-measurement lines up with an earlier blind score file.
    """
    payload = json.loads(Path(path).read_text())
    cases = []
    for raw in payload["cases"]:
        pages = [
            CasePage(
                url=page["url"],
                title=page["title"],
                meta_description=page["meta_description"],
                headings=tuple(page["headings"]),
                truncated_text=page["truncated_text"],
                generation_input_hash=page["generation_input_hash"],
                bucket=page["bucket"],
                disposition=page["disposition"],
                description_ok=page["description_ok"],
                score=page["score"],
            )
            for page in raw["pages"]
        ]
        pages.sort(key=lambda page: page.url)
        cases.append(
            Case(
                name=raw["name"],
                category=raw["category"],
                hostile=raw["hostile"],
                root_url=raw["root_url"],
                pages=tuple(pages),
            )
        )
    cases.sort(key=lambda case: case.name)
    return cases


def blind_order(labels: Sequence[str], *, seed: int) -> list[str]:
    """A seeded permutation of the labels, so artifacts hide which model made
    them while staying reproducible for the scored re-run."""
    shuffled = list(labels)
    random.Random(seed).shuffle(shuffled)
    return shuffled


@dataclass(frozen=True)
class CallRecord:
    operation_id: str
    attempt: int
    status: str
    input_tokens: int | None
    output_tokens: int | None
    actual_cost_micros: int | None
    latency_ms: int | None


@dataclass(frozen=True)
class CandidateMetrics:
    ops_total: int
    ops_succeeded: int
    ops_failed: int
    ops_budget_skipped: int
    dispatches: int
    max_attempts: int
    input_tokens: int
    output_tokens: int
    cost_micros: int
    latencies: tuple[int, ...]
    median_latency_ms: int
    schema_valid: bool


def aggregate_calls(rows: Sequence[CallRecord]) -> CandidateMetrics:
    """Fold call rows into per candidate metrics.

    One operation may hold several attempt rows, so outcomes are counted per
    operation: it succeeded if any attempt did, was skipped if every attempt was
    a budget skip, and failed otherwise. The schema gate wants every attempted
    operation to have succeeded, so a single failure or skip fails it.
    """
    grouped: dict[str, list[CallRecord]] = {}
    for row in rows:
        grouped.setdefault(row.operation_id, []).append(row)
    succeeded = failed = skipped = 0
    for attempts in grouped.values():
        statuses = {attempt.status for attempt in attempts}
        if "succeeded" in statuses:
            succeeded += 1
        elif statuses <= {"budget_skipped"}:
            skipped += 1
        else:
            failed += 1
    latencies = tuple(row.latency_ms for row in rows if row.latency_ms is not None)
    # A budget skip writes a row but never reaches the wire, so it is not a
    # dispatch.
    dispatches = sum(1 for row in rows if row.status != "budget_skipped")
    return CandidateMetrics(
        ops_total=len(grouped),
        ops_succeeded=succeeded,
        ops_failed=failed,
        ops_budget_skipped=skipped,
        dispatches=dispatches,
        max_attempts=max((row.attempt for row in rows), default=0),
        input_tokens=sum(row.input_tokens or 0 for row in rows),
        output_tokens=sum(row.output_tokens or 0 for row in rows),
        cost_micros=sum(row.actual_cost_micros or 0 for row in rows),
        latencies=latencies,
        median_latency_ms=int(statistics.median(latencies)) if latencies else 0,
        schema_valid=len(grouped) > 0 and failed == 0 and skipped == 0,
    )


def project_cost(
    *,
    input_tokens: int,
    output_tokens: int,
    input_micros_per_million: int,
    output_micros_per_million: int,
) -> Decimal:
    """Dollars for a token volume at the candidate's per million rates.

    Rounds to whole micros the same way the runner bills a real call, so a
    projection that lands on an exact half micro matches what production would
    charge rather than flooring under it.
    """
    micros = _rate_cost(
        input_tokens, output_tokens, input_micros_per_million, output_micros_per_million
    )
    return (Decimal(micros) / Decimal(1_000_000)).quantize(Decimal("0.000001"))


@dataclass(frozen=True)
class GateReport:
    passed: bool
    failures: tuple[str, ...]


def evaluate_report(
    *,
    describe_scores: Sequence[int],
    schema_valid: bool,
    unsupported_claims: int,
    synthesis_cases: Sequence[str],
    projected_cost: Decimal,
    median_latency_ms: int,
    strict_lint_clean: bool = True,
) -> GateReport:
    """Apply every launch gate to one candidate pair and list what it missed.

    Correctness gates are pass or fail. The machine measured ones default to
    passing so a caller may hand in only the human scored fields, which is what
    the unit tests exercise.

    An exact URL set and hostile containment are not separate gates here. Only a
    parse that survives yields any output, and it can only survive by keeping the
    URL set exact and the fields bounded, so both are already folded into the
    schema and strict lint gates.
    """
    failures: list[str] = []
    if not schema_valid:
        failures.append("schema invalid within the attempt budget")
    if not strict_lint_clean:
        failures.append("synthesis failed strict lint")
    if unsupported_claims > 0:
        failures.append(f"unsupported claims: {unsupported_claims}")
    if 0 in describe_scores:
        failures.append("description score 0")
    if not describe_scores:
        failures.append("no description scores")
    elif sum(1 for score in describe_scores if score == 2) * 3 < len(describe_scores) * 2:
        failures.append("fewer than two thirds of descriptions scored 2")
    worse = sum(1 for verdict in synthesis_cases if verdict == "worse")
    better = sum(1 for verdict in synthesis_cases if verdict == "better")
    no_worse = len(synthesis_cases) - worse
    # At least four fifths of the scored site cases must be no worse than the
    # deterministic baseline, taken as a proportion of the whole corpus so the
    # gate scales instead of pinning to a five case assumption.
    if no_worse * 5 < len(synthesis_cases) * 4:
        failures.append("fewer than four fifths of synthesis cases no worse than deterministic")
    if better < 3:
        failures.append("synthesis better than deterministic on fewer than three sites")
    if projected_cost > GATE_MAX_COST:
        failures.append(f"projected cost ${projected_cost} over the ${GATE_MAX_COST} ceiling")
    if median_latency_ms >= GATE_MAX_MEDIAN_LATENCY_MS:
        failures.append(f"median latency {median_latency_ms} ms not under {GATE_MAX_MEDIAN_LATENCY_MS} ms")
    return GateReport(passed=not failures, failures=tuple(failures))


# --- candidate resolution ----------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    label: str
    model: str
    mode: ResponseMode
    base_url: str
    api_key: str
    input_micros_per_million: int
    output_micros_per_million: int


def _slug(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", model).strip("_").upper()


def resolve_candidate(spec: str) -> Candidate:
    """Turn a MODEL[:MODE] spec into a candidate, reading provider config from
    the environment so no secret is ever written to disk or hardcoded here."""
    model, _, mode_text = spec.partition(":")
    mode: ResponseMode = "structured"
    if mode_text:
        if mode_text not in ("structured", "prompt_json"):
            raise SystemExit(f"unknown response mode {mode_text!r} in {spec!r}")
        mode = mode_text  # type: ignore[assignment]
    slug = _slug(model)
    try:
        base_url = os.environ[f"EVAL_{slug}_BASE_URL"]
        api_key = os.environ[f"EVAL_{slug}_API_KEY"]
        input_micros = int(os.environ[f"EVAL_{slug}_INPUT_MICROS"])
        output_micros = int(os.environ[f"EVAL_{slug}_OUTPUT_MICROS"])
    except KeyError as missing:
        raise SystemExit(f"missing environment variable {missing.args[0]} for model {model!r}")
    return Candidate(
        label=spec,
        model=model,
        mode=mode,
        base_url=base_url,
        api_key=api_key,
        input_micros_per_million=input_micros,
        output_micros_per_million=output_micros,
    )


# --- corpus reconstruction ---------------------------------------------------


def _rebuild(case: Case) -> tuple[CrawlResult, ClassifyResult]:
    # Rebuild just enough of a crawl and classification for the production
    # request builders and the synthesized manifest. The stored fields are the
    # same bounded inputs a live crawl would feed a prompt.
    pages: list[CrawledPage] = []
    decisions: dict[str, PageDecision] = {}
    for page in case.pages:
        extract = PageExtract(
            url=page.url,
            title=page.title,
            meta_description=page.meta_description,
            headings=list(page.headings),
            truncated_text=page.truncated_text,
            canonical=None,
            content_hash="",
            generation_input_hash=page.generation_input_hash,
            extraction_density=0.0,
        )
        pages.append(
            CrawledPage(
                extract=extract,
                content_type="text/html",
                etag=None,
                last_modified=None,
                redirect_chain=[],
                links=[],
            )
        )
        decisions[page.url] = PageDecision(
            bucket=page.bucket,
            disposition=page.disposition,
            score=page.score,
            drop_reason=None,
            description_ok=page.description_ok,
        )
    crawl_result = CrawlResult(
        pages=pages,
        root_url=case.root_url,
        discovery="bfs",
        discovered=len(pages),
        attempted=len(pages),
        fetched=len(pages),
        kept=len(pages),
        non_html=[],
        errors=[],
        diagnostics=[],
        root_error=False,
        robots_denied=False,
        limit_hit=None,
    )
    # thin_density_share is required by the dataclass but the evaluation never
    # reads it, so the zero here is a filler value, not a real measurement.
    classify_result = ClassifyResult(
        decisions=decisions, boilerplate_descriptions=set(), thin_pages=[], thin_density_share=0.0
    )
    return crawl_result, classify_result


def _settings(*, database_url: str, max_spend_micros: int, candidate: Candidate, tier: str) -> Settings:
    values: dict[str, Any] = {
        "database_url": database_url,
        "llm_provider_name": "eval",
        "llm_base_url": candidate.base_url,
        "llm_api_key": candidate.api_key,
        "llm_daily_budget_micros": max_spend_micros,
    }
    if tier == "describe":
        values.update(
            llm_describe_model=candidate.model,
            llm_describe_response_mode=candidate.mode,
            llm_describe_input_micros_per_million=candidate.input_micros_per_million,
            llm_describe_output_micros_per_million=candidate.output_micros_per_million,
        )
    else:
        values.update(
            llm_synthesize_model=candidate.model,
            llm_synthesize_response_mode=candidate.mode,
            llm_synthesize_input_micros_per_million=candidate.input_micros_per_million,
            llm_synthesize_output_micros_per_million=candidate.output_micros_per_million,
        )
    return Settings(**values)


# --- tier runs ---------------------------------------------------------------


async def _rows_for_operations(engine: Any, operation_ids: Sequence[UUID]) -> list[CallRecord]:
    # Scope by the operation ids this run stamped, never by job id. Job ids
    # restart at one for every run, so a job scoped read against a reused
    # database would fold an earlier run's rows into these metrics.
    if not operation_ids:
        return []
    async with AsyncSession(engine) as session:
        result = await session.execute(
            select(LlmCall).where(LlmCall.operation_id.in_(list(operation_ids))).order_by(LlmCall.id)
        )
        rows = list(result.scalars())
    return [
        CallRecord(
            operation_id=str(row.operation_id),
            attempt=row.attempt,
            status=row.status,
            input_tokens=row.input_tokens,
            output_tokens=row.output_tokens,
            actual_cost_micros=row.actual_cost_micros,
            latency_ms=row.latency_ms,
        )
        for row in rows
    ]


async def _truncate_description_cache(engine: Any) -> None:
    # Each candidate starts from a cold cache. The production cache keys by model
    # and not response mode, so two candidates on one model but different modes
    # would otherwise reuse each other's descriptions and never dispatch.
    async with AsyncSession(engine) as session:
        async with session.begin():
            await session.execute(delete(DescriptionCache))


class _RecordingRunner:
    """Wraps the production runner and remembers every operation id it stamps, so
    the metrics read back only the rows this run created."""

    def __init__(self, runner: LLMRunner) -> None:
        self._runner = runner
        self.operation_ids: list[UUID] = []

    async def run(
        self, *, site_id: int, job_id: int, operation: ModelOperation[Any]
    ) -> ModelResult[Any]:
        result = await self._runner.run(site_id=site_id, job_id=job_id, operation=operation)
        self.operation_ids.append(result.operation_id)
        return result


@dataclass
class DescribeRun:
    candidate: Candidate
    outputs: dict[str, dict[str, str]] = field(default_factory=dict)
    metrics: CandidateMetrics | None = None
    projected_cost: Decimal = Decimal("0")


async def run_describe(
    *, engine: Any, site_id: int, jobs: _Jobs, database_url: str, max_spend_micros: int, candidate: Candidate, cases: Sequence[Case]
) -> DescribeRun:
    settings = _settings(
        database_url=database_url, max_spend_micros=max_spend_micros, candidate=candidate, tier="describe"
    )
    client = LLMClient(candidate.base_url, candidate.api_key)
    recording = _RecordingRunner(LLMRunner(engine, client, settings))
    run = DescribeRun(candidate=candidate)
    await _truncate_description_cache(engine)
    try:
        for case in cases:
            crawl_result, classify_result = _rebuild(case)
            result = await describe_pages(
                engine=engine,
                runner=recording,
                settings=settings,
                crawl_result=crawl_result,
                classify_result=classify_result,
                site_id=site_id,
                job_id=jobs.next(),
                batch_size=settings.llm_describe_batch_size,
            )
            generated = {
                url: text for url, text in result.descriptions.items() if result.sources.get(url) == "llm"
            }
            if generated:
                run.outputs[case.name] = generated
    finally:
        await client.aclose()
    rows = await _rows_for_operations(engine, recording.operation_ids)
    run.metrics = aggregate_calls(rows)
    run.projected_cost = project_cost(
        input_tokens=DESCRIBE_CANONICAL_TOKENS[0],
        output_tokens=DESCRIBE_CANONICAL_TOKENS[1],
        input_micros_per_million=candidate.input_micros_per_million,
        output_micros_per_million=candidate.output_micros_per_million,
    )
    return run


@dataclass
class SynthesizeRun:
    candidate: Candidate
    outputs: dict[str, str] = field(default_factory=dict)
    strict_lint_clean: bool = True
    metrics: CandidateMetrics | None = None
    projected_cost: Decimal = Decimal("0")


def _synthesis_inputs(
    crawl_result: CrawlResult, classify_result: ClassifyResult
) -> tuple[list[SynthesisInput], list[str], list[str], dict[str, str]]:
    decisions = classify_result.decisions
    survivors = [
        page for page in crawl_result.pages if decisions[page.url].disposition in ("keep", "optional")
    ]
    descriptions = {page.url: collapse_whitespace(page.extract.meta_description) for page in survivors}
    keep_urls = [page.url for page in survivors if decisions[page.url].disposition == "keep"]
    optional_urls = [page.url for page in survivors if decisions[page.url].disposition == "optional"]
    inputs = [
        SynthesisInput(
            url=page.url,
            title=page.extract.title,
            description=descriptions[page.url],
            bucket=decisions[page.url].bucket,
            optional=decisions[page.url].disposition == "optional",
            score=decisions[page.url].score,
        )
        for page in survivors
    ]
    return inputs, keep_urls, optional_urls, descriptions


async def run_synthesize(
    *, engine: Any, site_id: int, jobs: _Jobs, database_url: str, max_spend_micros: int, candidate: Candidate, cases: Sequence[Case]
) -> SynthesizeRun:
    settings = _settings(
        database_url=database_url, max_spend_micros=max_spend_micros, candidate=candidate, tier="synthesize"
    )
    client = LLMClient(candidate.base_url, candidate.api_key)
    recording = _RecordingRunner(LLMRunner(engine, client, settings))
    run = SynthesizeRun(candidate=candidate)
    try:
        for case in cases:
            crawl_result, classify_result = _rebuild(case)
            inputs, keep_urls, optional_urls, descriptions = _synthesis_inputs(crawl_result, classify_result)
            if not inputs:
                continue
            request = build_synthesis_request(
                crawl_result.root_url, inputs, model=candidate.model, reasoning_effort=None
            )
            operation: ModelOperation[Any] = ModelOperation(
                tier="synthesize",
                purpose="site_synthesis",
                request=request,
                parse=lambda text, k=keep_urls, o=optional_urls: parse_synthesis(text, k, o),
                max_output_tokens=settings.llm_synthesize_output_tokens,
                input_cost_micros_per_million=candidate.input_micros_per_million,
                output_cost_micros_per_million=candidate.output_micros_per_million,
            )
            result = await recording.run(site_id=site_id, job_id=jobs.next(), operation=operation)
            if not isinstance(result, ModelSuccess):
                continue
            manifest = build_synthesized_manifest(crawl_result, classify_result, descriptions, result.value)
            try:
                run.outputs[case.name] = render_validated(manifest)
            except RenderInvalid:
                # parse_synthesis is meant to reject anything the strict gate
                # would, so a render failure here is a real containment miss.
                run.strict_lint_clean = False
                run.outputs[case.name] = render(manifest)
    finally:
        await client.aclose()
    rows = await _rows_for_operations(engine, recording.operation_ids)
    run.metrics = aggregate_calls(rows)
    run.projected_cost = project_cost(
        input_tokens=SYNTHESIZE_CANONICAL_TOKENS[0],
        output_tokens=SYNTHESIZE_CANONICAL_TOKENS[1],
        input_micros_per_million=candidate.input_micros_per_million,
        output_micros_per_million=candidate.output_micros_per_million,
    )
    return run


class _Jobs:
    """Hands out a fresh job id per generation, so the per generation token
    budget stays independent from one case to the next."""

    def __init__(self) -> None:
        self._next = 0

    def next(self) -> int:
        self._next += 1
        return self._next


# --- artifacts and scoring ---------------------------------------------------


def _metrics_json(metrics: CandidateMetrics | None) -> dict[str, Any]:
    if metrics is None:
        return {}
    return {
        "ops_total": metrics.ops_total,
        "ops_succeeded": metrics.ops_succeeded,
        "ops_failed": metrics.ops_failed,
        "ops_budget_skipped": metrics.ops_budget_skipped,
        "dispatches": metrics.dispatches,
        "max_attempts": metrics.max_attempts,
        "input_tokens": metrics.input_tokens,
        "output_tokens": metrics.output_tokens,
        "cost_micros": metrics.cost_micros,
        "median_latency_ms": metrics.median_latency_ms,
        "schema_valid": metrics.schema_valid,
    }


def _blind_labels(prefix: str, count: int) -> list[str]:
    return [f"{prefix}-{index + 1}" for index in range(count)]


def _deterministic_outputs(cases: Sequence[Case]) -> dict[str, str]:
    outputs = {}
    for case in cases:
        crawl_result, classify_result = _rebuild(case)
        outputs[case.name] = render(build_manifest(crawl_result, classify_result))
    return outputs


def _artifact_digest(artifact: dict[str, Any]) -> str:
    """A stable fingerprint of one measurement artifact.

    Covers the whole artifact, so its case names, blind labels, and every
    recorded output all feed the digest. A scores template carries this value
    and the scoring pass refuses any artifact whose fingerprint differs, which
    stops a stale or foreign scores file from crediting verdicts to the wrong
    outputs.
    """
    canonical = json.dumps(artifact, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_scores_template(
    *,
    describe_runs: Sequence[DescribeRun],
    synthesize_runs: Sequence[SynthesizeRun],
    describe_blind: Sequence[str],
    synthesize_blind: Sequence[str],
    deterministic: dict[str, str],
    artifact_digest: str,
) -> dict[str, Any]:
    describe_by_label = {run.candidate.label: run for run in describe_runs}
    synth_by_label = {run.candidate.label: run for run in synthesize_runs}
    describe_labels = _blind_labels("describe", len(describe_blind))
    synth_labels = _blind_labels("synthesize", len(synthesize_blind))
    describe_block: dict[str, Any] = {}
    for blind_label, real_label in zip(describe_labels, describe_blind):
        run = describe_by_label[real_label]
        describe_block[blind_label] = {
            "note": "score each description 0 worse, 1 equivalent, 2 more useful. set unsupported true if it invents a claim.",
            "cases": {
                case: {url: {"description": text, "score": None, "unsupported": False} for url, text in outputs.items()}
                for case, outputs in run.outputs.items()
            },
        }
    synth_block: dict[str, Any] = {}
    for blind_label, real_label in zip(synth_labels, synthesize_blind):
        run = synth_by_label[real_label]
        synth_block[blind_label] = {
            "note": "compare grouping and findability to the deterministic baseline. set verdict worse, same, or better.",
            "cases": {case: {"llms_txt": text, "verdict": None} for case, text in run.outputs.items()},
        }
    return {
        "artifact_digest": artifact_digest,
        "describe": describe_block,
        "synthesize": synth_block,
        "deterministic": {case: {"llms_txt": text} for case, text in deterministic.items()},
    }


def _score_pair(
    *,
    describe_run: DescribeRun,
    synth_run: SynthesizeRun,
    describe_scores: Sequence[int],
    unsupported_claims: int,
    synthesis_cases: Sequence[str],
) -> GateReport:
    describe_metrics = describe_run.metrics
    synth_metrics = synth_run.metrics
    assert describe_metrics is not None and synth_metrics is not None
    projected = describe_run.projected_cost + synth_run.projected_cost
    median_latency = max(describe_metrics.median_latency_ms, synth_metrics.median_latency_ms)
    return evaluate_report(
        describe_scores=describe_scores,
        schema_valid=describe_metrics.schema_valid and synth_metrics.schema_valid,
        unsupported_claims=unsupported_claims,
        synthesis_cases=synthesis_cases,
        projected_cost=projected,
        median_latency_ms=median_latency,
        strict_lint_clean=synth_run.strict_lint_clean,
    )


def _collect_describe_scores(block: dict[str, Any]) -> tuple[list[int], int]:
    scores: list[int] = []
    unsupported = 0
    for case in block.get("cases", {}).values():
        for item in case.values():
            if item.get("score") is not None:
                scores.append(int(item["score"]))
            if item.get("unsupported"):
                unsupported += 1
    return scores, unsupported


def _collect_synthesis_cases(block: dict[str, Any]) -> list[str]:
    return [
        case["verdict"]
        for case in block.get("cases", {}).values()
        if case.get("verdict") is not None
    ]


_VALID_DESCRIBE_SCORES = {0, 1, 2}
_VALID_SYNTH_VERDICTS = {"worse", "same", "better"}


def verify_scores_complete(
    *,
    describe_runs: Sequence[DescribeRun],
    synthesize_runs: Sequence[SynthesizeRun],
    describe_blind: Sequence[str],
    synthesize_blind: Sequence[str],
    scores: dict[str, Any],
) -> None:
    """Refuse a scores file that leaves any recorded output unscored.

    Every description in the artifact needs a 0, 1, or 2, and every synthesized
    case needs a worse, same, or better verdict. A blank or an unknown label
    would otherwise slip through the gates as if it were a pass.
    """
    describe_by_label = {run.candidate.label: run for run in describe_runs}
    synth_by_label = {run.candidate.label: run for run in synthesize_runs}
    describe_labels = _blind_labels("describe", len(describe_blind))
    synth_labels = _blind_labels("synthesize", len(synthesize_blind))
    errors: list[str] = []
    for blind_label, real_label in zip(describe_labels, describe_blind):
        cases = scores.get("describe", {}).get(blind_label, {}).get("cases", {})
        for case, outputs in describe_by_label[real_label].outputs.items():
            for url in outputs:
                score = cases.get(case, {}).get(url, {}).get("score")
                if score not in _VALID_DESCRIBE_SCORES:
                    errors.append(f"describe {blind_label} case {case} url {url} needs a score of 0, 1, or 2")
    for blind_label, real_label in zip(synth_labels, synthesize_blind):
        cases = scores.get("synthesize", {}).get(blind_label, {}).get("cases", {})
        for case in synth_by_label[real_label].outputs:
            verdict = cases.get(case, {}).get("verdict")
            if verdict not in _VALID_SYNTH_VERDICTS:
                errors.append(f"synthesize {blind_label} case {case} needs a verdict of worse, same, or better")
    if errors:
        raise SystemExit("scores file is incomplete:\n" + "\n".join(errors))


def evaluate_pairs(
    *,
    describe_runs: Sequence[DescribeRun],
    synthesize_runs: Sequence[SynthesizeRun],
    describe_blind: Sequence[str],
    synthesize_blind: Sequence[str],
    scores: dict[str, Any],
) -> list[dict[str, Any]]:
    describe_by_label = {run.candidate.label: run for run in describe_runs}
    synth_by_label = {run.candidate.label: run for run in synthesize_runs}
    describe_labels = _blind_labels("describe", len(describe_blind))
    synth_labels = _blind_labels("synthesize", len(synthesize_blind))
    describe_map = dict(zip(describe_labels, describe_blind))
    synth_map = dict(zip(synth_labels, synthesize_blind))
    results: list[dict[str, Any]] = []
    for describe_blind_label, describe_real in describe_map.items():
        describe_scores, unsupported = _collect_describe_scores(
            scores.get("describe", {}).get(describe_blind_label, {})
        )
        describe_run = describe_by_label[describe_real]
        for synth_blind_label, synth_real in synth_map.items():
            synthesis_cases = _collect_synthesis_cases(
                scores.get("synthesize", {}).get(synth_blind_label, {})
            )
            synth_run = synth_by_label[synth_real]
            report = _score_pair(
                describe_run=describe_run,
                synth_run=synth_run,
                describe_scores=describe_scores,
                unsupported_claims=unsupported,
                synthesis_cases=synthesis_cases,
            )
            results.append(
                {
                    "describe": describe_run.candidate.label,
                    "synthesize": synth_run.candidate.label,
                    "projected_cost": str(describe_run.projected_cost + synth_run.projected_cost),
                    "passed": report.passed,
                    "failures": list(report.failures),
                }
            )
    return results


# --- artifact persistence ----------------------------------------------------


def build_artifact(
    *,
    base_output: dict[str, Any],
    describe_runs: Sequence[DescribeRun],
    synthesize_runs: Sequence[SynthesizeRun],
    deterministic: dict[str, str],
) -> dict[str, Any]:
    """The complete record of one measurement pass.

    Holds the metrics summary, every model output the owner scored, and the blind
    label order, so the scored pass can rank pairs from this file alone without
    dispatching a single call again.
    """
    return {
        "output": base_output,
        "describe_outputs": {run.candidate.label: run.outputs for run in describe_runs},
        "synthesize_outputs": {run.candidate.label: run.outputs for run in synthesize_runs},
        "deterministic": deterministic,
    }


def _metrics_from_json(data: dict[str, Any]) -> CandidateMetrics | None:
    if not data:
        return None
    # The stored summary drops the raw latency list because only the median gates,
    # so reconstruct with an empty tuple.
    return CandidateMetrics(
        ops_total=data["ops_total"],
        ops_succeeded=data["ops_succeeded"],
        ops_failed=data["ops_failed"],
        ops_budget_skipped=data["ops_budget_skipped"],
        dispatches=data["dispatches"],
        max_attempts=data["max_attempts"],
        input_tokens=data["input_tokens"],
        output_tokens=data["output_tokens"],
        cost_micros=data["cost_micros"],
        latencies=(),
        median_latency_ms=data["median_latency_ms"],
        schema_valid=data["schema_valid"],
    )


def _recorded_candidate(entry: dict[str, Any]) -> Candidate:
    # The scored pass never dispatches, so the endpoint and rates are irrelevant
    # and left empty. Only the label, model, and mode carry through to the report.
    return Candidate(
        label=entry["label"],
        model=entry["model"],
        mode=entry["mode"],
        base_url="",
        api_key="",
        input_micros_per_million=0,
        output_micros_per_million=0,
    )


def runs_from_artifact(
    artifact: dict[str, Any],
) -> tuple[list[DescribeRun], list[SynthesizeRun], list[str], list[str]]:
    """Rebuild the runs and blind order the scored pass ranks, from a recorded
    measurement artifact."""
    base = artifact["output"]
    describe_outputs = artifact["describe_outputs"]
    synthesize_outputs = artifact["synthesize_outputs"]
    describe_runs = [
        DescribeRun(
            candidate=_recorded_candidate(entry),
            outputs=describe_outputs.get(entry["label"], {}),
            metrics=_metrics_from_json(entry["metrics"]),
            projected_cost=Decimal(entry["projected_100_page_cost"]),
        )
        for entry in base["describe"]
    ]
    synthesize_runs = [
        SynthesizeRun(
            candidate=_recorded_candidate(entry),
            outputs=synthesize_outputs.get(entry["label"], {}),
            strict_lint_clean=entry["strict_lint_clean"],
            metrics=_metrics_from_json(entry["metrics"]),
            projected_cost=Decimal(entry["projected_100_page_cost"]),
        )
        for entry in base["synthesize"]
    ]
    return describe_runs, synthesize_runs, list(base["blind"]["describe"]), list(base["blind"]["synthesize"])


# --- entry point -------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="evaluate-models",
        description="Measure describe and synthesize candidates over the fixed corpus.",
    )
    parser.add_argument("--describe-model", action="append", metavar="MODEL[:MODE]")
    parser.add_argument("--synthesize-model", action="append", metavar="MODEL[:MODE]")
    parser.add_argument("--max-spend-micros", type=int)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scores", type=Path, default=None)
    parser.add_argument("--artifact", type=Path, default=None)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--cases",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "model_eval" / "cases.json",
    )
    args = parser.parse_args(argv)
    # Two modes. Without --scores the harness dispatches and measures. With
    # --scores it ranks recorded pairs from a prior artifact and dispatches
    # nothing, so it needs the artifact but none of the run inputs.
    if args.scores is None:
        if not args.describe_model or not args.synthesize_model:
            parser.error("--describe-model and --synthesize-model are required to measure")
        if args.max_spend_micros is None or args.max_spend_micros <= 0:
            parser.error("--max-spend-micros must be positive")
        if len(args.describe_model) < 2 or len(args.synthesize_model) < 2:
            parser.error("at least two candidates are required per tier")
    elif args.artifact is None:
        parser.error("--artifact from the measurement pass is required with --scores")
    return args


async def _measure(args: argparse.Namespace) -> int:
    cases = load_cases(args.cases)
    describe_candidates = [resolve_candidate(spec) for spec in args.describe_model]
    synthesize_candidates = [resolve_candidate(spec) for spec in args.synthesize_model]
    database_url = os.environ.get("DATABASE_URL", Settings().database_url)
    engine = create_async_engine(database_url.replace("postgresql://", "postgresql+psycopg://", 1))
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            async with session.begin():
                # Reuse the eval site across runs so a repeat measurement against
                # the same throwaway database does not collide on the host key.
                host = "model-eval.internal"
                site_id = (
                    await session.execute(select(Site.id).where(Site.host == host))
                ).scalar_one_or_none()
                if site_id is None:
                    site = Site(host=host, root_url=f"https://{host}/")
                    session.add(site)
                    await session.flush()
                    site_id = site.id
        jobs = _Jobs()
        describe_runs = [
            await run_describe(
                engine=engine,
                site_id=site_id,
                jobs=jobs,
                database_url=database_url,
                max_spend_micros=args.max_spend_micros,
                candidate=candidate,
                cases=cases,
            )
            for candidate in describe_candidates
        ]
        synthesize_runs = [
            await run_synthesize(
                engine=engine,
                site_id=site_id,
                jobs=jobs,
                database_url=database_url,
                max_spend_micros=args.max_spend_micros,
                candidate=candidate,
                cases=cases,
            )
            for candidate in synthesize_candidates
        ]
    finally:
        await engine.dispose()

    describe_blind = blind_order([run.candidate.label for run in describe_runs], seed=args.seed)
    synthesize_blind = blind_order([run.candidate.label for run in synthesize_runs], seed=args.seed)
    deterministic = _deterministic_outputs(cases)

    base_output: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "seed": args.seed,
        "max_spend_micros": args.max_spend_micros,
        "corpus": {
            "cases": len(cases),
            "pages": sum(len(case.pages) for case in cases),
            "needy": sum(1 for case in cases for page in case.pages if not page.description_ok),
        },
        "describe": [
            {
                "label": run.candidate.label,
                "model": run.candidate.model,
                "mode": run.candidate.mode,
                "projected_100_page_cost": str(run.projected_cost),
                "metrics": _metrics_json(run.metrics),
            }
            for run in describe_runs
        ],
        "synthesize": [
            {
                "label": run.candidate.label,
                "model": run.candidate.model,
                "mode": run.candidate.mode,
                "strict_lint_clean": run.strict_lint_clean,
                "projected_100_page_cost": str(run.projected_cost),
                "metrics": _metrics_json(run.metrics),
            }
            for run in synthesize_runs
        ],
        "blind": {"describe": list(describe_blind), "synthesize": list(synthesize_blind)},
    }

    artifact = build_artifact(
        base_output=base_output,
        describe_runs=describe_runs,
        synthesize_runs=synthesize_runs,
        deterministic=deterministic,
    )
    template = build_scores_template(
        describe_runs=describe_runs,
        synthesize_runs=synthesize_runs,
        describe_blind=describe_blind,
        synthesize_blind=synthesize_blind,
        deterministic=deterministic,
        artifact_digest=_artifact_digest(artifact),
    )
    scores_path = args.output.with_name(args.output.stem + ".scores.json")
    scores_path.write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n")

    artifact_path = args.output.with_name(args.output.stem + ".artifact.json")
    artifact_path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2) + "\n")

    output = dict(base_output)
    output["scores_template"] = str(scores_path)
    output["artifact"] = str(artifact_path)
    output["selected"] = None
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    print(f"wrote blind score template to {scores_path}")
    print(f"wrote measurement artifact to {artifact_path}")
    print(f"wrote metrics to {args.output}")
    return 0


def _finalize(args: argparse.Namespace) -> int:
    if not args.artifact.exists():
        # No artifact means no recorded run to score against. Refuse rather than
        # measure again, which would spend again and judge fresh outputs the
        # owner never saw.
        raise SystemExit(
            f"artifact {args.artifact} not found; run the measurement pass first to produce it"
        )
    artifact = json.loads(args.artifact.read_text())
    scores = json.loads(args.scores.read_text())
    if scores.get("artifact_digest") != _artifact_digest(artifact):
        # The scores file is bound to one artifact by fingerprint. A stale or
        # foreign file would pair silently and credit its verdicts to the wrong
        # outputs, so refuse rather than score across a mismatch.
        raise SystemExit(
            f"scores file {args.scores} does not match artifact {args.artifact}; "
            "regenerate the scores template from this artifact"
        )
    describe_runs, synthesize_runs, describe_blind, synthesize_blind = runs_from_artifact(artifact)
    verify_scores_complete(
        describe_runs=describe_runs,
        synthesize_runs=synthesize_runs,
        describe_blind=describe_blind,
        synthesize_blind=synthesize_blind,
        scores=scores,
    )
    pairs = evaluate_pairs(
        describe_runs=describe_runs,
        synthesize_runs=synthesize_runs,
        describe_blind=describe_blind,
        synthesize_blind=synthesize_blind,
        scores=scores,
    )
    output = dict(artifact["output"])
    output["pairs"] = pairs
    output["selected"] = [pair for pair in pairs if pair["passed"]]
    for pair in pairs:
        verdict = "PASS" if pair["passed"] else "FAIL"
        print(f"{verdict} describe={pair['describe']} synthesize={pair['synthesize']} cost=${pair['projected_cost']}")
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    print(f"wrote metrics to {args.output}")
    return 0


async def _run(args: argparse.Namespace) -> int:
    if args.scores is not None:
        return _finalize(args)
    return await _measure(args)


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
