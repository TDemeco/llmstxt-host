"""The shared model runner: one call row per HTTP dispatch, both budget gates,
the bounded attempt state machine, and validation of the parsed result.

A caller hands the runner a typed operation (a request, a parser, output and
cost bounds) and gets back one discriminated result. The runner never raises for
an expected provider or budget outcome. It owns every durable side effect a model
call has, so describe and synthesize stay pure and never touch the database.
"""
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Generic, Literal, Protocol, TypeVar
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from api.config import Settings
from api.orm import LlmCall, Site, utcnow
from llmstxt_core.llm import (
    DispatchResult,
    DispatchSuccess,
    ErrorKind,
    LLMRequest,
    ResponseMode,
    extract_json_text,
)
from llmstxt_core.pipeline import PIPELINE_VERSION

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class ModelOperation(Generic[T]):
    tier: Literal["describe", "synthesize"]
    purpose: Literal["page_descriptions", "site_synthesis"]
    request: LLMRequest
    parse: Callable[[str], T]
    max_output_tokens: int
    input_cost_micros_per_million: int
    output_cost_micros_per_million: int


@dataclass(frozen=True)
class ModelSuccess(Generic[T]):
    value: T
    operation_id: UUID
    attempts: int


@dataclass(frozen=True)
class ModelUnavailable:
    reason: Literal["budget_hit", "llm_failed"]
    error_kind: ErrorKind | None
    operation_id: UUID
    attempts: int
    halt_job: bool


ModelResult = ModelSuccess[T] | ModelUnavailable


class DispatchClient(Protocol):
    async def dispatch(
        self,
        request: LLMRequest,
        *,
        mode: ResponseMode,
        include_reasoning_effort: bool,
    ) -> DispatchResult: ...


_MAX_DISPATCHES = 3

# A failure that spans the whole provider means no later operation in this job
# can recover, so the runner asks the caller to stop model work for the whole
# generation.
_HALT_ERROR_KINDS = frozenset(
    {"authentication", "configuration", "rate_limited", "provider_unavailable"}
)

# Failures worth exactly one more dispatch in the current compatible mode. A
# malformed response also switches a structured start to prompt constrained JSON.
_RETRYABLE_ONCE = frozenset(
    {"rate_limited", "provider_unavailable", "transport_timeout", "invalid_response"}
)

# The largest value the cost columns hold. A provider reported cost past this is
# treated as unavailable, so a garbage number cannot poison budget accounting.
_COST_CEILING = 2**63 - 1


def _canonical_request(request: LLMRequest) -> str:
    return json.dumps(
        {
            "model": request.model,
            "system": request.system,
            "user": request.user,
            "schema_name": request.schema_name,
            "response_schema": request.response_schema,
            "reasoning_effort": request.reasoning_effort,
        },
        sort_keys=True,
    )


def _rate_cost(
    input_tokens: int, output_tokens: int, input_rate: int, output_rate: int
) -> int:
    # Rates are micros per million tokens. Round half up to whole micros.
    micros = input_tokens * input_rate + output_tokens * output_rate
    return (micros + 500_000) // 1_000_000


def _bounded_cost(value: int | None) -> int | None:
    if value is None or value < 0 or value > _COST_CEILING:
        return None
    return value


def _clamped_cost(value: int) -> int:
    # Estimated cost is a not null column, so an oversized estimate pins to the
    # ceiling instead of overflowing the write.
    return min(max(value, 0), _COST_CEILING)


def estimate_reservation(operation: ModelOperation[Any]) -> tuple[int, int]:
    # The reserved tokens and estimated micros for one call, from the exact
    # canonical request run() dispatches. Building a synthesis operation with
    # placeholder descriptions and passing it here reserves against every fixed
    # part of that request, not just the page fields, so a small eligible set
    # never underbooks the real synthesis call.
    request = replace(operation.request, max_output_tokens=operation.max_output_tokens)
    input_upper_bound = len(_canonical_request(request).encode("utf-8"))
    reserved_tokens = input_upper_bound + operation.max_output_tokens
    estimated_cost = _clamped_cost(
        _rate_cost(
            input_upper_bound,
            operation.max_output_tokens,
            operation.input_cost_micros_per_million,
            operation.output_cost_micros_per_million,
        )
    )
    return reserved_tokens, estimated_cost


class LLMRunner:
    def __init__(self, engine: AsyncEngine, client: DispatchClient, settings: Settings) -> None:
        self._engine = engine
        self._client = client
        self._settings = settings

    async def run(
        self,
        *,
        site_id: int,
        job_id: int,
        operation: ModelOperation[T],
        reserve_tokens: int = 0,
        reserve_micros: int = 0,
    ) -> ModelResult[T]:
        if reserve_tokens < 0 or reserve_micros < 0:
            raise ValueError("reserve must be non negative")
        operation_id = uuid4()
        # Carry the configured output ceiling to the wire, so a provider cannot
        # legally bill for more output than the reservation accounted for.
        request = replace(
            operation.request, max_output_tokens=operation.max_output_tokens
        )
        input_hash = hashlib.sha256(
            _canonical_request(request).encode("utf-8")
        ).hexdigest()
        reserved_tokens, estimated_cost = estimate_reservation(operation)

        mode = self._tier_mode(operation.tier)
        include_reasoning = True
        params_dropped = False
        retry_used = False
        last_error_kind: ErrorKind | None = None

        for attempt in range(1, _MAX_DISPATCHES + 1):
            row_id = await self._reserve(
                site_id=site_id,
                job_id=job_id,
                operation=operation,
                operation_id=operation_id,
                attempt=attempt,
                mode=mode,
                input_hash=input_hash,
                reserved_tokens=reserved_tokens,
                estimated_cost=estimated_cost,
                reserve_tokens=reserve_tokens,
                reserve_micros=reserve_micros,
            )
            if row_id is None:
                return ModelUnavailable("budget_hit", None, operation_id, attempt, halt_job=True)

            result = await self._client.dispatch(
                request, mode=mode, include_reasoning_effort=include_reasoning
            )

            if isinstance(result, DispatchSuccess):
                try:
                    value = operation.parse(extract_json_text(result.content))
                except (ValueError, ValidationError):
                    # A 200 that does not satisfy the schema still costs the
                    # provider real work, so the row records tokens and a failure.
                    await self._complete(
                        row_id, result, operation, status="failed", error_kind="invalid_response"
                    )
                    last_error_kind = "invalid_response"
                    if retry_used:
                        break
                    retry_used = True
                    if mode == "structured":
                        mode = "prompt_json"
                    continue
                await self._complete(
                    row_id, result, operation, status="succeeded", error_kind=None
                )
                return ModelSuccess(value, operation_id, attempt)

            await self._complete(
                row_id, result, operation, status="failed", error_kind=result.error_kind
            )
            last_error_kind = result.error_kind

            if result.error_kind == "unsupported_parameter" and not params_dropped:
                # Capability negotiation: drop both optional parameters and fall
                # to prompt constrained JSON. This does not spend the one retry
                # reserved for content or transient failures.
                params_dropped = True
                mode = "prompt_json"
                include_reasoning = False
                continue
            if result.error_kind in _RETRYABLE_ONCE and not retry_used:
                retry_used = True
                if result.error_kind == "invalid_response" and mode == "structured":
                    mode = "prompt_json"
                continue
            break

        halt = last_error_kind in _HALT_ERROR_KINDS
        return ModelUnavailable(
            "llm_failed", last_error_kind, operation_id, attempt, halt_job=halt
        )

    def _tier_mode(self, tier: Literal["describe", "synthesize"]) -> ResponseMode:
        if tier == "describe":
            return self._settings.llm_describe_response_mode
        return self._settings.llm_synthesize_response_mode

    async def _reserve(
        self,
        *,
        site_id: int,
        job_id: int,
        operation: ModelOperation[T],
        operation_id: UUID,
        attempt: int,
        mode: ResponseMode,
        input_hash: str,
        reserved_tokens: int,
        estimated_cost: int,
        reserve_tokens: int = 0,
        reserve_micros: int = 0,
    ) -> int | None:
        settings = self._settings
        async with AsyncSession(self._engine, expire_on_commit=False) as session:
            async with session.begin():
                # Serialize concurrent reservations for one site so two workers
                # cannot both pass the generation budget on stale counts. The
                # lock releases when this short transaction commits, before the
                # provider request runs.
                await session.execute(
                    select(Site.id).where(Site.id == site_id).with_for_update()
                )
                started_at = utcnow()
                used = await self._job_tokens(session, job_id)
                daily = await self._daily_cost(session, started_at)
                # The reserve keeps room for a later call this job will make. On
                # micros it guards the synthesis call against this same job's
                # describe pass draining the shared daily pool. It cannot guard
                # against another job draining that pool, no reserve for one job
                # can, so that residual falls back like any other refused call.
                skip = (
                    used + reserved_tokens + reserve_tokens > settings.llm_generation_token_budget
                    or settings.llm_daily_budget_micros <= 0
                    or daily + estimated_cost + reserve_micros > settings.llm_daily_budget_micros
                )
                row = LlmCall(
                    site_id=site_id,
                    job_id=job_id,
                    operation_id=operation_id,
                    attempt=attempt,
                    tier=operation.tier,
                    purpose=operation.purpose,
                    provider=settings.llm_provider_name,
                    model=operation.request.model,
                    pipeline_version=PIPELINE_VERSION,
                    input_hash=input_hash,
                    response_mode=mode,
                    status="budget_skipped" if skip else "started",
                    reserved_tokens=reserved_tokens,
                    estimated_cost_micros=estimated_cost,
                    cost_source="estimate",
                    started_at=started_at,
                    finished_at=started_at if skip else None,
                )
                session.add(row)
                await session.flush()
                return None if skip else row.id

    async def _job_tokens(self, session: AsyncSession, job_id: int) -> int:
        # Sum reported input plus output tokens where present, the reservation
        # otherwise. Skipped rows never spent, so they do not count.
        rows = (
            await session.execute(
                select(
                    LlmCall.input_tokens, LlmCall.output_tokens, LlmCall.reserved_tokens
                ).where(LlmCall.job_id == job_id, LlmCall.status != "budget_skipped")
            )
        ).all()
        total = 0
        for input_tokens, output_tokens, reserved in rows:
            if input_tokens is not None and output_tokens is not None:
                total += input_tokens + output_tokens
            else:
                total += reserved
        return total

    async def _daily_cost(self, session: AsyncSession, now: datetime) -> int:
        # Actual cost when a terminal row reported it, the estimate otherwise, for
        # every row started this UTC day that was not skipped.
        day_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        rows = (
            await session.execute(
                select(LlmCall.actual_cost_micros, LlmCall.estimated_cost_micros).where(
                    LlmCall.started_at >= day_start, LlmCall.status != "budget_skipped"
                )
            )
        ).all()
        return sum(
            actual if actual is not None else estimated for actual, estimated in rows
        )

    async def _complete(
        self,
        row_id: int,
        result: DispatchResult,
        operation: ModelOperation[T],
        *,
        status: str,
        error_kind: ErrorKind | None,
    ) -> None:
        actual, source = self._actual_cost(result, operation)
        async with AsyncSession(self._engine) as session:
            async with session.begin():
                row = await session.get(LlmCall, row_id)
                assert row is not None  # written by _reserve in this same run
                row.input_tokens = result.input_tokens
                row.output_tokens = result.output_tokens
                row.latency_ms = result.latency_ms
                row.status = status
                row.error_kind = error_kind
                row.finished_at = utcnow()
                if actual is not None:
                    row.actual_cost_micros = actual
                row.cost_source = source

    def _actual_cost(
        self, result: DispatchResult, operation: ModelOperation[T]
    ) -> tuple[int | None, str]:
        provider = _bounded_cost(result.provider_cost_micros)
        if provider is not None:
            return provider, "provider"
        if result.input_tokens is not None and result.output_tokens is not None:
            rate_cost = _bounded_cost(
                _rate_cost(
                    result.input_tokens,
                    result.output_tokens,
                    operation.input_cost_micros_per_million,
                    operation.output_cost_micros_per_million,
                )
            )
            if rate_cost is not None:
                return rate_cost, "configured_rates"
        # No provider cost and no token counts: the reservation estimate the row
        # already carries is the best number available.
        return None, "estimate"
