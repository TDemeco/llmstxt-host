import asyncio
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings
from api.llm_runner import (
    LLMRunner,
    ModelOperation,
    ModelSuccess,
    ModelUnavailable,
)
from api.orm import LlmCall, Site, utcnow
from llmstxt_core.llm import DispatchFailure, DispatchSuccess, LLMRequest
from llmstxt_core.pipeline import PIPELINE_VERSION


class DescribeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    descriptions: list = []


def parse_ok(text: str) -> DescribeResponse:
    return DescribeResponse.model_validate_json(text)


REQUEST = LLMRequest(
    model="describe-m",
    system="s",
    user="u",
    schema_name="descriptions",
    response_schema={"type": "object"},
    reasoning_effort="high",
)


def settings(**overrides) -> Settings:
    base = dict(
        llm_provider_name="openrouter",
        llm_api_key="k",
        llm_describe_model="describe-m",
        llm_synthesize_model="synth-m",
        llm_daily_budget_micros=1_000_000_000,
        llm_generation_token_budget=120_000,
    )
    base.update(overrides)
    return Settings(**base)


def operation(
    *,
    tier="describe",
    purpose="page_descriptions",
    request=REQUEST,
    parse=parse_ok,
    max_output_tokens=1200,
    input_rate=0,
    output_rate=0,
) -> ModelOperation:
    return ModelOperation(
        tier=tier,
        purpose=purpose,
        request=request,
        parse=parse,
        max_output_tokens=max_output_tokens,
        input_cost_micros_per_million=input_rate,
        output_cost_micros_per_million=output_rate,
    )


class StubClient:
    """Returns queued dispatch results in order and records the mode and
    reasoning flag of every call, so a test can assert the state machine's
    choices without a live provider."""

    def __init__(self, results):
        self._results = list(results)
        self.calls: list[tuple[str, bool]] = []
        self.requests: list = []

    async def dispatch(self, request, *, mode, include_reasoning_effort):
        self.calls.append((mode, include_reasoning_effort))
        self.requests.append(request)
        if not self._results:
            raise AssertionError("dispatch called more times than queued results")
        return self._results.pop(0)


class FailIfCalledClient:
    async def dispatch(self, request, *, mode, include_reasoning_effort):
        raise AssertionError("provider must not be contacted")


@pytest.fixture
async def site_id(engine):
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with session.begin():
            site = Site(host="run.example", root_url="https://run.example/")
            session.add(site)
            await session.flush()
            return site.id


async def calls_for_job(engine, job_id):
    async with AsyncSession(engine) as session:
        return list(
            (
                await session.execute(
                    select(LlmCall).where(LlmCall.job_id == job_id).order_by(LlmCall.attempt)
                )
            ).scalars()
        )


async def insert_finished_call(engine, *, site_id, job_id, input_tokens, output_tokens):
    async with AsyncSession(engine) as session:
        async with session.begin():
            session.add(
                LlmCall(
                    site_id=site_id,
                    job_id=job_id,
                    operation_id=uuid4(),
                    attempt=1,
                    tier="describe",
                    purpose="page_descriptions",
                    provider="openrouter",
                    model="m",
                    pipeline_version=PIPELINE_VERSION,
                    input_hash="a" * 64,
                    response_mode="structured",
                    status="succeeded",
                    reserved_tokens=0,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    estimated_cost_micros=0,
                    cost_source="configured_rates",
                    started_at=utcnow(),
                    finished_at=utcnow(),
                )
            )


async def test_single_success_writes_one_row(engine, site_id):
    client = StubClient([DispatchSuccess('{"descriptions": []}', 50, 5, None, 3, "structured")])
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=10, operation=operation()
    )
    assert isinstance(result, ModelSuccess)
    assert result.attempts == 1
    rows = await calls_for_job(engine, 10)
    assert len(rows) == 1
    assert rows[0].status == "succeeded"
    assert rows[0].error_kind is None
    assert rows[0].latency_ms == 3
    assert rows[0].finished_at is not None
    assert rows[0].input_hash and len(rows[0].input_hash) == 64
    # The dispatched request carries the operation's output ceiling to the wire.
    assert client.requests[0].max_output_tokens == 1200


async def test_capability_fallback_and_invalid_retry_make_three_rows(engine, site_id):
    client = StubClient(
        [
            DispatchFailure("unsupported_parameter", True, False, None, None, None, 2, "structured"),
            DispatchSuccess("not json", 100, 20, 50, 3, "prompt_json"),
            DispatchSuccess('{"descriptions": []}', 90, 10, 40, 2, "prompt_json"),
        ]
    )
    runner = LLMRunner(engine, client, settings())
    result = await runner.run(site_id=site_id, job_id=77, operation=operation())
    assert isinstance(result, ModelSuccess)
    assert result.attempts == 3
    rows = await calls_for_job(engine, 77)
    assert [(r.attempt, r.status) for r in rows] == [
        (1, "failed"),
        (2, "failed"),
        (3, "succeeded"),
    ]
    assert rows[0].error_kind == "unsupported_parameter"
    assert rows[1].error_kind == "invalid_response"
    assert rows[2].error_kind is None
    # Capability fallback drops both optional parameters without spending the
    # retry that the malformed second response then uses.
    assert client.calls == [
        ("structured", True),
        ("prompt_json", False),
        ("prompt_json", False),
    ]


async def test_malformed_structured_retries_in_prompt_json(engine, site_id):
    client = StubClient(
        [
            DispatchSuccess("not json", 100, 20, None, 5, "structured"),
            DispatchSuccess('{"descriptions": []}', 90, 10, None, 4, "prompt_json"),
        ]
    )
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=9, operation=operation()
    )
    assert isinstance(result, ModelSuccess)
    assert result.attempts == 2
    assert client.calls == [("structured", True), ("prompt_json", True)]
    rows = await calls_for_job(engine, 9)
    assert [(r.attempt, r.response_mode, r.status) for r in rows] == [
        (1, "structured", "failed"),
        (2, "prompt_json", "succeeded"),
    ]


async def test_prompt_json_start_records_prompt_json(engine, site_id):
    client = StubClient([DispatchSuccess('{"descriptions": []}', 10, 10, None, 5, "prompt_json")])
    result = await LLMRunner(
        engine, client, settings(llm_describe_response_mode="prompt_json")
    ).run(site_id=site_id, job_id=7, operation=operation())
    assert isinstance(result, ModelSuccess)
    assert client.calls == [("prompt_json", True)]
    rows = await calls_for_job(engine, 7)
    assert rows[0].response_mode == "prompt_json"


async def test_prompt_json_start_drops_rejected_reasoning_effort(engine, site_id):
    client = StubClient(
        [
            DispatchFailure("unsupported_parameter", True, False, None, None, None, 2, "prompt_json"),
            DispatchSuccess('{"descriptions": []}', 10, 10, None, 3, "prompt_json"),
        ]
    )
    result = await LLMRunner(
        engine, client, settings(llm_describe_response_mode="prompt_json")
    ).run(site_id=site_id, job_id=8, operation=operation())
    assert isinstance(result, ModelSuccess)
    assert result.attempts == 2
    # The reasoning drop is a capability fallback that costs nothing, so the
    # content retry is still available afterward.
    assert client.calls == [("prompt_json", True), ("prompt_json", False)]


async def test_authentication_failure_halts_without_retry(engine, site_id):
    client = StubClient(
        [DispatchFailure("authentication", False, False, None, None, None, 5, "structured")]
    )
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=1, operation=operation()
    )
    assert isinstance(result, ModelUnavailable)
    assert result.reason == "llm_failed"
    assert result.error_kind == "authentication"
    assert result.halt_job is True
    assert result.attempts == 1
    rows = await calls_for_job(engine, 1)
    assert [r.status for r in rows] == ["failed"]


async def test_transient_failure_retries_once_then_halts(engine, site_id):
    client = StubClient(
        [
            DispatchFailure("provider_unavailable", True, False, None, None, None, 5, "structured"),
            DispatchFailure("provider_unavailable", True, False, None, None, None, 5, "structured"),
        ]
    )
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=2, operation=operation()
    )
    assert isinstance(result, ModelUnavailable)
    assert result.error_kind == "provider_unavailable"
    assert result.halt_job is True
    assert result.attempts == 2
    rows = await calls_for_job(engine, 2)
    assert [(r.attempt, r.status) for r in rows] == [(1, "failed"), (2, "failed")]


async def test_token_limit_does_not_retry_and_does_not_halt(engine, site_id):
    client = StubClient(
        [DispatchFailure("token_limit", False, True, 100, 1200, None, 5, "structured")]
    )
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=3, operation=operation()
    )
    assert isinstance(result, ModelUnavailable)
    assert result.error_kind == "token_limit"
    assert result.halt_job is False
    assert result.attempts == 1
    rows = await calls_for_job(engine, 3)
    assert rows[0].status == "failed"
    assert rows[0].input_tokens == 100
    assert rows[0].output_tokens == 1200


async def test_success_records_provider_cost(engine, site_id):
    client = StubClient([DispatchSuccess('{"descriptions": []}', 100, 20, 777, 5, "structured")])
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=4, operation=operation(input_rate=1000, output_rate=2000)
    )
    assert isinstance(result, ModelSuccess)
    rows = await calls_for_job(engine, 4)
    assert rows[0].actual_cost_micros == 777
    assert rows[0].cost_source == "provider"


async def test_configured_rate_cost_when_provider_cost_absent(engine, site_id):
    client = StubClient(
        [DispatchSuccess('{"descriptions": []}', 1_000_000, 500_000, None, 5, "structured")]
    )
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=5, operation=operation(input_rate=3, output_rate=6)
    )
    assert isinstance(result, ModelSuccess)
    rows = await calls_for_job(engine, 5)
    # 1,000,000 tokens at 3 micros/M plus 500,000 at 6 micros/M is 3 + 3 micros.
    assert rows[0].actual_cost_micros == 6
    assert rows[0].cost_source == "configured_rates"


async def test_absurd_provider_cost_is_bounded_before_persistence(engine, site_id):
    client = StubClient(
        [DispatchSuccess('{"descriptions": []}', 100, 20, 10**40, 5, "structured")]
    )
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=6, operation=operation(input_rate=1000, output_rate=2000)
    )
    assert isinstance(result, ModelSuccess)
    rows = await calls_for_job(engine, 6)
    # A value the column cannot hold is dropped, and cost falls back to the
    # configured rates rather than crashing the write.
    assert rows[0].cost_source == "configured_rates"
    assert 0 <= rows[0].actual_cost_micros <= 2**63 - 1


async def test_absurd_configured_rate_bounds_reserve_and_completion(engine, site_id):
    client = StubClient([DispatchSuccess('{"descriptions": []}', 100, 20, None, 5, "structured")])
    ceiling = 2**63 - 1
    result = await LLMRunner(engine, client, settings(llm_daily_budget_micros=ceiling)).run(
        site_id=site_id,
        job_id=16,
        operation=operation(input_rate=10**30, output_rate=10**30),
    )
    assert isinstance(result, ModelSuccess)
    rows = await calls_for_job(engine, 16)
    # The estimate overflows the column, so reserve pins it to the ceiling.
    assert rows[0].estimated_cost_micros == ceiling
    # The actual cost derived from the rate overflows too, so completion drops
    # to the estimate source rather than raising on the write.
    assert rows[0].actual_cost_micros is None
    assert rows[0].cost_source == "estimate"


async def test_missing_tokens_and_cost_keep_the_estimate(engine, site_id):
    client = StubClient([DispatchSuccess('{"descriptions": []}', None, None, None, 5, "structured")])
    result = await LLMRunner(engine, client, settings()).run(
        site_id=site_id, job_id=11, operation=operation(input_rate=10, output_rate=10)
    )
    assert isinstance(result, ModelSuccess)
    rows = await calls_for_job(engine, 11)
    assert rows[0].actual_cost_micros is None
    assert rows[0].cost_source == "estimate"


async def test_same_job_retry_cannot_reset_token_budget(engine, site_id):
    await insert_finished_call(
        engine, site_id=site_id, job_id=77, input_tokens=100_000, output_tokens=0
    )
    result = await LLMRunner(engine, FailIfCalledClient(), settings()).run(
        site_id=site_id, job_id=77, operation=operation(max_output_tokens=30_000)
    )
    assert isinstance(result, ModelUnavailable)
    assert result.reason == "budget_hit"
    assert result.halt_job is True
    rows = await calls_for_job(engine, 77)
    # The call inserted above plus this skip account for the two rows, and no
    # request reaches the provider.
    assert sorted(r.status for r in rows) == ["budget_skipped", "succeeded"]


async def test_zero_daily_budget_skips_even_if_estimate_is_zero(engine, site_id):
    runner = LLMRunner(engine, FailIfCalledClient(), settings(llm_daily_budget_micros=0))
    result = await runner.run(site_id=site_id, job_id=12, operation=operation())
    assert isinstance(result, ModelUnavailable)
    assert result.reason == "budget_hit"
    rows = await calls_for_job(engine, 12)
    assert [r.status for r in rows] == ["budget_skipped"]


async def test_daily_cost_ceiling_skips_before_dispatch(engine, site_id):
    # A prior call already spent up to the ceiling this UTC day, so the next
    # estimate cannot fit and the runner skips without contacting the provider.
    await insert_finished_call(
        engine, site_id=site_id, job_id=13, input_tokens=1, output_tokens=1
    )
    async with AsyncSession(engine) as session:
        async with session.begin():
            row = (
                await session.execute(select(LlmCall).where(LlmCall.job_id == 13))
            ).scalar_one()
            row.actual_cost_micros = 1000
            row.cost_source = "provider"
    runner = LLMRunner(engine, FailIfCalledClient(), settings(llm_daily_budget_micros=1000))
    result = await runner.run(
        site_id=site_id, job_id=14, operation=operation(input_rate=1_000_000, output_rate=1_000_000)
    )
    assert isinstance(result, ModelUnavailable)
    assert result.reason == "budget_hit"


async def test_reserve_blocks_describe_before_exhausting_budget(engine, site_id):
    # A describe call whose own tokens fit the job budget, but not once the
    # synthesis reserve is added, is refused before it dispatches.
    runner = LLMRunner(engine, FailIfCalledClient(), settings(llm_generation_token_budget=10_000))
    result = await runner.run(
        site_id=site_id,
        job_id=20,
        operation=operation(max_output_tokens=8_000),
        reserve_tokens=5_000,
    )
    assert isinstance(result, ModelUnavailable)
    assert result.reason == "budget_hit"


async def test_micros_reserve_refuses_describe_to_protect_synthesis(engine, site_id):
    # This op's estimated cost is 1200 micros, under the 2000 daily budget on its
    # own, but the 1000 micro synthesis reserve pushes it over, so describe is
    # refused and the reserved micros stay available for the synthesis call.
    runner = LLMRunner(engine, FailIfCalledClient(), settings(llm_daily_budget_micros=2000))
    op = operation(input_rate=0, output_rate=1_000_000, max_output_tokens=1200)
    result = await runner.run(
        site_id=site_id, job_id=21, operation=op, reserve_micros=1000
    )
    assert isinstance(result, ModelUnavailable)
    assert result.reason == "budget_hit"


async def test_negative_reserve_is_rejected(engine, site_id):
    runner = LLMRunner(engine, FailIfCalledClient(), settings())
    with pytest.raises(ValueError):
        await runner.run(site_id=site_id, job_id=22, operation=operation(), reserve_tokens=-1)
    with pytest.raises(ValueError):
        await runner.run(site_id=site_id, job_id=23, operation=operation(), reserve_micros=-1)


async def test_concurrent_reservations_serialize_on_site_lock(engine, site_id):
    # Two reservations for the same job each want 80,000 of a 120,000 token
    # budget, so only one can start. The winner and loser are decided by the
    # site row lock: pause the first reservation while it holds the lock and
    # has read a still empty budget, then let the second contend. With the lock
    # the second blocks until the first commits and then sees it, so it skips.
    # Drop the lock and both read the stale zero and both start, which flips
    # this assertion to two successes.
    client = StubClient(
        [
            DispatchSuccess('{"descriptions": []}', 10, 10, None, 1, "structured"),
            DispatchSuccess('{"descriptions": []}', 10, 10, None, 1, "structured"),
        ]
    )
    runner = LLMRunner(engine, client, settings())
    op = operation(max_output_tokens=80_000)

    real_daily_cost = runner._daily_cost
    first_holds_lock = asyncio.Event()
    release_first = asyncio.Event()
    reserve_reads = 0

    async def gated_daily_cost(session, now):
        nonlocal reserve_reads
        value = await real_daily_cost(session, now)
        reserve_reads += 1
        if reserve_reads == 1:
            # The first reservation now holds the site lock and has read an
            # empty budget. Pause before it commits so the second reservation
            # must contend for the lock rather than race past it.
            first_holds_lock.set()
            await release_first.wait()
        return value

    runner._daily_cost = gated_daily_cost  # type: ignore[method-assign]

    first = asyncio.create_task(runner.run(site_id=site_id, job_id=90, operation=op))
    await first_holds_lock.wait()
    second = asyncio.create_task(runner.run(site_id=site_id, job_id=90, operation=op))
    # Give the second reservation time to reach and block on the site lock.
    # Without the lock it instead reads the stale zero here and reserves too.
    await asyncio.sleep(0.2)
    release_first.set()

    first_result = await first
    second_result = await second

    assert isinstance(first_result, ModelSuccess)
    assert isinstance(second_result, ModelUnavailable)
    assert second_result.reason == "budget_hit"
    rows = await calls_for_job(engine, 90)
    assert sorted(r.status for r in rows) == ["budget_skipped", "succeeded"]
